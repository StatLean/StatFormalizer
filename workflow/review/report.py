"""Capture checked Lean evidence and render a reader from that record alone."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import fidelity, trusted
from .. import AGENT
from ..common import WORKFLOW_DETAILS, atomic_json, atomic_write, read_json, sha256_file
from ..workspace import snapshot

FORMATS = ('html', 'md')
INITIAL = Path('report/initial.json')
RECORD = Path('report/verified.json')
PARTIAL_RECORD = Path('report/partial.json')
LEGACY_RECORD = 'trusted.json'
TEMPLATE = Path(AGENT, 'templates', 'report.html')
MARKER = '{{REPORT_JSON}}'
SYNTAX_MARKER = '{{LEAN_SYNTAX_JSON}}'
MATH_MARKER = '<!--OFFLINE_MATH-->'


def record_path(result):
    return PARTIAL_RECORD if result['terminal'] == 'partial' else RECORD


def saved_record(folder, result):
    """Read older runs and evidence bundles without changing their contents."""
    path = folder / record_path(result).name
    if (result['terminal'] == 'delivered' and 'report_verified' not in result[WORKFLOW_DETAILS]
            and not path.exists() and (folder / LEGACY_RECORD).is_file()):
        return folder / LEGACY_RECORD
    return path


def is_verified(result):
    details = result[WORKFLOW_DETAILS]
    return details.get('report_verified', details.get('trusted_report')) is True


def _set_reader(result, filename):
    details = result[WORKFLOW_DETAILS]
    details.pop('trusted_report', None)
    details.pop('trusted_file', None)
    details.update(report_verified=bool(filename) and result['terminal'] == 'delivered', report_file=filename)


def _signature(item: dict, binders: list) -> str | None:
    """Keep straightforward theorem headers. Use Lean's type when a boundary is ambiguous."""
    source = (item.get('source') or '').strip()
    # Lean includes the declaration's doc comment in its source range.
    source = re.sub(r'^/--(?:(?!/-|-/).)*-/\s*', '', source, flags=re.S)
    header, sep, _ = source.partition(':=')
    match = re.match(r"(?:theorem|lemma)\s+([\w.'!?]+)(?=\s|[({⦃\[:])", header)
    if not sep or not match or not ('.' + item['name']).endswith('.' + match[1]):
        return None
    if re.search(r'--|/-|["«\x60]|\b(?:let|where|do|by|have|match)\b', header):
        return None
    if any(header.count(left) != header.count(right) for left, right in ('()', '[]', '{}', '⦃⦄')):
        return None
    # Compare top-level parameters in order. Section variables are not visible
    # in the header, and a nested quantifier may reuse a parameter name.
    params = []
    stack = []
    pairs = dict(('()', '[]', '{}', '⦃⦄'))
    for pos, char in enumerate(header[match.end():], match.end()):
        if char in pairs:
            if not stack:
                start = pos
            stack.append(pairs[char])
        elif char in pairs.values():
            if not stack or stack.pop() != char:
                return None
            if not stack:
                group = header[start+1:pos]
                names = re.match(r"([\w'!?\s]+):", group)
                if names:
                    params.extend(names[1].split())
                elif char == ']':
                    params.append(None)
                else:
                    return None
        elif not stack and char == ':':
            break
        elif not stack and not char.isspace():
            return None
    else:
        return None
    if len(params) != len(binders):
        return None
    for name, binder in zip(params, binders):
        if name is None:
            if binder.get('visibility') != 'instance_implicit':
                return None
        elif name != binder.get('name'):
            return None
    return header.rstrip()


def _item_review(item):
    fields = ('verdict', 'classification', 'book_ref', 'book_text', 'task_scope', 'task_binders')
    return {key: item[key] for key in fields if key in item}


def _responses(audit):
    return [{k: row[k] for k in ('id', 'decision', 'reason')} for row in audit.get('revision_responses', [])]


def _unused_review(audit, alarm):
    review = alarm or audit
    if alarm or review.get('reviewed_hypotheses'):
        fields = ('auditor', 'verdict', 'summary', 'reviewed_targets', 'reviewed_hypotheses')
        return {key: review[key] for key in fields if key in review}


