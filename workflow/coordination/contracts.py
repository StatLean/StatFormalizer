"""Validate session requests and reports before the host acts on them."""
from __future__ import annotations

import re

from ..review import fidelity, trusted
from ..review.fidelity import CLASSES
from ..workspace.history import source_path

TASK_ID = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,39}')
MODULE_FILE = re.compile(r"Formal/(?:[^\W\d][\w']*/)*[^\W\d][\w']*\.lean")
STAGES = ('statements', 'final')
WORKER_STATUS = ('done', 'blocked')
MAX_TEXT = 256 * 1024


class Rejected(ValueError):
    """The message is invalid; str(e) is shown to the agent."""


def _require(cond, msg):
    if not cond:
        raise Rejected(msg)


def _only(msg, allowed):
    extra = sorted(set(msg) - set(allowed))
    _require(not extra, f'unknown fields: {extra}')


def _text(msg, key, required=False):
    v = msg.get(key)
    if v is None:
        _require(not required, f'{key} is required')
        return ''
    _require(isinstance(v, str), f'{key} must be a string')
    _require(not required or v.strip(), f'{key} must not be empty')
    _require(len(v) <= MAX_TEXT, f'{key} is too long')
    return v


def validate_outgoing(msg: dict, allowed_kinds) -> dict:
    _require(isinstance(msg, dict), 'message must be a JSON object')
    kind = msg.get('kind')
    _require(kind in allowed_kinds, f'kind {kind!r} is unavailable in this session. Allowed: {sorted(allowed_kinds)}')
    if kind == 'finish' and 'partial' in msg:
        _only(msg, ('kind', 'note', 'partial'))
        _require(type(msg['partial']) is bool, 'partial must be a boolean')
        return {'kind': kind, 'note': _text(msg, 'note'), 'partial': msg['partial']}
    if kind in ('finish', 'audit'):
        _only(msg, ('kind', 'note'))
        return {'kind': kind, 'note': _text(msg, 'note')}
    if kind == 'history':
        _only(msg, ('kind',))
        return {'kind': kind}
    if kind in ('diff', 'restore'):
        _only(msg, ('kind', 'rev', 'file', 'expected') if kind == 'restore' else ('kind', 'rev', 'file'))
        _require(re.fullmatch('[a-f0-9]{12,64}', _text(msg, 'rev')), 'use an ID from ./wf history')
        _require(source_path(_text(msg, 'file')), 'expected a project source file')
        if kind == 'restore':
            _require('expected' in msg and (msg['expected'] is None or
                     re.fullmatch('[a-f0-9]{64}', _text(msg, 'expected'))), 'expected the current file hash')
        return dict(msg)
    if kind == 'check':
        _only(msg, ('kind', 'stage'))
        stage = msg.get('stage', 'final')
        _require(stage in STAGES, f'stage must be one of {STAGES}')
        return {'kind': kind, 'stage': stage}
    if kind == 'submit':
        _only(msg, ('kind', 'file', 'decls', 'note'))
        file = _text(msg, 'file', required=True)
        _require(len(file) <= 240 and MODULE_FILE.fullmatch(file),
                 'expected a module path such as Formal/Bounds.lean')
        decls = msg.get('decls')
        _require(isinstance(decls, list) and decls and all(
            isinstance(d, str) and re.fullmatch(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*", d) for d in decls)
            and len(set(decls)) == len(decls), 'list distinct Lean declaration names')
        return {'kind': kind, 'file': file, 'decls': decls, 'note': _text(msg, 'note')}
    if kind in ('cancel', 'retry'):
        _only(msg, ('kind', 'id', 'note') if kind == 'retry' else ('kind', 'id'))
        tid = msg.get('id')
        _require(isinstance(tid, str) and TASK_ID.fullmatch(tid), 'bad task id')
        if kind == 'retry':
            return {'kind': kind, 'id': tid, 'note': _text(msg, 'note', required=True)}
        return {'kind': kind, 'id': tid}
    raise Rejected(f'unhandled kind {kind!r}')


def validate_worker_report(msg) -> dict:
    _require(isinstance(msg, dict), 'report must be a JSON object')
    _only(msg, ('status', 'notes'))
    _require(msg.get('status') in WORKER_STATUS, f'status must be one of {WORKER_STATUS}')
    return {'status': msg['status'], 'notes': _text(msg, 'notes')}


AUDIT_VERDICTS = ('PASS', 'FAIL', 'INCOMPLETE')
AUDIT_CLASSES = ('semantic', 'delivery', 'proof_obligation', 'interpretation', 'infrastructure')


def validate_audit_report(r, *, binders=None) -> dict:
    """Validate the report before comparing it with the host's review scope."""
    _require(isinstance(r, dict), 'audit report must be a JSON object')
    _require(r.get('verdict') in AUDIT_VERDICTS, f'verdict must be one of {AUDIT_VERDICTS}')
    for key in ('findings', 'items', 'reviewed_targets'):
        _require(isinstance(r.get(key), list), f'{key} must be a list')
    for f in r['findings']:
        _require(isinstance(f, dict), 'each finding must be an object')
        _require(f.get('class') in AUDIT_CLASSES, f'finding class must be one of {AUDIT_CLASSES}')
        _text(f, 'claim', required=True)
        _text(f, 'witness')
    for item in r['items']:
        _require(isinstance(item, dict), 'each item must be an object')
        _text(item, 'name', required=True)
        _require(item.get('verdict') in ('ok', 'mismatch', 'open'), 'invalid item verdict')
        _require(item.get('classification') in CLASSES, f'classification must be one of {CLASSES}')
        for key in ('book_ref', 'book_text'):
            _text(item, key, required=item['verdict'] == 'ok')
        scope = _text(item, 'task_scope')
        if 'task_binders' in item:
            indices = item['task_binders']
            _require(indices == [] or scope.strip(), 'nonempty task_binders requires task_scope')
            _require(isinstance(indices, list) and all(type(i) is int and i > 0 for i in indices)
                     and len(set(indices)) == len(indices), 'task_binders must list distinct positive binder numbers')
            if binders is not None:
                count = len(binders.get(item['name'], []))
                _require(all(i <= count for i in indices), f"unknown task binder for {item['name']}")
    targets = r['reviewed_targets']
    _require(all(isinstance(x, str) and x.strip() for x in targets), 'invalid target id')
    names = [item['name'] for item in r['items']]
    _require(len(names) == len(set(names)), 'duplicate item')
    _require(len(targets) == len(set(targets)), 'duplicate target id')
    return r


def _missing_hypotheses(report: dict, expected: dict) -> list:
    """Check individual decisions against the host's binder inventory."""
    rows = report.get('reviewed_hypotheses', [])
    _require(isinstance(rows, list), 'reviewed_hypotheses must be a list')
    seen = set()
    for row in rows:
        _require(isinstance(row, dict), 'each reviewed hypothesis must be an object')
        name = _text(row, 'declaration', required=True)
        index = row.get('binder')
        _require(type(index) is int and index > 0, 'binder must be a positive integer')
        key = (name, index)
        _require(key in expected, f'unexpected hypothesis {name} #{index}')
        _require(key not in seen, f'duplicate hypothesis {name} #{index}')
        _require(row.get('decision') == expected[key], f'{name} #{index} requires decision {expected[key]} for PASS')
        _text(row, 'reason', required=True)
        _text(row, 'source', required=True)
        seen.add(key)
    return [f'{name} #{index}' for name, index in sorted(expected.keys() - seen)]


def _revision_gaps(report, expected):
    """A decision can keep the previous reading if the Auditor explains the source evidence."""
    rows = report.get('revision_responses', [])
    _require(isinstance(rows, list), 'revision_responses must be a list')
    seen, resolved = set(), set()
    for row in rows:
        _require(isinstance(row, dict), 'invalid revision response')
        key = _text(row, 'id', required=True)
        _require(key in expected and key not in seen, f'unknown or duplicate revision response {key}')
        seen.add(key)
        _text(row, 'reason', required=True)
        decision = row.get('decision')
        _require(decision in ('corrected', 'retained', 'open'), f'invalid decision for {key}')
        if decision != 'open':
            resolved.add(key)
    return [key for key in expected if key not in resolved]


def assess_audit(report: dict, targets: list, names: list, *, hypotheses=None, revisions=()) -> dict:
    """Resolve contradictions and omissions. Only a complete, consistent PASS can authorize a freeze."""
    items = report['items']
    got = {i['name'] for i in items}
    reviewed = set(report['reviewed_targets'])
    _require(got <= set(names), f'unexpected audit items: {sorted(got - set(names))}')
    _require(reviewed <= set(targets), f'unexpected target ids: {sorted(reviewed - set(targets))}')
    missing = sorted(set(names) - got)
    unreviewed = sorted(set(targets) - reviewed)
    drift = [i['name'] for i in items if i['classification'] == 'Drift' or i['verdict'] == 'mismatch']
    unresolved = [i['name'] for i in items if i['verdict'] == 'open']
    findings = report['findings']
    definite = any(f['class'] == 'delivery' or (f['class'] == 'semantic' and (f.get('witness') or '').strip())
                   for f in findings)
    missing_hypotheses = []
    gaps = _revision_gaps(report, revisions)
    if drift or definite:
        verdict = 'FAIL'
    elif missing or unreviewed or unresolved or gaps or findings or report['verdict'] != 'PASS':
        verdict = 'INCOMPLETE'
    else:
        missing_hypotheses = _missing_hypotheses(report, hypotheses or {})
        verdict = 'INCOMPLETE' if missing_hypotheses else 'PASS'
    return {**report, 'verdict': verdict, 'reported_verdict': report['verdict'], 'valid': True,
            'missing_hypotheses': missing_hypotheses, 'unresolved_revisions': gaps,
            'missing_items': missing, 'missing_targets': unreviewed, 'drift': drift, 'open_items': unresolved}


def narrowing_review(previous: dict, current: dict) -> bool:
    """Reserve a correction for a strict reduction in disputed targets on a revised submission."""
    def disputed(report):
        if (report['stage'] != 'statements' or not report['valid'] or report['verdict'] != 'FAIL'
                or report['missing_targets'] or report['missing_items'] or report['open_items']):
            return set()
        disputed_ids = set()
        for finding in report['findings']:
            ids = finding.get('targets')
            if not isinstance(ids, list) or not ids or any(t not in report['reviewed_targets'] for t in ids):
                return set()
            disputed_ids.update(ids)
        return disputed_ids

    return (previous['fingerprint'] != current['fingerprint']
            and set() < disputed(current) < disputed(previous))


def audit_scope(check: dict, *, flagged=None) -> tuple[list, list]:
    """Return the target IDs and item names required in the Auditor's report."""
    mapping = check['mapping']
    if flagged is None:
        return list(mapping), trusted.audit_items(check['surface'])
    affected = {name for name, _ in flagged}
    targets = [t for t, ds in mapping.items() if affected.intersection(ds)]
    return targets, []


def check_coverage(check, review, *, alarm=False):
    """Reassess saved decisions against the declarations and binders Lean found today."""
    binders = fidelity.inventory(check)
    validate_audit_report(review, binders=binders)
    decisions = {}
    rows = review.get('reviewed_hypotheses', [])
    _require(isinstance(rows, list), 'reviewed_hypotheses must be a list')
    _require(not rows or alarm or review.get('stage') == 'final', 'unexpected hypothesis review')
    for row in rows:
        _require(isinstance(row, dict), 'invalid hypothesis review')
        name, idx = _text(row, 'declaration', required=True), row.get('binder')
        _require(type(idx) is int and 1 <= idx <= len(binders.get(name, []))
                 and binders[name][idx - 1].get('is_prop'), f'unknown hypothesis {name} #{idx}')
        _require(row.get('decision') in ('retain', 'resolved'), 'invalid hypothesis decision')
        decisions[name, idx] = row['decision']
    targets, names = audit_scope(check, flagged=decisions if alarm else None)
    if alarm:
        _require(targets, 'an alarm review must cover affected targets')
    assessed = assess_audit(review, targets, names, hypotheses=decisions, revisions=review.get('revision_ids', ()))
    _require(assessed['verdict'] == 'PASS', 'Approval does not cover all targets and declarations.')
    return {key for key, decision in decisions.items() if decision == 'retain'}
