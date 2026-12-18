"""Local proof-session cleanup and memory checks for worker admission."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time

MIB = 1024 * 1024
SESSION_KEY = 'STATLEAN_MCP_SESSION'


def percent(value, name):
    if isinstance(value, str) and re.fullmatch(r'(?:[1-9][0-9]?|100)%', value):
        return int(value[:-1])
    raise ValueError(f'{name} requires a whole percentage from 1% to 100%')


def memory_mib(value, total_mib=None):
    if isinstance(value, str) and value.endswith('%'):
        share = percent(value, 'memory')
        return None if total_mib is None else total_mib * share // 100
    match = re.fullmatch(r'([1-9][0-9]*)\s*(GiB|MiB|GB|MB|G|M)', value, re.I) if isinstance(value, str) else None
    if match:
        unit = {'gib': 1024**3, 'mib': MIB, 'gb': 10**9, 'mb': 10**6, 'g': 1024**3, 'm': MIB}[match[2].lower()]
        n = int(match[1]) * unit // MIB
        if n:
            return n if total_mib is None else min(n, total_mib)
    raise ValueError('memory requires auto, a percentage or a positive size such as 16GiB')


def _read(path):
    try:
        return path.read_text(errors='replace').strip()
    except OSError:
        return ''


def _groups(root=Path('/sys/fs/cgroup')):
    """Visible cgroup v2 limits apply at every ancestor, including the mount root."""
    rows = _read(Path('/proc/self/cgroup')).splitlines()
    group = next((line[3:] for line in rows if line.startswith('0::')), '/')
    path = root if '..' in Path(group).parts else root / group.lstrip('/')
    while True:
        if path.is_dir():
            yield path
        if path == root:
            return
        path = path.parent


def _positive(value):
    return int(value) if value.isdecimal() and int(value) > 0 else None


def _mac_output(*cmd):
    return subprocess.check_output(cmd, env=dict(os.environ, LC_ALL='C'), text=True, timeout=3)


def _meminfo():
    return {k: int(v) // 1024 for k, v in re.findall(r'(?m)^(MemTotal|MemAvailable):\s+(\d+)',
                                                     _read(Path('/proc/meminfo')))}


@dataclass(frozen=True)
class Allocation:
    cpus: float
    total_mib: int | None
    groups: tuple = ()
    affinity: frozenset = frozenset()

    def available_mib(self):
        if sys.platform == 'darwin':
            stats = _mac_output('/usr/bin/vm_stat')
            size = re.search(r'page size of (\d+) bytes', stats)
            pages = re.findall(r'(?m)^Pages (?:free|inactive):\s+(\d+)', stats)
            if size and len(pages) == 2:
                return sum(map(int, pages)) * int(size[1]) // MIB
            return None
        free = _meminfo().get('MemAvailable')
        for path in self.groups:
            limit = _read(path / 'memory.max')
            if not limit.isdecimal():
                continue
            used = _read(path / 'memory.current')
            if not used.isdecimal():
                return None
            cache = re.search(r'(?m)^inactive_file (\d+)', _read(path / 'memory.stat'))
            left = max(0, int(limit) - max(0, int(used) - (int(cache[1]) if cache else 0))) // MIB
            free = left if free is None else min(free, left)
        return free


def _slurm_limits(cpus, total):
    """Apply any per-task limits supplied in the job environment."""
    # Several tasks can share a node-level Slurm allocation.
    task_count = re.match(r'\d+', os.getenv('SLURM_TASKS_PER_NODE', ''))
    tasks = max(1, int(task_count[0])) if task_count else 1
    per_node = _positive(os.getenv('SLURM_CPUS_ON_NODE', ''))
    if per_node:
        cpus = min(cpus, per_node / tasks)
    cpus = min(cpus, _positive(os.getenv('SLURM_CPUS_PER_TASK', '')) or cpus)
    node = _positive(os.getenv('SLURM_MEM_PER_NODE', ''))
    per_cpu = _positive(os.getenv('SLURM_MEM_PER_CPU', ''))
    for cap in (node // tasks if node else None, int(per_cpu * cpus) if per_cpu else None):
        if cap is not None:
            total = min(total, cap) if total is not None else cap
    return cpus, total


def allocation():
    cpus = os.cpu_count() or 1
    affinity = frozenset()
    groups = ()
    total = None
    if sys.platform == 'linux':
        try:
            affinity = frozenset(os.sched_getaffinity(0))
            cpus = min(cpus, len(affinity))
        except OSError:
            pass
        total = _meminfo().get('MemTotal')
        groups = tuple(_groups())
        for path in groups:
            limit = _read(path / 'memory.max')
            if limit.isdecimal():
                cap = int(limit) // MIB
                total = cap if total is None else min(total, cap)
            quota = _read(path / 'cpu.max').split()
            if len(quota) == 2 and all(_positive(n) for n in quota):
                cpus = min(cpus, int(quota[0]) / int(quota[1]))
    elif sys.platform == 'darwin':
        try:
            total = int(_mac_output('/usr/sbin/sysctl', '-n', 'hw.memsize')) // MIB
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    cpus, total = _slurm_limits(cpus, total)
    return Allocation(cpus, total, groups, affinity)


class SessionServices:
    """Tag only this session's MCP subprocesses, including those that call setsid()."""

    def __init__(self, workspace):
        self.root = Path(workspace).resolve()
        self.token = secrets.token_hex(16)
        self.marker = f'{SESSION_KEY}={self.token}'.encode()

    def _matches(self, pid):
        if sys.platform == 'linux':
            proc = Path('/proc', str(pid))
            try:
                cwd = Path(os.readlink(proc / 'cwd'))
                if cwd != self.root and self.root not in cwd.parents:
                    return False
                return self.marker in (proc / 'environ').read_bytes().split(b'\0')
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                return False
        # Only inspect processes with their working directory in this session.
        p = subprocess.run(['/bin/ps', '-Eww', '-p', str(pid), '-o', 'command='],
                           capture_output=True, timeout=2)
        return self.marker in p.stdout.split()

    def _members(self):
        if sys.platform == 'linux':
            ids = (int(n) for n in os.listdir('/proc') if n.isdecimal())
        elif sys.platform == 'darwin':
            p = subprocess.run(['/usr/sbin/lsof', '-nP', '-a', '-d', 'cwd', '-t', str(self.root)],
                               capture_output=True, timeout=3)
            if p.returncode and (p.returncode != 1 or p.stderr):
                raise OSError('Cannot enumerate workspace processes')
            ids = map(int, p.stdout.split())
        else:
            raise OSError('Unsupported process inspection platform')
        return {pid for pid in ids if pid > 1 and pid != os.getpid() and self._matches(pid)}

    def _signal(self, pid, sig):
        # Recheck the tag after acquiring a stable process handle where available.
        fd = None
        try:
            if hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'):
                try:
                    fd = os.pidfd_open(pid)
                except OSError:
                    pass
            if not self._matches(pid):
                return False
            if fd is None:
                os.kill(pid, sig)
            else:
                signal.pidfd_send_signal(fd, sig)
            return True
        except ProcessLookupError:
            return False
        finally:
            if fd is not None:
                os.close(fd)

    def close(self):
        """Allow normal stdio shutdown, then stop and recheck remaining services."""
        result = {'terminated': 0, 'killed': 0}
        try:
            members = self._members()
            for sig, wait in ((None, 0.4), (signal.SIGTERM, 1.0), (signal.SIGKILL, 1.0)):
                if not members:
                    break
                if sig:
                    count = sum(self._signal(pid, sig) for pid in members)
                    result['terminated' if sig == signal.SIGTERM else 'killed'] = count
                deadline = time.monotonic() + wait
                while members and time.monotonic() < deadline:
                    time.sleep(0.1)
                    members = self._members()
            result['remaining'] = sorted(members)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result['error'] = str(exc)
        return result