def build(task: dict, check: dict, audit: dict, status: str, libraries: dict, *, alarm=None) -> dict:
    """Keep the Auditor's reading separate from the Formalizer's clause and binder evidence."""
    problems = fidelity.problems(check, task['targets'])
    if problems:
        raise ValueError('\n'.join(problems))
    for review in (audit, alarm):
        if review and review.get('fingerprint') and review['fingerprint'] != fidelity.fingerprint(check):
            raise ValueError('The audit covers different statements or correspondence')
    surface = check['surface']
    verdicts = {v['name']: v for v in audit['items']}
    items = {}
    for entry in surface['items']:
        name = entry['name']
        if audit['verdict'] == 'PASS':
            review = _item_review(verdicts[name])
        else:
            review = _item_review(verdicts.get(name, {}))
            review.setdefault('verdict', 'open')
            review.setdefault('classification', 'Not reviewed')
            review['book_ref'] = review.get('book_ref') or ''
            review['book_text'] = review.get('book_text') or 'No reading was supplied for this item.'
        items[name] = {**entry, 'review': review}

    ordered, notes, targets = [], [], []
    inventory = fidelity.inventory(check)
    for target in task['targets']:
        tid = target['id']
        record = check['fidelity'][tid]
        targets.append(fidelity.reading(tid, record))
        for name in check['mapping'][tid]:
            fact = check['facts'][name]
            clauses = [{k: c[k] for k in ('clause', 'classification', 'evidence', 'part', 'lean') if k in c}
                       for c in record['clauses'] if c['decl'] == name]
            links = []
            for link in record.get('links', []):
                if link['decl'] != name:
                    continue
                excerpt = {k: link[k] for k in ('phrase', 'lean', 'definition', 'evidence') if k in link}
                if 'definition' in link:
                    path = fidelity.definition_path(surface, name, link['definition'])
                    excerpt['path'] = [n for n in path if n in items]
                links.append(excerpt)
            evidence = {h['binder']: h for h in record['hypotheses'] if h['decl'] == name}
            descriptions = {v['variable']: v for v in record.get('variables', []) if v['decl'] == name}
            variables = []
            for i, v in enumerate(fact.get('variables', []), 1):
                info = descriptions.get(i, {})
                variables.append(dict(v, variable=i, **{k: info[k] for k in ('classification', 'evidence', 'symbol')
                                                        if k in info}))
            binders = []
            for binder in inventory[name]:
                info = evidence[binder['binder']]
                binders.append({**binder, **{k: info[k] for k in ('classification', 'evidence', 'phrase') if k in info}})
            ordered.append({**items[name], 'target': tid, 'book': record['book'], 'clauses': clauses, 'links': links,
                            'signature': _signature(items[name], binders),
                            'lean_signature': fact.get('signature'),
                            'binders': binders, 'variables': variables, 'conclusion': fact.get('conclusion'),
                            'full_type': fact.get('full_type'), 'axioms': fact.get('axioms')})
    for item in items.values():
        if item['role'] != 'main':
            ordered.append(item)
        if item['role'] == 'instance':
            notes.append(f"Project instance `{item['name']}` is part of the statements.")
    unused = trusted.unused_hypotheses(check)
    checks = {'stage': check.get('stage'), 'passed': check.get('passed'),
              'sorry_warnings': check.get('build', {}).get('sorry_warnings'),
              'unused_hypotheses': len(unused),
              'audit_stage': audit.get('stage'), 'fingerprint': audit.get('fingerprint')}
    review = _unused_review(audit, alarm)
    if review:
        checks['unused_review'] = review
    return {'schema': 1, 'task': task.get('id'), 'status': status, 'hash': surface['hash'],
            'checks': checks, 'targets': targets,
            'libraries': libraries, 'auditor': audit.get('auditor'), 'verdict': audit['verdict'],
            'items': ordered, 'notes': notes, 'library': check.get('library', []),
            'revision_responses': _responses(audit)}


