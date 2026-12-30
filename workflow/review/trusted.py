"""Compute the trusted surface and prepare audit evidence.

The inspector follows the types of public declarations and the bodies of their local
definitions. Proof edits leave this surface unchanged.
"""
from __future__ import annotations

import hashlib
import json
import os

def _digest(value) -> str:
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def digest_entry(entry: dict, *, surface=False) -> None:
    """Reduce Lean's full expression encodings before saving or displaying inspection data."""
    if entry.get('missing') or entry.get('error'):
        return
    if entry.get('type_key') is None:
        raise ValueError(f"Missing elaborated type for {entry['name']}")
    entry['type_hash'] = _digest(entry.pop('type_key'))
    if surface:
        value = entry.pop('value_key')
        if value is None and entry['kind'] in ('def', 'opaque', 'inductive'):
            raise ValueError(f"Missing definition for {entry['name']}")
        entry['value_hash'] = _digest(value) if value is not None else None


def declaration_source(work: str, e: dict) -> str:
    """Declaration text from the file, by the range Lean recorded. Empty when unavailable."""
    mod, line, end = e.get('module') or '', e.get('line') or 0, e.get('end_line') or 0
    if not mod or not line:
        return ''
    path = os.path.join(work, mod.replace('.', '/') + '.lean')
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            lines = f.read().split('\n')
    except OSError:
        return ''
    end = max(line, min(end or line, line + 200))
    return '\n'.join(lines[line - 1:end]).rstrip()


def summarize(raw: dict, work: str) -> dict:
    entries = [e for e in raw.get('entries', []) if not e.get('missing')]
    missing = [e.get('name') for e in raw.get('entries', []) if e.get('missing')]
    roots = list(raw.get('roots', []))
    items = []
    for e in entries:
        if e.get('internal') or e.get('kind') in ('ctor', 'rec'):
            continue
        role = 'main' if e['name'] in roots else ('instance' if e.get('instance') else
                                                   ('structure' if e.get('kind') == 'inductive' else 'definition'))
        items.append({'name': e['name'], 'role': role, 'kind': e.get('kind'), 'module': e.get('module'),
                      'line': e.get('line'), 'end_line': e.get('end_line'), 'type': e.get('type'),
                      'source': declaration_source(work, e), 'uses_sorry': bool(e.get('uses_sorry'))})
        if role != 'main' and e.get('lean_signature'):
            items[-1]['lean_signature'] = e['lean_signature']
        if e.get('display_name') and e['display_name'] != e['name']:
            items[-1]['display_name'] = e['display_name']
    items.sort(key=lambda i: (0 if i['role'] == 'main' else 1, roots.index(i['name']) if i['name'] in roots else 0,
                              i['module'] or '', i['line'] or 0))
    hashes = {e['name']: [e['kind'], e['type_hash'], e['value_hash'], e['instance']] for e in entries}
    return {'hash': _digest(hashes), 'roots': roots, 'items': items, 'missing': missing, 'hashes': hashes,
            'dependencies': {e['name']: e['dependencies'] for e in entries if 'dependencies' in e},
            'sorry_entries': [e['name'] for e in entries if e.get('uses_sorry')],
            'n_entries': len(entries), 'external': raw.get('external', []), 'our_axioms': raw.get('our_axioms', []),
            'decls': raw.get('decls', [])}


def diff(old: dict, new: dict) -> list:
    """Surface entries added, removed or changed between two summaries, by declaration name."""
    a, b = old.get('hashes', {}), new.get('hashes', {})
    out = [f'{n} (changed)' for n in sorted(set(a) & set(b)) if a[n] != b[n]]
    out += [f'{n} (new)' for n in sorted(set(b) - set(a))]
    out += [f'{n} (removed)' for n in sorted(set(a) - set(b))]
    return out


def unused_hypotheses(check: dict) -> list:
    """Identify unused Prop hypotheses by declaration and one-based position, even for repeated names."""
    out = []
    for d in check.get('decls', []):
        f = (check.get('facts') or {}).get(d) or {}
        if f.get('kind') != 'theorem':
            continue
        for index, b in enumerate(f.get('binders') or [], 1):
            if b.get('is_prop') and b.get('effectively_used') is False:
                out.append((d, index))
    return out


