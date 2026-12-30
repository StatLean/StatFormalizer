"""Use the host and mailbox client with scripted sessions and simulated Lean checks."""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from workflow.common import atomic_json, read_json  # noqa: E402
from workflow.lean.verify import formal_files  # noqa: E402
from workflow.review import fidelity  # noqa: E402
from workflow.runner import Episode, Limits  # noqa: E402
from workflow.sessions.fake import FakeBackend  # noqa: E402


def read(path, mode='r'):
    with open(path, mode) as f:
        return f.read()


def read_events(path):
    return [json.loads(line) for line in read(path).splitlines() if line.strip()]


def wait_for(s, kinds, timeout=30):
    """Block until a message of one of these kinds arrives that this session has not been handed yet."""
    got = getattr(s, '_handed', set())
    s._handed = got
    t = time.time()
    while time.time() - t < timeout:
        for i, m in enumerate(s.read_inbox()):
            if m['kind'] in kinds and i not in got:
                got.add(i)
                return m
        s.sleep(0.02)
    raise TimeoutError(kinds)


class SurfaceVerifier:
    """The surface hash follows Formal/Main.lean, so a test changes the trusted surface by writing that file."""

    def __init__(self, decls=None, unused=False, items=('Formal.main', 'Formal.score')):
        self.decls = decls or [{'name': 'Formal.main', 'module': 'Formal.Main', 'kind': 'theorem', 'sorry': True}]
        self.unused, self.items = unused, list(items)
        self.calls = []
        self.fail_broken = False

    def check(self, live, stage):
        texts = self._texts(live)            # read before the call is visible: tests edit files once they see it
        evidence = fidelity.snapshot(live)
        mapping = read_json(os.path.join(live, 'Task', 'mapping.json'))
        self.calls.append(('check', stage))
        h = hashlib.sha256(texts.get('Formal/Main.lean', '').encode()).hexdigest()
        items = [{'name': n, 'role': 'main' if n == 'Formal.main' else 'definition', 'kind': 'def', 'module': 'Formal.Main',
                  'line': 1, 'end_line': 1, 'type': 'T', 'source': f'def {n}', 'uses_sorry': False} for n in self.items]
        surface = {'hash': h, 'roots': ['Formal.main'], 'items': items, 'missing': [], 'external': [], 'our_axioms': [],
                   'hashes': {n: ['def', h, h] for n in self.items}, 'decls': self.decls}
        binders = [{'name': 'h', 'is_prop': True, 'effectively_used': not self.unused}]
        clash = any('clash' in t for t in texts.values())
        return {'stage': stage, 'passed': not clash, 'problems': ['lake build failed'] if clash else [],
                'build_rc': 1 if clash else 0,
                'build': {'errors': 0, 'first_errors': [], 'sorry_warnings': 0}, 'decls': ['Formal.main'],
                'facts': {'Formal.main': {'kind': 'theorem', 'binders': binders, 'module': 'Formal.Main',
                                          'axioms': [] if stage == 'final' else ['sorryAx'],
                                          'conclusion': 'T', 'full_type': '∀ (h : True), T'}},
                'mapping': mapping, **evidence,
                'suspect_lines': [], 'tree': {'x': h}, 'surface': surface, 'texts': texts}

    @staticmethod
    def _texts(live):
        return {rel: read(os.path.join(live, rel)) for rel in formal_files(live)}

    def signatures(self, live, file, decls, overlay=None):
        """The build sees the live tree with the overlay on top. It fails (fail_broken) when any Lean file it sees says
        'broken'; the module's own sorry are gone once its text says 'proved'."""
        self.calls.append(('sig', file, bool(overlay)))
        seen = self._texts(live)
        for rel, src in (overlay or {}).items():
            seen[rel] = read(src)
        if self.fail_broken and any('broken' in t for t in seen.values()):
            return {'ok': False, 'reason': f'lake build {file} failed', 'build': {'first_errors': ['error: unsolved goals']},
                    'facts': {}, 'log_tail': ''}
        # Other modules may still have incomplete proofs. Only check the assigned declarations.
        facts = {d: {'type_hash': 'T', 'axioms': ['propext', 'sorryAx']} for d in decls}
        return {'ok': True, 'reason': '', 'build': {'first_errors': []}, 'facts': facts, 'log_tail': '',
                'own_sorry': [] if 'proved' in seen.get(file, '') else list(decls)}

    def build_tree(self, live, overlay=None, *, roots=(), files_decls=None):
        """The whole tree fails to build when any file it sees says 'clash' (a helper lemma name clash)."""
        self.calls.append(('tree',))
        seen = self._texts(live)
        for rel, src in (overlay or {}).items():
            seen[rel] = read(src)
        bad = [rel for rel, t in seen.items() if 'clash' in t]
        h = hashlib.sha256(seen.get('Formal/Main.lean', '').encode()).hexdigest()
        batch = self.signatures_many(live, files_decls or {}, overlay)
        if not batch['ok']:
            return batch
        return {'ok': not bad, 'per': batch['per'], 'build': {'first_errors': [f'error: {r}: already declared' for r in bad]}, 'log_tail': '',
                'surface': {'hash': h, 'hashes': {n: ['def', h, h] for n in self.items}}}

    def signatures_many(self, live, files_decls, overlay=None):
        self.calls.append(('sig_many', len(files_decls)))
        seen = self._texts(live)
        for rel, src in (overlay or {}).items():
            seen[rel] = read(src)
        if self.fail_broken and any('broken' in t for t in seen.values()):
            return {'ok': False, 'reason': 'lake build failed', 'build': {'first_errors': ['error: x']}, 'per': {}}
        per = {}
        for f, ds in files_decls.items():
            per[f] = {'ok': True, 'reason': '', 'build': {'first_errors': []}, 'log_tail': '',
                      'facts': {d: {'type_hash': 'T', 'axioms': ['propext', 'sorryAx']} for d in ds},
                      'own_sorry': [] if 'proved' in seen.get(f, '') else list(ds)}
        return {'ok': True, 'reason': '', 'build': {'first_errors': []}, 'per': per}