def preview(task, check, audit, libraries, *, reason=''):
    """Read the exact submission sent to review, without attributing proof results to it."""
    status = 'Needs review' if reason else 'Statements approved · Proofs pending'
    data = build(task, check, audit, status, libraries)
    data['terminal'] = 'needs_review' if reason else 'initial'
    data['checks'].pop('unused_hypotheses', None)
    data['checks'].pop('unused_review', None)
    data['checks']['source_hash'] = check.get('source_hash')
    for item in data['items']:
        if item['role'] == 'main':
            item.pop('axioms', None)
            for b in item['binders']:
                b.pop('effectively_used', None)
                b.pop('used_in_proof', None)
    if reason:
        data['notice'] = reason
        data['findings'] = audit.get('findings', [])
        if isinstance(audit.get('summary'), str) and audit['summary']:
            data['notes'].append(audit['summary'])
        for key, label in [('missing_targets', 'Unreviewed targets'), ('missing_items', 'Unreviewed items'),
                           ('open_items', 'Open items'), ('drift', 'Mismatches'),
                           ('missing_hypotheses', 'Unreviewed assumptions'),
                           ('unresolved_revisions', 'Unresolved revision questions')]:
            if audit.get(key):
                data['notes'].append(label + ' · ' + ', '.join(map(str, audit[key])))
    return data


def save_initial(root, data, check):
    """Keep the approved comparison version independent of later edits."""
    path = Path(root) / INITIAL
    atomic_json(path, dict(reader=data, hashes=check['surface']['hashes'], mapping=check['mapping'],
                           fidelity=check['fidelity']))
    return sha256_file(path)


def load_initial(root, digest):
    path = Path(root) / INITIAL
    if path.is_symlink() or sha256_file(path) != digest:
        raise ValueError('The initial statement snapshot changed.')
    return read_json(path, unique=True)


def comparison_snapshot(root, digest):
    """Only use an intact baseline as context for the review."""
    try:
        return load_initial(root, digest)
    except (OSError, ValueError):
        return None


def add_comparison(root, digest, data, check, *, resume_from=None):
    """A missing baseline must not hide the current review or become a new first approval."""
    try:
        initial = load_initial(resume_from or root, digest)
        compare(data, check, initial)
        if resume_from:
            atomic_json(Path(root) / INITIAL, initial)
    except (OSError, ValueError):
        data['notes'].append('The initial statement snapshot could not be validated for comparison.')


def _comparison_text(a, b):
    """Show the shortest checked representation that exposes the change."""
    if not a and not b:
        return None, None
    if (a or b)['role'] == 'main':
        fields = ('lean_signature', 'type', 'full_type')
    else:
        fields = ('source', 'type')
    for field in fields:
        left, right = (item and item.get(field) for item in (a, b))
        if (not a or left) and (not b or right) and left != right:
            return left, right
    return a and a['type'], b and b['type']


def compare(data, check, initial):
    """Compare Lean's elaborated declarations, ignoring proof edits and file locations."""
    first = initial['reader']
    if first['checks']['source_hash'] != check.get('source_hash') or first['libraries'] != data['libraries']:
        raise ValueError('The initial snapshot belongs to another source or Lean environment.')
    if first.get('revision_baseline'):
        data['compares_previous'] = True
    if first['checks']['fingerprint'] == fidelity.fingerprint(check):
        data['statements_unchanged'] = True
        return

    old, new = initial['hashes'], check['surface']['hashes']
    before = {i['name']: i for i in first['items']}
    after = {i['name']: i for i in data['items']}
    changes = []
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) != new.get(name):
            kind = 'Added' if name not in old else 'Removed' if name not in new else 'Changed'
            left, right = _comparison_text(before.get(name), after.get(name))
            changes.append(dict(name=name, kind=kind, before=left, after=right))
    links = []
    for target in data['targets']:
        tid = target['id']
        fields = []
        if initial['mapping'][tid] != check['mapping'][tid]:
            fields.append('declarations')
        a, b = initial['fidelity'][tid], check['fidelity'][tid]
        fields.extend(k for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k))
        if fields:
            links.append(dict(target=tid, fields=fields))
    data['changes'] = dict(declarations=changes, correspondence=links)
    data['initial'] = first