def refuted_claims(surface: dict) -> set:
    return {d['name'] for d in surface.get('decls', []) if d.get('refuted_by')}


def problems(surface: dict, stage: str) -> list:
    out = []
    if surface.get('our_axioms'):
        out.append(f'the project declares axioms: {surface["our_axioms"]}')
    for name in surface.get('sorry_entries', []):
        role = 'statement' if name in surface['roots'] else 'definition'
        out.append(f'{role} {name} uses sorry in the audited surface')
    if surface.get('missing'):
        out.append(f'trusted surface roots not found: {surface["missing"]}')
    if stage in ('partial', 'final'):
        for decl in surface['decls']:
            if path := decl.get('refuted_path'):
                out.append('Proof uses a refuted claim: ' + ' → '.join(path))
    if stage == 'final':
        for decl in surface['decls']:
            if decl['sorry']:
                out.append(f"{decl['module']}: {decl['name']} uses sorry")
    return out


def audit_items(surface: dict) -> list:
    """Names the Auditor must give an item verdict on."""
    return [i['name'] for i in surface.get('items', [])]


def surface_markdown(surface: dict) -> str:
    """The Auditor's list of what to judge. Never truncated."""
    out = ['# Trusted surface', '',
           'Lean traced the target statements through their local definitions, structures and instances.', '',
           f'Surface hash: `{surface["hash"][:16]}`', '']
    for i in surface.get('items', []):
        out += [f'## {i["role"]}: `{i["name"]}` ({i["module"]}:{i["line"]})', '', '```lean', i['source'] or str(i['type']),
                '```', '']
        if i['role'] == 'main':
            out += ['Elaborated statement (implicit and instance arguments, section variables shown):', '', '```lean',
                    str(i['type']), '```', '']
        elif i.get('lean_signature'):
            out += ['Lean signature', '', '```lean', i['lean_signature'], '```', '']
    if surface.get('external'):
        out += ['## Library constants used directly by these items', '',
                'Check that each one means what the book means here (junk values such as `Real.log 0 = 0` or `x / 0 = 0`, '
                'truncated subtraction, `tsum` of a non-summable family).', '',
                ', '.join(f'`{c}`' for c in surface['external']), '']
    return '\n'.join(out) + '\n'


def counterexamples(record: dict) -> str:
    """Collect the checked negations in one standalone reading note."""
    out, seen = [], set()
    for item in record.get('items', []):
        neg = item.get('counterexample')
        if not neg or item.get('status') != 'counterexample_verified' or neg['name'] in seen:
            continue
        seen.add(neg['name'])
        out += [f"## {item['book']}", '', f"Lean verifies the negation of `{item['name']}`.", '']
        if neg.get('note'):
            out += [neg['note'].strip(), '']
        out += ['### Lean declarations', '', f"- Original claim · `{item['name']}`",
                f"- Verified negation · `{neg['name']}`",
                '- Axioms · ' + (', '.join(neg['axioms']) or 'none')]
        if neg.get('module'):
            loc = neg['module'].replace('.', '/') + '.lean'
            out.append(f"- Source · `{loc}`, line {neg['line']}")
        out += ['', '```lean', neg.get('type') or neg['source'], '```', '']
    if not out:
        return ''
    title = 'Counterexample' if len(seen) == 1 else 'Counterexamples'
    return '\n'.join([f'# {title}', '', *out])