def report(s, verdict='PASS', findings=(), items=('Formal.main', 'Formal.score')):
    s.write('.audit/report.json', json.dumps({
        'verdict': verdict, 'findings': list(findings), 'reviewed_targets': ['T1'],
        'items': [{'name': n, 'verdict': 'ok', 'classification': 'Source', 'book_ref': 'p. 1',
                   'book_text': f'book text of {n}'} for n in items]}))


BLOCK = {'id': 'F1', 'class': 'semantic', 'claim': 'narrowed', 'witness': 'x = 0'}


def fast_limits(**kw):
    base = dict(wall_s=120, poll_s=0.02, finish_grace_s=2, quick_exit_s=0)
    base.update(kw)
    return Limits.defaults(**base)


def source_record():
    row = {'decl': 'Formal.main', 'classification': 'Source', 'evidence': 'Lemma 1'}
    return {'T1': {'book': 'p. 1', 'clauses': [dict(row, clause='conclusion')], 'hypotheses': [dict(row, binder=1)]}}


class SeededEpisode(Episode):
    def _first_seed(self):
        seed = super()._first_seed()
        atomic_json(os.path.join(seed, 'Task', 'mapping.json'), {'T1': ['Formal.main']})
        atomic_json(os.path.join(seed, fidelity.PATH), source_record())
        return seed


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.task = os.path.join(self.d, 'task')
        os.makedirs(self.task)
        with open(os.path.join(self.task, 'targets.json'), 'w') as f:
            json.dump({'id': 'FX', 'targets': [{'id': 'T1'}]}, f)
        with open(os.path.join(self.task, 'PROBLEM.md'), 'w') as f:
            f.write('fixture\n')
        self.env = os.path.join(self.d, 'env')
        os.makedirs(os.path.join(self.env, 'Formal'))
        for n in ('lakefile.toml', 'lean-toolchain', 'lake-manifest.json', 'Formal.lean'):
            open(os.path.join(self.env, n), 'w').close()

    def tearDown(self):
        self.tmp.cleanup()

    def episode(self, worker_slots, behaviours, verifier=None, stub_verifier=None, **limits):
        be = FakeBackend(os.path.join(self.d, 'run', 'sessions'), behaviours)
        ep = SeededEpisode('E', worker_slots, self.task, self.env, os.path.join(self.d, 'run'), be,
                           verifier or SurfaceVerifier(), limits=fast_limits(**limits), stub_verifier=stub_verifier)
        return ep, be

    def events(self):
        return read_events(os.path.join(self.d, 'run', 'events.jsonl'))
