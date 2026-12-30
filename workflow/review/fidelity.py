"""Match the Formalizer's source references to Lean's declarations and binders."""
from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from pathlib import Path

from ..common import read_json

CLASSES = ('Source', 'Encoding', 'Drift')
PATH = 'blueprint/fidelity.json'
FINGERPRINT_PREFIX = 'v2:'


def snapshot(work: str) -> dict:
    """Read the evidence from the same copy that Lean checked."""
    notes = Path(work, 'DEVIATIONS.md')
    try:
        deviations = notes.read_text(encoding='utf-8') if notes.exists() else None
        return {'fidelity': read_json(Path(work, PATH), unique=True), 'deviations': deviations}
    except FileNotFoundError:
        return {'evidence_error': f'Write {PATH}. Run ./wf check --stage statements for the binder inventory.'}
    except (OSError, ValueError) as e:
        return {'evidence_error': f'Cannot read the source records: {e}'}


def require_current(fingerprint):
    if not isinstance(fingerprint, str) or not fingerprint.startswith(FINGERPRINT_PREFIX):
        raise ValueError('This audit uses an older fingerprint. Resume the original run for a fresh audit.')


def fingerprint(check: dict) -> str:
    data = [check['surface']['hash'], check['mapping'], check['fidelity']]
    entries = check['fidelity']
    if isinstance(entries, dict) and any(isinstance(e, dict) and e.get('variables') for e in entries.values()):
        data.append({name: variable_inventory(fact) for name, fact in check['facts'].items()})
    if 'source_hash' in check:
        data.append(check['source_hash'])
    return FINGERPRINT_PREFIX + hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def inventory(check: dict) -> dict:
    return {name: [{'binder': i, **b} for i, b in enumerate(fact['binders'], 1)]
            for name, fact in check['facts'].items() if isinstance(fact.get('binders'), list)}


def variable_inventory(fact):
    return [dict(variable=i, **{k: v[k] for k in ('name', 'quantifier', 'type', 'scope')})
            for i, v in enumerate(fact.get('variables', []), 1)]


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


_MATH = re.compile(r'\\\((.*?)\\\)|\\\[(.*?)\\\]|\$\$(.*?)\$\$|\$([^$\n]+)\$', re.S)


def definition_path(surface, root, name):
    """Use Lean's type and definition references. Never follow the proof of a theorem."""
    graph = surface.get('dependencies', {})
    todo, seen = deque([(root, [])]), {root}
    while todo:
        parent, path = todo.popleft()
        for child in graph.get(parent, ()):
            if child == name:
                return path + [child]
            if child not in seen:
                seen.add(child)
                todo.append((child, path + [child]))
    return []


def _excerpt(text, quote, spans, key):
    flat = ' '.join((text or '').split())
    excerpt = ' '.join(quote.split()) if _text(quote) else ''
    start = flat.find(excerpt)
    if not excerpt or start < 0 or start != flat.rfind(excerpt):
        return False
    spans.setdefault(key, []).append((start, start + len(excerpt)))
    return True


def _in_code(source, quote):
    """Exclude matches in documentation and line comments, including nested block comments."""
    depth, start = 0, 0
    code = []
    for token in re.finditer(r'/-|-/|--|".*?(?<!\\)"', source):
        if token.start() < start:
            continue
        if not depth:
            code.append(source[start:token.start()])
        start = token.end()
        if token[0] == '/-':
            depth += 1
        elif token[0] == '-/' and depth:
            depth -= 1
        elif token[0] == '--' and not depth:
            start = source.find('\n', start)
            if start < 0:
                start = len(source)
        elif not depth:
            code.append(token[0])
    if not depth:
        code.append(source[start:])
    return ' '.join(quote.split()) in ' '.join(''.join(code).split())


