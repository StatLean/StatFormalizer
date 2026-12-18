"""Private Git history for one run and three-way integration of Worker files."""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import os
from pathlib import Path
import subprocess
import tempfile

from ..common import atomic_write, sha256_file
from ..lean.libraries import PINNED

INITIALIZE = 'Initialize formalization project'
CHECK_TITLES = {'statements': 'Check statements', 'final': 'Check final proofs'}
COMPLETE = 'Complete formalization'
IGNORE = b'/.lake/\n/.wf-out/\n'


def approval_title(audit: int, *, revised: bool) -> str:
    action = 'Approve revised statements' if revised else 'Approve statements'
    return f'{action} (audit {audit})'


def integration_title(module: str, attempt: int) -> str:
    suffix = f' (attempt {attempt})' if attempt > 1 else ''
    return f'Integrate {module}{suffix}'


def _git(root, *args, check=True):
    # A run can start inside another Git repository, including from a Git hook.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1',
               GIT_LITERAL_PATHSPECS='1', GIT_TERMINAL_PROMPT='0')
    cmd = ['git', '-c', 'user.name=StatLean Host', '-c', 'user.email=host@statlean.invalid',
           '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.autocrlf=false', *args]
    return subprocess.run(cmd, cwd=root, env=env, check=check, capture_output=True)


def source_path(rel):
    parts = rel.split('/')
    if any(p in ('', '.', '..') or p.lower() == '.git' for p in parts) or '\0' in rel or '\\' in rel:
        return False
    return (rel in ('Formal.lean', 'Task/mapping.json', 'blueprint/fidelity.json', 'DEVIATIONS.md')
            or (rel.startswith('Formal/') and rel.endswith('.lean'))
            or (rel.startswith('blueprint/src/') and rel.endswith('.tex')))


def read_current(root, rel):
    path = Path(root).resolve() / rel
    if not source_path(rel) or path.resolve() != path or path.is_symlink():
        raise ValueError(f'Invalid project file: {rel}')
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def unchanged(root, rel, expected):
    path = Path(root, rel)
    if os.path.realpath(path) != os.path.join(os.path.realpath(root), rel):
        return False
    if expected is None:
        return not path.exists()
    return path.is_file() and sha256_file(path) == expected


def digest(content):
    return hashlib.sha256(content).hexdigest() if content is not None else None


def merge(root, rel, base, ours, theirs):
    """Return clean bytes. Absence is distinct from an empty file."""
    if ours == base or ours == theirs:
        return theirs
    if ours is None or base is None:
        raise ValueError(f'{rel} changed after dispatch (added or removed)')
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        for name, data in [('ours', ours), ('base', base), ('theirs', theirs)]:
            Path(tmp, name).write_bytes(data)
        result = _git(tmp, 'merge-file', '-p', 'ours', 'base', 'theirs', check=False)
        if result.returncode:
            raise ValueError(f'{rel} changed after dispatch and could not be merged cleanly')
        return result.stdout


def difference(rev, rel, original, current):
    def lines(data):
        return (data or b'').decode('utf-8', errors='replace').splitlines(keepends=True)
    return ''.join(difflib.unified_diff(lines(original), lines(current), f'{rev}/{rel}', f'workspace/{rel}'))


