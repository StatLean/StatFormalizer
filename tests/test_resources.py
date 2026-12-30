"""Session ownership and scheduling under memory pressure."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow import config
from workflow.coordination import scheduler
from workflow.coordination.workers import WorkerPool
from workflow.runner import Limits
from workflow.sessions import resources
from workflow.sessions.admission import Admission


class Services(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='proof session ')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.services = resources.SessionServices(self.root)

    def sleeper(self, owner=None, stubborn=False):
        env = os.environ.copy()
        env.pop(resources.SESSION_KEY, None)
        if owner:
            env[resources.SESSION_KEY] = owner.token
        code = 'import signal, time\n'
        if stubborn:
            code += 'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
        code += 'print("ready", flush=True)\ntime.sleep(60)'
        p = subprocess.Popen([sys.executable, '-c', code], env=env, cwd=self.root,
                             start_new_session=True, stdout=subprocess.PIPE)

        def reap():
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)
            p.stdout.close()

        self.addCleanup(reap)
        self.assertEqual(p.stdout.readline(), b'ready\n')
        return p

    def test_detached_services_and_unrelated_processes(self):
        normal = self.sleeper(self.services)
        stubborn = self.sleeper(self.services, stubborn=True)
        sibling = self.sleeper(resources.SessionServices(self.root))
        unrelated = self.sleeper()
        result = self.services.close()
        self.assertEqual(result, dict(terminated=2, killed=1, remaining=[]))
        self.assertEqual(normal.wait(timeout=2), -signal.SIGTERM)
        self.assertEqual(stubborn.wait(timeout=2), -signal.SIGKILL)
        self.assertIsNone(sibling.poll())
        self.assertIsNone(unrelated.poll())
        self.assertEqual(self.services.close(), dict(terminated=0, killed=0, remaining=[]))

    def test_inspection_failure_is_reported(self):
        with patch.object(self.services, '_members', side_effect=OSError('unavailable')):
            self.assertEqual(self.services.close()['error'], 'unavailable')


class Allocation(unittest.TestCase):
    def test_parent_limits_and_reclaimable_cache(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            child = root / 'job'
            child.mkdir()
            for path, limit, used in ((root, 100, 90), (child, 80, 30)):
                (path / 'memory.max').write_text(str(limit * resources.MIB))
                (path / 'memory.current').write_text(str(used * resources.MIB))
            (root / 'memory.stat').write_text(f'inactive_file {20 * resources.MIB}\n')
            (root / 'cpu.max').write_text('150000 100000')
            with patch.object(sys, 'platform', 'linux'), patch('os.cpu_count', return_value=8), \
                    patch.object(resources, '_groups', return_value=[child, root]), \
                    patch('os.sched_getaffinity', return_value=set(range(4)), create=True), \
                    patch.object(resources, '_meminfo', return_value={'MemTotal': 120, 'MemAvailable': 90}), \
                    patch.dict(os.environ, clear=True):
                limits = resources.allocation()
                self.assertEqual((limits.cpus, limits.total_mib, limits.available_mib()), (1.5, 80, 30))
                (root / 'memory.max').write_text('max')
                self.assertEqual(limits.available_mib(), 50)

    def test_optional_slurm_limits(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(resources._slurm_limits(8, None), (8, None))
            os.environ.update(SLURM_CPUS_PER_TASK='4', SLURM_MEM_PER_CPU='2048')
            self.assertEqual(resources._slurm_limits(8, None), (4, 8192))
            self.assertEqual(resources._slurm_limits(2, 2048), (2, 2048))

    def test_slurm_without_cgroup(self):
        with patch.object(sys, 'platform', 'linux'), patch('os.cpu_count', return_value=104), \
                patch('os.sched_getaffinity', return_value=set(range(32)), create=True), \
                patch.object(resources, '_groups', return_value=[]), \
                patch.object(resources, '_meminfo', return_value={'MemTotal': 515000}), \
                patch.dict(os.environ, SLURM_MEM_PER_NODE='102400', SLURM_CPUS_PER_TASK='32',
                           SLURM_CPUS_ON_NODE='32', SLURM_TASKS_PER_NODE='2(x3)', clear=True):
            limits = resources.allocation()
            self.assertEqual((limits.cpus, limits.total_mib), (16, 51200))
            self.assertEqual(resources.memory_mib('70%', limits.total_mib), 35840)
            self.assertEqual(resources.memory_mib('96GiB', limits.total_mib), 51200)
            self.assertEqual(resources.memory_mib('16GiB', limits.total_mib), 16384)

    def test_budget_units_and_unknown_allocation(self):
        self.assertIsNone(resources.memory_mib('60%'))
        self.assertEqual(resources.memory_mib('32GiB'), 32768)
        self.assertEqual(resources.memory_mib('32g'), 32768)
        self.assertEqual(resources.memory_mib('32GB'), 30517)
        self.assertEqual(resources.memory_mib('512M'), 512)
        self.assertEqual(resources.memory_mib('1%', 8192), 81)
        self.assertEqual(resources.memory_mib('100%', 8192), 8192)

    def test_mac_page_size(self):
        stats = 'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 64.\nPages inactive: 128.'
        with patch.object(sys, 'platform', 'darwin'), patch.object(subprocess, 'check_output', return_value=stats):
            self.assertEqual(resources.Allocation(4, 16000).available_mib(), 3)

    def test_mac_warm_threshold_uses_lean_rss(self):
        cfg = config.resolve({'scheduling': {'macos_warm_rss_mib': 10}})
        monitor = resources.Monitor(resources.Allocation(4, 16000), cfg['scheduling'])
        with patch.object(sys, 'platform', 'darwin'), patch('os.getpid', return_value=7), \
                patch.object(resources, '_mac_output') as ps:
            ps.return_value = '7 1 10239 0.0 /bin/lean'
            self.assertFalse(monitor.sample([], 0).warm)
            ps.return_value = '7 1 10240 0.0 /bin/lean'
            self.assertTrue(monitor.sample([], 5).warm)

    def test_linux_warm_threshold_excludes_anonymous_pages(self):
        cfg = config.resolve({'scheduling': {'linux_warm_file_mib': 10}})
        monitor = resources.Monitor(resources.Allocation(4, 16000), cfg['scheduling'])
        rows = {'stat': '7 (lean) S 1 ' + '0 ' * 14, 'smaps_rollup': 'Rss: 11264 kB\nAnonymous: 1025 kB'}
        with patch.object(sys, 'platform', 'linux'), patch('os.getpid', return_value=7), \
                patch.object(Path, 'glob', return_value=[Path('/proc/7')]), \
                patch.object(resources, '_cpu_ticks', return_value=(1, 1)), \
                patch.object(resources, '_read', side_effect=lambda p: rows[p.name]):
            self.assertFalse(monitor.sample([], 0).warm)
            rows['smaps_rollup'] = 'Rss: 11264 kB\nAnonymous: 1024 kB'
            self.assertTrue(monitor.sample([], 5).warm)

    def test_real_process_tree(self):
        monitor = resources.Monitor(resources.allocation(), config.DEFAULTS['scheduling'])
        first = monitor.sample([], time.monotonic())
        self.assertGreater(first.used_mib, 0)
        self.assertIsNotNone(monitor.sample([], time.monotonic()).cpu)

    def test_owners_include_detached_services_and_descendants_once(self):
        s = SimpleNamespace(name='worker', proc=Mock(pid=1001), services=Mock())
        s.services._members.return_value = {1002, 1003}
        with patch('os.getpid', return_value=1000):
            owners = resources._owners({1001: 1000, 1002: 1001, 1003: 1, 1004: 1003, 1005: 1000}, [s])
        self.assertEqual(owners, {1000: None, 1001: 'worker', 1002: 'worker', 1003: 'worker',
                                  1004: 'worker', 1005: None})


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.log = Mock()
        self.main = SimpleNamespace(role='formalizer', name='main', ended_at=None)
        self.worker = SimpleNamespace(role='worker', name='w1', ended_at=None)
        self.policy = self.new_policy()
        self.sample = resources.Usage(8200, {'main': 1400}, True, 0.2)
        self.policy.monitor.sample = Mock(return_value=self.sample)
        patcher = patch.object(resources.Allocation, 'available_mib', return_value=50000)
        self.free = patcher.start()
        self.addCleanup(patcher.stop)

    def new_policy(self, workers='auto', memory='auto', cpus=32, total=102400):
        with patch.object(resources, 'allocation', return_value=resources.Allocation(cpus, total)):
            cfg = config.resolve({'workers': workers, 'memory': memory})
            return Admission(cfg['workers'], cfg['memory'], cfg['cpu'], cfg['scheduling'])

    def decide(self, now, running=False):
        return self.policy.decide([self.main, self.worker] if running else [self.main], int(running), now, self.log)

    def test_limits(self):
        self.assertEqual(self.policy.slots, 11)
        self.assertEqual(self.new_policy(2).slots, 2)
        self.assertEqual(self.new_policy(0).slots, 0)
        self.assertEqual(self.new_policy(10, cpus=8).slots, 2)
        self.assertEqual(self.new_policy(cpus=4).slots, 0)
        self.assertEqual(self.new_policy(memory='4GiB').slots, 0)
        self.assertEqual(self.new_policy(total=None).slots, 0)

    def test_policy_overrides_apply_to_cpu_and_memory(self):
        cfg = config.resolve({'cpu': '50%', 'memory': '40%', 'scheduling': {'threads_per_session': 4}})
        with patch.object(resources, 'allocation', return_value=resources.Allocation(32, 102400)):
            policy = Admission(cfg['workers'], cfg['memory'], cfg['cpu'], cfg['scheduling'])
        self.assertEqual((policy.slots, policy.budget), (3, 40960))

    def test_launch_spacing_and_delayed_initialization(self):
        self.policy.budget = 16384
        self.assertEqual(self.decide(0), 'start')
        self.assertEqual(self.decide(3, True), 'wait')
        self.assertEqual(self.policy.monitor.sample.call_count, 1)
        self.assertEqual(self.decide(60, True), 'wait')
        self.assertEqual(self.policy.reason, 'memory')
        self.sample.private_mib['w1'] = 4100
        self.sample.used_mib += 4100
        self.assertEqual(self.decide(65, True), 'wait')
        self.assertEqual(self.policy.estimate, 4100)
        self.assertEqual(self.decide(70), 'wait')
        self.sample.used_mib -= 4100
        self.assertEqual(self.decide(75), 'start')

    def test_cold_import_then_warm(self):
        self.policy.budget = 16384
        self.sample.warm = False
        self.assertEqual(self.decide(0), 'wait')
        self.sample.warm = True
        self.assertEqual(self.decide(5), 'start')

    def test_cpu_pause_and_recovery(self):
        for t, (cpu, outcome) in enumerate([(None, 'wait'), (.9, 'wait'), (.68, 'wait'), (.78, 'wait'),
                                            (.69, 'wait'), (.60, 'start')]):
            self.sample.cpu = cpu
            self.assertEqual(self.decide(5*t), outcome)

    def test_unavailable_and_low_memory_do_not_stall(self):
        self.free.return_value = None
        self.assertEqual(self.decide(0), 'wait')
        self.free.return_value = 1200
        self.assertEqual(self.decide(30), 'return')
        self.assertEqual(self.decide(35, True), 'wait')
        self.assertEqual(self.decide(75, True), 'wait')
        self.free.return_value = 20000
        self.assertEqual(self.decide(80, True), 'start')

    def episode(self):
        ep = SimpleNamespace()
        ep.limits = Limits.defaults()
        ep.admission = self.policy
        ep.worker_slots = self.policy.slots
        ep.workers = WorkerPool(ep, verifier=None)
        for k in 'ABC':
            ep.workers.scheduler.submit(k, f'Formal/{k}.lean', [], [], 'card')
        ep.sessions, ep.jobs = [self.main], []
        ep.stable_suspect, ep.audit_kind = False, None
        ep.workers.stub_pending, ep.finish = {'C'}, None
        ep.workers._start, ep.log, ep.deliver = Mock(), self.log, Mock()
        ep.remaining = lambda: 600
        return ep

    def test_checked_task_can_start_during_another_check(self):
        ep = self.episode()
        ep.jobs.append('checking A')
        ep.workers.stub_pending.add('A')
        ep.workers.poll()
        ep.workers._start.assert_called_once_with(ep.workers.scheduler.tasks['B'])

    def test_checks_do_not_exhaust_the_idle_queue_timeout(self):
        ep = self.episode()
        self.free.return_value = 1024
        ep.jobs.append('checking')
        with patch('time.monotonic', side_effect=[0, 31, 62, 67]):
            ep.workers.poll()
            ep.workers.poll()
            ep.jobs.clear()
            ep.workers.poll()
            ep.deliver.assert_not_called()
            ep.workers._start.assert_not_called()
            self.free.return_value = 50000
            ep.workers.poll()
        ep.workers._start.assert_called_once_with(ep.workers.scheduler.tasks['A'])

    def test_change_review_pauses_new_launches(self):
        ep = self.episode()
        ep.audit_kind = 'change'
        ep.workers.poll()
        ep.workers._start.assert_not_called()
        ep.audit_kind = None
        ep.workers.poll()
        ep.workers._start.assert_called_once_with(ep.workers.scheduler.tasks['A'])

    def test_live_fallback_waits_for_checks(self):
        ep = self.episode()
        ep.stable_suspect = True
        ep.jobs.append('refreshing')
        ep.workers.poll()
        ep.workers._start.assert_not_called()
        ep.jobs.clear()
        ep.workers.poll()
        ep.workers._start.assert_called_once_with(ep.workers.scheduler.tasks['A'])

    def test_worker_time_reserve(self):
        ep = self.episode()
        ep.limits.worker_min_remaining_s = 601
        ep.workers.poll()
        ep.workers._start.assert_not_called()
        self.assertEqual(ep.deliver.call_count, 2)

    def test_return_ready_modules_only(self):
        ep = self.episode()
        self.free.return_value = 1024
        with patch('time.monotonic', side_effect=[0, 31]):
            ep.workers.poll()
            ep.deliver.assert_not_called()
            ep.workers.poll()
        ep.workers._start.assert_not_called()
        self.assertEqual(ep.deliver.call_count, 2)
        self.assertEqual([t.state for t in ep.workers.scheduler.tasks.values()],
                         [scheduler.CANCELLED, scheduler.CANCELLED, scheduler.READY])
        self.assertIsNone(ep.workers.scheduler.owner_of('Formal/A.lean'))
