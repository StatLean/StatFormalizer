"""Repeat the build and check the saved project against the approved statements and evidence."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile

from . import fidelity, trusted
from .. import AGENT
from ..common import WORKFLOW_DETAILS, atomic_json, sha256_file, utcnow
from ..coordination import contracts
from ..lean.libraries import inspect_environment, project
from ..lean.sandbox import LocalLake
from ..lean.verify import PINNED, Verifier, facts_markdown, template_files
from ..workspace import snapshot


def accept_episode(cfg, root, task_dir, *, result, project_dir, reviews):
    """Check a complete project snapshot against its source and recorded approvals."""
    primary, alarm = reviews
    if not result.get('libraries') or result['libraries'] != inspect_environment(cfg):
        raise ValueError('Lean environment differs from the delivered project')
    env_src = project(cfg)
    pins = {n: sha256_file(os.path.join(env_src, n)) for n in PINNED}
    task = snapshot.targets(task_dir)
    template = template_files(env_src)
    before = result['project_hash']
    with tempfile.TemporaryDirectory(prefix='statlean-accept-') as scratch:
        sb = LocalLake(env_src, os.path.join(AGENT, 'checks'), isolated=True)
        v = Verifier(sb, scratch, pins, task['targets'], template)
        r = v.check(project_dir, 'final')
    for path in {Path(task_dir), Path(project_dir, 'Task')}:
        snapshot.check_source(r, path, result['source_hash'])
    if snapshot.project_hash(project_dir) != before:
        r['problems'].append('The project changed during delivery or verification.')
        r['passed'] = False
    if r['passed']:
        expected = result[WORKFLOW_DETAILS]['frozen_fingerprint']
        r['problems'].extend(fidelity.problems(r, task['targets']))
        if not r['problems'] and fidelity.fingerprint(r) != expected:
            r['problems'].append('Saved statements, mapping or fidelity records differ from the approved version')
        if not r['problems']:
            reviewed = contracts.check_coverage(r, primary)
            if alarm:
                reviewed = contracts.check_coverage(r, alarm, alarm=True)
            missing = set(trusted.unused_hypotheses(r)) - reviewed
            if missing:
                r['problems'].append(f'Unused hypotheses need review: {sorted(missing)}')
        r['passed'] = not r['problems']
    lines = 0
    for f in r.get('tree') or {}:
        with open(os.path.join(project_dir, f), encoding='utf-8', errors='replace') as h:
            lines += sum(1 for _ in h)
    summary = {'project_hash': before, 'episode': result['episode'], 'mechanical_pass': r['passed'], 'problems': r['problems'],
               'n_targets': len(task['targets']), 'lean_files': len(r.get('tree') or {}), 'lean_lines': lines,
               'sorry_warnings': r['build']['sorry_warnings'], 'suspect_lines': r.get('suspect_lines'), 't': utcnow()}
    atomic_json(os.path.join(root, 'acceptance.json'), {'summary': summary, 'check': r})
    with open(os.path.join(root, 'acceptance-facts.md'), 'w', encoding='utf-8') as f:
        f.write(facts_markdown(r))
    return {'summary': summary, 'check': r}