def template_text(path=None) -> str:
    text = Path(path or TEMPLATE).read_text(encoding='utf-8')
    if text.count(MARKER) != 1:
        raise ValueError(f'HTML template must contain {MARKER} exactly once')
    return text


def render(data: dict, fmt: str, template=None) -> str:
    if not isinstance(data, dict) or data.get('schema') != 1 or not isinstance(data.get('items'), list):
        raise ValueError('expected a version 1 report')
    if not any(i['role'] == 'main' for i in data['items']):
        raise ValueError('report has no statements')
    if fmt == 'md':
        if template is not None:
            raise ValueError('an HTML template requires HTML output')
        return trusted.render_report(data, data['status'], notes=data['notes'])
    if fmt != 'html':
        raise ValueError(f'unknown report format {fmt!r}')
    items = []
    for row in data['items']:
        if row['role'] == 'main' and row.get('name') and not row.get('signature'):
            header = _signature(row, row.get('binders', []))
            if header:
                row = dict(row, signature=header)
        items.append(row)
    data = dict(data, items=items)
    if note := trusted.counterexamples(data):
        data['counterexample_markdown'] = note
    # No literal tag, including a closing script tag, may come from the evidence.
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace('<', r'\u003c')
    page = template_text(template)
    toolchain = (data.get('libraries') or {}).get('lean_toolchain')
    version = re.fullmatch(r'(?:leanprover/lean4:)?v?(4\.[0-9]+\.[0-9]+)', str(toolchain))
    page = page.replace('{{LEAN_REFERENCE_VERSION}}', version[1] if version else 'latest')
    if SYNTAX_MARKER in page:
        syntax = read_json(TEMPLATE.with_name('lean-syntax.json'), unique=True)
        page = page.replace(SYNTAX_MARKER, json.dumps(syntax, ensure_ascii=False).replace('<', r'\u003c'))
    if MATH_MARKER in page:
        math = ''
        if any(token in payload for token in (r'\\(', r'\\[', '$')):
            vendor = TEMPLATE.parent / 'vendor' / 'katex'
            license_text = (vendor / 'LICENSE').read_text(encoding='utf-8')
            script = (vendor / 'katex.min.js').read_text(encoding='utf-8')
            styles = (vendor / 'katex.min.css').read_text(encoding='utf-8')
            math = f'<style>{styles}</style><script>/*! KaTeX 0.19.1\n{license_text}*/\n{script}</script>'
        if re.search(r'[\U0001D400-\U0001D7FF]', payload):
            letters = TEMPLATE.parent / 'vendor' / 'math-alphanumerics.css'
            math += '<style>' + letters.read_text(encoding='utf-8') + '</style>'
        page = page.replace(MATH_MARKER, math)
    return page.replace(MARKER, payload)


def verified_record(path, result, reviews):
    details = result[WORKFLOW_DETAILS]
    primary, alarm = reviews
    record = read_json(path, unique=True)
    checks = record['checks']
    items = {i['name']: _item_review(i) for i in primary['items']}
    terminal = result['terminal']
    stage = 'partial' if terminal == 'partial' else 'final'
    if (record.get('terminal', 'delivered') != terminal or sha256_file(path) != details.get('report_hash')
            or record['verdict'] != 'PASS'
            or record['auditor'] != primary['auditor'] or checks['audit_stage'] != primary['stage']
            or sorted(t['id'] for t in record['targets']) != sorted(primary['reviewed_targets'])
            or {i['name'] for i in record['items']} != items.keys()
            or any(i['review'] != items[i['name']] for i in record['items'])
            or checks.get('unused_review') != _unused_review(primary, alarm)
            or record.get('revision_responses', []) != _responses(primary)
            or record['libraries'] != result['libraries']
            or not checks['passed'] or checks['stage'] != stage
            or checks['fingerprint'] != details['frozen_fingerprint']
            or checks['delivery_commit'] != result['checkpoint']
            or any(checks[k] != result[k] for k in ('project_hash', 'source_hash'))):
        raise ValueError('Report evidence does not match the verified revision.')
    return record