@dataclass
class Usage:
    used_mib: int
    private_mib: dict
    warm: bool
    cpu: float | None


def _owners(parents, sessions):
    """Assign each process to its nearest session or to the host."""
    roots = {os.getpid(): None}
    for s in sessions:
        roots[s.proc.pid] = s.name
        if s.services:
            for pid in s.services._members():
                roots[pid] = s.name
    children = {}
    for pid, parent in parents.items():
        children.setdefault(parent, []).append(pid)
    pending = list(roots)
    while pending:
        parent = pending.pop()
        for pid in children.get(parent, ()):
            if pid not in roots:
                roots[pid] = roots[parent]
                pending.append(pid)
    return roots


def _cpu_ticks(affinity):
    busy = total = 0
    for line in _read(Path('/proc/stat')).splitlines():
        fields = line.split()
        if not fields or not fields[0].startswith('cpu'):
            break
        n = fields[0][3:]
        if not n or (affinity and int(n) not in affinity):
            continue
        ticks = list(map(int, fields[1:9]))
        total += sum(ticks)
        busy += sum(ticks) - sum(ticks[3:5])
    return busy, total


class Monitor:
    def __init__(self, limits, policy):
        self.limits = limits
        self.linux_warm_kib = policy['linux_warm_file_mib'] * 1024
        self.macos_warm_kib = policy['macos_warm_rss_mib'] * 1024
        self.previous = None

    def sample(self, sessions, now):
        if sys.platform == 'darwin':
            return self._mac(sessions)
        parents, times, lean = {}, {}, set()
        for path in Path('/proc').glob('[0-9]*'):
            name, _, stat = _read(path / 'stat').rpartition(') ')
            fields = stat.split()
            if len(fields) < 15 or fields[0] == 'Z':
                continue
            pid = int(path.name)
            parents[pid] = int(fields[1])
            times[pid] = sum(map(int, fields[11:15]))
            if name.endswith('(lean'):
                lean.add(pid)
        used, private, warm, ticks = 0, {}, False, 0
        for pid, owner in _owners(parents, sessions).items():
            ticks += times.get(pid, 0)
            path = Path('/proc', str(pid))
            text = _read(path / 'smaps_rollup')
            if not text:
                text = _read(path / 'status')
                if not text and not path.exists():
                    continue
            mem = {k: int(v) for k, v in re.findall(
                r'(?m)^(Rss|Pss|Pss_Anon|Anonymous|VmRSS|RssAnon):\s+(\d+)', text)}
            rss = mem.get('Rss', mem.get('VmRSS'))
            if rss is None:
                if 'State:\tZ' in text or not path.exists():
                    continue
                raise OSError('Cannot measure process memory')
            used += mem.get('Pss', rss)
            anon = mem.get('Anonymous', mem.get('RssAnon', 0))
            private[owner] = private.get(owner, 0) + mem.get('Pss_Anon', anon)
            if pid in lean and rss - anon >= self.linux_warm_kib:
                warm = True
        busy, total = _cpu_ticks(self.limits.affinity)
        cpu = None
        if self.previous:
            t, prev_ticks, prev_busy, prev_total = self.previous
            if now > t:
                cpu = max(0, ticks - prev_ticks) / os.sysconf('SC_CLK_TCK') / (now - t) / self.limits.cpus
                if total > prev_total:
                    cpu = max(cpu, (busy - prev_busy) / (total - prev_total))
        self.previous = now, ticks, busy, total
        return Usage(used // 1024, {k: v // 1024 for k, v in private.items()}, warm, cpu)

    def _mac(self, sessions):
        rows = _mac_output('/bin/ps', '-axo', 'pid=,ppid=,rss=,pcpu=,comm=')
        parents, rss, cpu, lean = {}, {}, {}, set()
        for line in rows.splitlines():
            pid, parent, size, load, command = line.split(None, 4)
            pid = int(pid)
            parents[pid], rss[pid], cpu[pid] = int(parent), int(size), float(load) / 100
            if Path(command).name == 'lean':
                lean.add(pid)
        owners = _owners(parents, sessions)
        used = sum(rss.get(pid, 0) for pid in owners)
        warm = any(rss[pid] >= self.macos_warm_kib for pid in lean.intersection(owners))
        load = max(sum(cpu.values()) / (os.cpu_count() or 1),
                   sum(cpu.get(pid, 0) for pid in owners) / self.limits.cpus)
        # RSS includes shared mappings, so avoid using it to learn private costs.
        return Usage(used // 1024, {}, warm, load)