class History:
    def __init__(self, root, env_src, log):
        self.path = Path(root, 'stable')
        self.path.mkdir()
        self.log = log
        self.head = None
        self.files = {}
        self.revisions = {}
        _git(self.path, 'init', '--quiet', '--template=')
        atomic_write(self.path / '.git/info/exclude', IGNORE)
        for name in PINNED:
            atomic_write(self.path / name, Path(env_src, name).read_bytes())

    def record(self, title, texts, check=None, *, milestone=False):
        files = {rel: text.encode() for rel, text in texts.items()}
        if check is not None:
            files.update({rel: text.encode() for rel, text in check.get('blueprint', {}).items()})
            for key, rel in [('mapping', 'Task/mapping.json'), ('fidelity', 'blueprint/fidelity.json')]:
                if key in check:
                    files[rel] = (json.dumps(check[key], ensure_ascii=False, indent=1) + '\n').encode()
            if check.get('deviations') is not None:
                files['DEVIATIONS.md'] = check['deviations'].encode()
        else:
            files.update({k: v for k, v in self.files.items() if not k.endswith('.lean')})
        self.record_files(title, files, milestone=milestone)

    def record_files(self, title, files, *, milestone=False):
        if not milestone and self.head and files == self.files:
            return
        if not all(source_path(rel) for rel in files):
            raise ValueError('Unexpected file in project snapshot')
        for rel in self.files.keys() - files.keys():
            (self.path / rel).unlink()
        for rel, data in files.items():
            if self.files.get(rel) != data:
                atomic_write(self.path / rel, data)
        paths = sorted(set(self.files) | set(files) | set(PINNED))
        _git(self.path, 'add', '-f', '-A', '--', *paths)
        _git(self.path, 'commit', '--quiet', '--allow-empty', '-m', title)
        self.head = _git(self.path, 'rev-parse', 'HEAD').stdout.decode().strip()
        self.revisions[self.head] = title
        self.files = files
        self.log.emit('checkpoint', commit=self.head, title=title)

    def listing(self):
        return '\n'.join(f'{sha[:12]}  {self.revisions[sha]}' for sha in reversed(self.revisions))

    def read(self, rev, rel):
        matches = [sha for sha in self.revisions if sha.startswith(rev)]
        if len(matches) != 1 or not source_path(rel):
            raise ValueError('Use a checkpoint ID from ./wf history and a project source path.')
        result = _git(self.path, 'cat-file', 'blob', matches[0] + ':' + rel, check=False)
        if result.returncode:
            raise ValueError(f'{rel} is absent from {rev}.')
        return result.stdout


def revision_files(root, commit):
    """Read an exact commit, without consulting the index or the current workspace."""
    if not isinstance(commit, str) or not re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', commit):
        raise ValueError('Invalid checkpoint ID')
    stable = Path(root, 'stable')
    if not (stable / '.git').is_dir() or stable.is_symlink():
        raise ValueError('Missing stable Git repository.')
    entries = _git(stable, 'ls-tree', '-rz', commit).stdout.decode().split('\0')
    files = {}
    for entry in filter(None, entries):
        header, rel = entry.split('\t', 1)
        mode, kind, oid = header.split()
        if (kind != 'blob' or mode not in ('100644', '100755') or
                (rel not in PINNED and not source_path(rel))):
            raise ValueError(f'Unexpected file in checkpoint: {rel}')
        files[rel] = _git(stable, 'cat-file', 'blob', oid).stdout
    if not set(PINNED).issubset(files):
        raise ValueError('Checkpoint lacks the project dependency files.')
    return files


def restore(root, commit, seed):
    files = revision_files(root, commit)
    for rel, data in files.items():
        if rel in PINNED:
            if data != Path(seed, rel).read_bytes():
                raise ValueError(f'Checkpoint uses a different {rel}.')
        else:
            atomic_write(Path(seed, rel), data)
    return {rel: data for rel, data in files.items() if rel not in PINNED}


def commit_verified(root, files):
    """Record a verified proof edit without including unrelated workspace files."""
    stable = Path(root, 'stable')
    head = _git(stable, 'rev-parse', 'HEAD').stdout.decode().strip()
    original = revision_files(root, head)
    if original == files:
        return head
    tracked = set(filter(None, _git(stable, 'ls-files', '-z').stdout.decode().split('\0')))
    if tracked - original.keys() - files.keys():
        raise ValueError('Unrelated files are staged in stable/. Unstage them before verification.')
    _git(stable, 'add', '-f', '-A', '--', *sorted(tracked | files.keys()))
    _git(stable, 'commit', '--quiet', '-m', 'Verify revised proofs')
    commit = _git(stable, 'rev-parse', 'HEAD').stdout.decode().strip()
    if revision_files(root, commit) != files:
        raise ValueError('The project changed while saving the verified commit. Run verify again.')
    return commit
