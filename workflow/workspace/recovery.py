"""Persist a reference to the checked project and reconstruct outstanding assignments."""
from __future__ import annotations

from pathlib import Path
import re
import shutil

from . import history, snapshot
from ..common import atomic_json, atomic_write, read_json
from ..coordination import contracts, feedback, scheduler
from ..lean.verify import formal_files
from ..review import fidelity, report, trusted


def save(ep):
    approval = ep.frozen['report']['auditor'] if ep.frozen else None
    tasks = [{'id': t.id, 'file': t.file, 'decls': t.decls, 'card': t.card, 'stub': ep.workers.stubs.get(t.id),
              'session': t.session}
             for t in ep.workers.scheduler.tasks.values() if t.state in scheduler.ACTIVE]
    state = dict(checkpoint=ep.history.head, libraries=ep.libraries, source_hash=ep.source_hash,
                 formalizer=ep.formalizer.name if ep.formalizer else None,
                 approved=approval, approved_hash=ep.audit_hashes.get(approval), tasks=tasks,
                 initial_hash=ep.initial_hash,
                 pending_alarms=sorted(ep.pending_alarms), mode=ep.mode, options=ep.resume_options)
    if ep.revision:
        state['revision'] = ep.revision
    if ep.proof_guidance:
        state['proof_guidance'] = ep.proof_guidance
    if state != ep.saved_state:
        atomic_json(Path(ep.root, 'resume.json'), state)
        ep.saved_state = state


def _drafts(root, state, seed, files):
    """Offer interrupted work for comparison, without applying edits to the checked project."""
    inbox = Path(seed, '.wf/inbox/files/recovery')
    sessions = [(state.get('formalizer'), None, 'formalizer')]
    sessions.extend((t.get('session'), t['file'], 'worker-' + t['id']) for t in state.get('tasks', []))
    for session, module, folder in sessions:
        if not session or not re.fullmatch(r'[A-Za-z0-9_-]+', session):
            continue
        work = root / 'sessions' / session / 'workspace'
        if not work.is_dir() or work.resolve() != work.absolute():
            continue
        if not module:
            notes = work / 'NOTES.md'
            if notes.is_file() and not notes.is_symlink():
                atomic_write(Path(seed, 'NOTES.md'), notes.read_bytes())
        for rel in formal_files(work):
            if module and rel != module and not rel.startswith(module[:-5] + '/'):
                continue
            path = work / rel
            if not path.is_file() or path.resolve() != path.absolute() or not history.source_path(rel):
                continue
            data = path.read_bytes()
            if data != files.get(rel):
                atomic_write(inbox / folder / rel, data)


def restore(ep, seed):
    root = Path(ep.resume_from).resolve()
    state = read_json(root / 'resume.json', unique=True)
    if state['libraries'] != ep.libraries or state['source_hash'] != ep.source_hash:
        raise ValueError('The checkpoint requires the original task and Lean environment.')
    commit = state['checkpoint']
    if ep.revise_feedback:
        ep.revision = dict(parent=root.name, checkpoint=commit,
                           feedback={f'R{i}': text for i, text in enumerate(ep.revise_feedback, 1)})
    else:
        ep.revision = state.get('revision')
        ep.proof_guidance = ep.proof_guidance or state.get('proof_guidance')
        if ep.revision and state.get('initial_hash'):
            # A revision may be interrupted before it has its own approval.
            ep.initial_hash = state['initial_hash']
            baseline = report.comparison_snapshot(root, ep.initial_hash)
            if baseline:
                atomic_json(Path(ep.root) / report.INITIAL, baseline)
    for task in state.get('tasks', []):
        if (not contracts.TASK_ID.fullmatch(task['id']) or not history.source_path(task['file'])
                or not task['file'].startswith('Formal/')):
            raise ValueError('Invalid saved Worker assignment.')
    files = history.restore(root, commit, seed)
    for rel in formal_files(seed):
        if rel not in files:
            Path(seed, rel).unlink()
    _drafts(root, state, seed, files)
    ep.log.emit('revise' if ep.revise_feedback else 'resume', parent=str(root), commit=commit)
    reason = f'the user resumed checkpoint {commit[:12]} in a new run'
    name = state['approved']
    if name:
        snapshot.verify_reviews(root, {name: state['approved_hash']})
        src = root / 'audits' / (name + '.json')
        review = read_json(src, unique=True)
        snapshot.check_revision(review, state.get('revision'))
    ep.history.record_files('Resume project ' + commit[:12], files)
    if not name or not review['fingerprint'].startswith(fidelity.FINGERPRINT_PREFIX):
        if name:
            reason += '. The previous audit used an older fingerprint'
        return reason + '. Submit the statements for review'
    check = ep.check_candidate(seed, 'resume')
    if (not check['passed'] or review['verdict'] != 'PASS' or review['auditor'] != name or
            review['fingerprint'] != fidelity.fingerprint(check)):
        raise ValueError('Cannot confirm this checkpoint against its approval. ' + ' '.join(check['problems']))
    try:
        contracts.check_coverage(check, review)
    except contracts.Rejected as exc:
        return f'{reason}. {exc} Submit the statements for review'
    if ep.revise_feedback:
        # The parent is a comparison point only. No approval or assignments cross this boundary.
        before = report.preview(ep.task, check, review, ep.libraries)
        before['status'] = 'Previous statements'
        before['revision_baseline'] = True
        ep.initial_hash = report.save_initial(ep.root, before, check)
        return f'the user requested a fresh review of checkpoint {commit[:12]}. Submit the statements for review'
    dst = Path(ep.root, 'audits', src.name)
    dst.parent.mkdir(exist_ok=True)
    shutil.copyfile(src, dst)
    ep.audit_hashes[name] = state['approved_hash']
    ep.audit_reports.append(review)
    surface = check['surface']
    ep.frozen = dict(surface=surface, hash=surface['hash'], fingerprint=review['fingerprint'],
                     report=review, elapsed_s=0)
    ep.pending_alarms = {tuple(item) for item in state['pending_alarms']}
    ep.mode = state['mode']
    ep.stable = dict(check['texts'])
    ep.workers.refuted = trusted.refuted_claims(surface)
    ep.inspection = feedback.inspection(ep.task, check, ep.history)
    ep.record_check(check, 'resume')
    ep.live = seed
    ep._preview(check, review, resume_hash=state.get('initial_hash'))
    assigned = []
    for task in state['tasks']:
        file = task['file']
        if file not in ep.stable and task.get('stub'):
            atomic_write(Path(seed, file), task['stub'].encode())
        if ep.worker_slots and Path(seed, file).is_file():
            if ep.workers.submit_task(task['id'], file, task['decls'], [], task['card'], quiet=True):
                assigned.append(file)
    return reason + '. The statements are approved. Worker assignments: ' + (', '.join(assigned) or 'none')