def render_report(surface: dict, status: str, notes: list = None) -> str:
    """Markdown view of the same items the HTML reader displays."""
    out = ['# Formalization report', '', status, '']
    if surface.get('notice'):
        out += [surface['notice'], '']
    for finding in surface.get('findings', []):
        out += ['## ' + str(finding.get('id') or 'Review finding'), '', finding['claim'], '']
        for key, title in [('required_change', 'Requested change'), ('book_ref', 'Source'),
                           ('lean_ref', 'Lean'), ('witness', 'Witness')]:
            if finding.get(key):
                out += [f"**{title}** · {finding[key]}", '']
    if responses := surface.get('revision_responses'):
        out += ['## Revision review', '']
        for row in responses:
            out += [f"**{row['id']} · {row['decision'].capitalize()}**", '', row['reason'], '']
    previous = surface.get('compares_previous')
    baseline = 'the previous version' if previous else 'initial approval'
    if surface.get('statements_unchanged'):
        out += [f'Statements and source correspondence are unchanged since {baseline}.', '']
    if changes := surface.get('changes'):
        out += [f'## Changes since {baseline}', '']
        for change in changes['declarations']:
            out += [f"### {change['kind']} · `{change['name']}`", '']
            for key, label in [('before', 'Previous' if previous else 'Initial'), ('after', 'Current')]:
                if change[key]:
                    out += [label, '', '```lean', change[key], '```', '']
        for row in changes['correspondence']:
            out.append(f"- {row['target']} · Updated {', '.join(row['fields'])}")
        out.append('')
    targets = {t['id']: t for t in surface.get('targets', [])}
    seen = set()
    credit = surface.get('attribution', {}).get('review', 'Auditor')
    for i in surface['items']:
        main = i['role'] == 'main'
        review = i.get('review') or {}
        ref = review.get('book_ref') or ''
        title = f"{i['target']} · {i['book']} · " if 'target' in i else ''
        tid = i.get('target')
        if tid in targets and tid not in seen:
            target = targets[tid]
            seen.add(tid)
            out += [f"## {tid} · {target['book']}", '']
            if target.get('status'):
                out += ['**' + target['status'].replace('_', ' ').capitalize() + '**', '']
            if target.get('lead'):
                out += [target['lead'], '']
            for part in target['parts']:
                line = ' '.join(p['text'] for p in part['phrases'])
                out += [(part['label'] + ' ' + line).strip(), '']
        out += [f"## {title}`{i.get('display_name', i['name'])}`", '']
        if review:
            out += [f"**{credit}** · {review['classification']} · {review['verdict']} · {ref}", '',
                    review['book_text'], '']
            if review.get('task_scope'):
                out += ['**Task scope**', '', review['task_scope'], '']
        loc = (i['module'] or '').replace('.', '/') + '.lean'
        code = i['type'] if main else i['source'] or i['type']
        out += [f"**Lean** · {loc} · line {i['line']}", '', '```lean', str(code), '```', '']
        if not main and i.get('lean_signature'):
            out += ['**Lean signature**', '', '```lean', i['lean_signature'], '```', '']
        for clause in i.get('clauses', []):
            out.append(f"- {clause['clause']} · {clause['classification']} · {clause['evidence']}")
        for link in i.get('links', []):
            where = link.get('definition', i['name'])
            out += ['', f"**{link['phrase']}** · `{where}`", '', '```lean', link['lean'], '```', '']
            if link.get('evidence'):
                out += [link['evidence'], '']
        for b in i.get('binders', []):
            unused = ' (unused)' if b.get('is_prop') and b.get('effectively_used') is False else ''
            origin = 'Task scope' if b.get('binder') in review.get('task_binders', []) else b['classification']
            name = b.get('type') if b['name'].startswith('inst.') or '._hyg.' in b['name'] else b['name']
            out.append(f"- `{name}`{unused} · {origin} · {b['evidence']}")
        for v in i.get('variables', []):
            out.append(f"- {v['quantifier']} `{v['name']} : {v['type']}` · {v.get('evidence', '')}".rstrip(' ·'))
        if i.get('axioms') is not None:
            out += ['', 'Axioms · ' + (', '.join(i['axioms']) or 'none')]
        if neg := i.get('counterexample'):
            out += ['', f"### Verified negation · `{neg['name']}`", '']
            if neg.get('note'):
                out += [neg['note'], '']
            out += ['```lean', neg.get('source') or neg['type'], '```', '',
                    'Negation axioms · ' + (', '.join(neg['axioms']) or 'none')]
        out.append('')
    review = surface.get('checks', {}).get('unused_review', {})
    rows = review.get('reviewed_hypotheses', [])
    if rows:
        out += ['## Unused assumptions', '']
        for row in rows:
            out += [f"- `{row['declaration']}` #{row['binder']} · {row['decision']} · "
                    f"{row['reason']} ({row['source']})"]
        out.append('')
    if notes:
        out += ['## Attention', ''] + [f'- {n}' for n in notes] + ['']
    return '\n'.join(out)