def _links(tid, entry, names, lead, clauses, spans, facts, surface):
    links = entry.get('links', [])
    if not isinstance(links, list):
        yield f'{tid}.links must be a list'
        return
    definitions = {x['name']: x for x in surface['items'] if x['role'] != 'main'}
    for i, link in enumerate(links):
        where = f'{tid}.links[{i}]'
        if not isinstance(link, dict) or link.get('decl') not in names:
            yield f'{where} needs a declaration mapped to {tid}'
            continue
        d, phrase = link['decl'], link.get('phrase')
        passages = [('', lead)] + [(p, s) for decl, p, s in clauses if decl == d]
        hits = [(p, s) for p, s in passages if _text(phrase) and phrase in s]
        if len(hits) != 1 or hits[0][1].find(phrase) != hits[0][1].rfind(phrase):
            yield f'{where}.phrase must occur exactly once in the lead or a clause for {d}'
            continue
        part, text = hits[0]
        start = text.index(phrase)
        end = start + len(phrase)
        if any(m.start() < pos < m.end() for m in _MATH.finditer(text) for pos in (start, end)):
            yield f'{where}.phrase must include the entire source formula and its delimiters'
        spans.setdefault(('source', part, text), set()).add((start, end))
        if 'evidence' in link and not _text(link['evidence']):
            yield f'{where}.evidence must be a nonempty explanation'
        if 'definition' in link:
            name = link['definition']
            if not _text(name) or name not in definitions or not definition_path(surface, d, name):
                yield f'{where}.definition must name a local definition used by the statement of {d}'
                continue
            source = definitions[name].get('source') or ''
            quote = link.get('lean')
            if not _excerpt(source, quote, spans, ('definition', d, name)):
                yield f'{where}.lean must occur once in the source of {name}'
            elif not _in_code(source, quote):
                yield f'{where}.lean must quote code in {name}, outside comments'
        elif not _excerpt(facts[d].get('conclusion'), link.get('lean'), spans, ('lean', d)):
            yield f'{where}.lean must occur once in the Lean conclusion for {d}'


def _problems(tid, entry, names, binders, facts, require_variables, surface):
    if not isinstance(entry, dict) or not _text(entry.get('book')):
        yield f'{tid} needs a book reference'
        return
    required = {(d, b['binder']) for d in names for b in binders[d]}
    covered, seen = set(), set()
    lead = entry.get('lead', '')
    if 'lead' in entry and not _text(lead):
        yield f'{tid}.lead must contain the shared source text'
        lead = ''
    parts, spans, clauses = [], {}, []
    for key in ('clauses', 'hypotheses'):
        rows = entry.get(key)
        if not isinstance(rows, list):
            yield f'{tid}.{key} must be a list'
            continue
        for i, row in enumerate(rows):
            where = f'{tid}.{key}[{i}]'
            if not isinstance(row, dict) or row.get('decl') not in names:
                yield f'{where} needs a declaration mapped to {tid}'
                continue
            d = row['decl']
            kind = row.get('classification')
            if kind == 'Drift':
                yield f'{where} marks Drift in {d}. Restore the source statement before requesting an audit.'
            elif kind not in CLASSES or not _text(row.get('evidence')):
                yield f'{where} needs a Source or Encoding classification and evidence'
            if key == 'clauses':
                if 'lean' in row and not _excerpt(facts[d].get('conclusion'), row['lean'], spans, ('lean', d)):
                    yield f'{where}.lean must occur once in the Lean conclusion for {d}'
                if not _text(row.get('clause')):
                    yield f'{where} needs a source clause'
                part = row.get('part', '')
                if 'part' in row and not _text(part):
                    yield f'{where}.part must be a nonempty source label'
                elif not parts or part != parts[-1]:
                    if part and part in parts:
                        yield f'{where} repeats part {part} out of source order'
                    parts.append(part)
                if _text(row.get('clause')) and isinstance(part, str):
                    clauses.append((d, part, row['clause']))
                covered.add(d)
            else:
                if 'phrase' in row:
                    phrase = row['phrase']
                    # Shared conditions take precedence. A part-specific condition
                    # must belong to exactly one clause of this declaration.
                    matches = []
                    if _text(phrase):
                        matches = [('', lead)] if phrase in lead else [
                            (part, text) for decl, part, text in clauses if decl == d and phrase in text]
                    if len(matches) != 1 or matches[0][1].find(phrase) != matches[0][1].rfind(phrase):
                        yield f'{where}.phrase must occur exactly once in {tid}.lead or one clause for {d}'
                    else:
                        part, text = matches[0]
                        start = text.index(phrase)
                        spans.setdefault(('source', part, text), set()).add((start, start + len(phrase)))
                n = row.get('binder')
                if type(n) is not int or (d, n) not in required:
                    yield f'{where} has unknown binder {n!r} for {d}'
                elif (d, n) in seen:
                    yield f'{where} repeats binder {n} of {d}'
                else:
                    seen.add((d, n))
    if 'links' in entry:
        yield from _links(tid, entry, names, lead, clauses, spans, facts, surface)
    if require_variables and 'variables' not in entry and any(facts[d].get('variables') for d in names):
        yield f'{tid}.variables must cover the quantified variables listed by the statement check'
    if 'variables' in entry:
        rows = entry['variables']
        expected = {(d, v['variable']) for d in names for v in variable_inventory(facts[d])}
        if not isinstance(rows, list):
            yield f'{tid}.variables must be a list'
            return
        symbols = {d: [m[m.lastindex] for s in [lead] + [t for name, _, t in clauses if name == d]
                       for m in _MATH.finditer(s)] for d in names}
        for i, row in enumerate(rows):
            where = f'{tid}.variables[{i}]'
            if (not isinstance(row, dict) or not _text(row.get('decl')) or type(row.get('variable')) is not int
                    or (row['decl'], row['variable']) not in expected):
                yield f'{where} requires a distinct quantified variable from the Lean inventory'
                continue
            expected.remove((row['decl'], row['variable']))
            if row.get('classification') not in ('Source', 'Encoding') or not _text(row.get('evidence')):
                yield f'{where} needs a Source or Encoding classification and evidence'
            if 'symbol' in row and (not _text(row['symbol']) or not any(
                    row['symbol'] in s for s in symbols[row['decl']])):
                yield f'{where}.symbol must be copied from a source formula for this declaration'
        for d, number in sorted(expected):
            yield f'{tid} omits quantified variable {number} of {d}'
    for key, intervals in spans.items():
        previous = 0
        for start, end in sorted(intervals):
            if start < previous:
                what = 'source phrases' if key[0] == 'source' else 'Lean excerpts'
                yield f'{tid} has overlapping {what}'
            previous = end
    for d in sorted(set(names) - covered):
        yield f'{tid} has no clause for {d}'
    for d, n in sorted(required - seen):
        yield f'{tid} omits binder {n} ({binders[d][n-1]["name"]}) of {d}'