def export(root, fmt='html', template=None) -> Path:
    root = Path(root)
    result = read_json(root / 'result.json', unique=True)
    if result['terminal'] not in ('delivered', 'partial'):
        raise ValueError('Only full and partial results can be rendered again. Open the saved statement preview.')
    try:
        snapshot.verified_files(root, result)
        reviews = snapshot.approvals(root, result, allow_partial=True)
        path = saved_record(root / 'report', result)
        data = verified_record(path, result, reviews)
    except (OSError, ValueError):
        invalidate(root, result)
        raise
    dest = _render_file(root, data, fmt, template)
    if not result[WORKFLOW_DETAILS].get('report_file'):
        if path.name == LEGACY_RECORD:
            path.rename(root / RECORD)
        _set_reader(result, dest.name)
        atomic_json(root / 'result.json', result)
    return dest


def _render_file(root, data, fmt, template):
    text = render(data, fmt, template)
    if note := trusted.counterexamples(data):
        atomic_write(root / 'COUNTEREXAMPLE.md', note.encode('utf-8'))
    dest = root / f'REPORT.{fmt}'
    atomic_write(str(dest), text.encode('utf-8'))
    return dest


def show_preview(root, data, fmt, template):
    return _render_file(Path(root), data, fmt, template).name


def invalidate(root, result):
    """Retire the current reader while preserving a copy of the last rendered snapshot."""
    root = Path(root)
    previous = root / 'report/previous'
    for path in [root / RECORD, root / 'report' / LEGACY_RECORD, root / PARTIAL_RECORD, root / 'COUNTEREXAMPLE.md',
                 root / 'acceptance.json', root / 'acceptance-facts.md',
                 *(root / f'{name}.{fmt}' for fmt in FORMATS for name in ('REPORT', 'TRUSTED'))]:
        if path.is_file():
            previous.mkdir(parents=True, exist_ok=True)
            path.replace(previous / path.name)
    _set_reader(result, None)
    result.pop('acceptance', None)
    atomic_json(root / 'result.json', result)


def publish(root, result, check, fmt, template, reviews):
    root = Path(root)
    approved, alarm = reviews
    task = snapshot.targets(root / 'input')
    terminal = result['terminal']
    partial = terminal == 'partial'
    if (terminal not in ('partial', 'delivered') or not check['passed']
            or check['stage'] != ('partial' if partial else 'final')):
        raise ValueError('Report requires a successful check for this run status.')
    status = 'Partial results · Statement audit passed' if partial else 'Verified · Statement audit passed'
    record = build(task, check, approved, status, result['libraries'], alarm=alarm)
    record['terminal'] = terminal
    for target, outcome in zip(record['targets'], snapshot.outcomes(task, terminal, check)):
        target['status'] = outcome['status']
    proved = set()
    for item in record['items']:
        if item['role'] != 'main':
            continue
        fact = check['facts'][item['name']]
        item['status'] = snapshot.declaration_status(fact, terminal)
        if item['status'] in ('verified', 'proved'):
            proved.add(item['name'])
        else:
            for binder in item['binders']:
                binder.pop('used_in_proof', None)
                binder.pop('effectively_used', None)
        if item['status'] == 'counterexample_verified':
            neg = dict(fact['counterexample'])
            neg['note'] = neg.pop('doc', None)
            item['counterexample'] = neg
    if partial:
        record['checks']['unused_hypotheses'] = sum(
            name in proved for name, _ in trusted.unused_hypotheses(check))
    record['checks'].update(source_hash=result['source_hash'], project_hash=result['project_hash'],
                            delivery_commit=result['checkpoint'])
    if digest := result[WORKFLOW_DETAILS].get('initial_hash'):
        add_comparison(root, digest, record, check)
    path = root / record_path(result)
    atomic_json(path, record)
    result[WORKFLOW_DETAILS]['report_hash'] = sha256_file(path)
    filename = _render_file(root, record, fmt, template).name
    _set_reader(result, filename)