def problems(check: dict, targets: list) -> list:
    """Check coverage against the original task and the elaborated surface before spending an audit."""
    surface = check.get('surface') or {}
    if not surface.get('hash'):
        return ['Lean inspection did not produce a trusted surface']
    ids = {t['id'] for t in targets}
    mapping, entries = check['mapping'], check.get('fidelity')
    if len(ids) != len(targets):
        return ['Task/targets.json has duplicate target IDs']
    if not ids or set(mapping) != ids:
        return [f'Task/mapping.json must cover exactly {sorted(ids)}']
    if check.get('evidence_error'):
        return [check['evidence_error']]
    if not isinstance(entries, dict) or set(entries) != ids:
        return [f'{PATH} must cover exactly {sorted(ids)}']
    mains = {item['name'] for item in surface['items'] if item['role'] == 'main'}
    binders = inventory(check)
    errors = []
    for tid, names in mapping.items():
        if not isinstance(names, list) or not names or not all(_text(d) for d in names) or len(set(names)) != len(names):
            errors.append(f'Task/mapping.json needs distinct declaration names for {tid}')
        elif set(names) - (mains & binders.keys()):
            errors.append(f'{tid} needs Lean inspection and binders for each public declaration')
        else:
            errors.extend(_problems(tid, entries[tid], names, binders, check['facts'],
                                    check.get('stage') == 'statements', surface))
    if not errors:
        for name in sorted(mains.difference(*mapping.values())):
            errors.append(f'{name} has no mapped target')
    if check.get('stage') == 'final':
        errors.extend(check.get('plan_problems', []))
    return errors


def reading(tid: str, record: dict) -> dict:
    """Group checked clauses in source order. A phrase can name several declarations."""
    parts = []
    for row in record['clauses']:
        label = row.get('part', '')
        if not parts or parts[-1]['label'] != label:
            parts.append({'label': label, 'phrases': []})
        phrases = parts[-1]['phrases']
        if not phrases or phrases[-1]['text'] != row['clause']:
            phrases.append({'text': row['clause'], 'decls': []})
        names = phrases[-1]['decls']
        if row['decl'] not in names:
            names.append(row['decl'])
    return {'id': tid, 'book': record['book'], 'lead': record.get('lead', ''), 'parts': parts}
