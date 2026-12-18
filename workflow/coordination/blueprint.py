"""Read leanblueprint proof sketches and group open Lean declarations by module."""
from __future__ import annotations

from collections import Counter
import os
import re

ENVS = ('definition', 'lemma', 'theorem', 'proposition', 'corollary')
ENV_RE = re.compile(r'\\begin\{(' + '|'.join(ENVS) + r')\}(.*?)\\end\{\1\}\s*(\\begin\{proof\}(.*?)\\end\{proof\})?', re.S)
INPUT_RE = re.compile(r'\\(?:input|include)\s*\{([^}]*)\}')
MACRO_ARG = r'\\{name}\s*\{{([^}}]*)\}}'


def _arg(name: str, text: str) -> list:
    out = []
    for m in re.finditer(MACRO_ARG.format(name=name), text):
        out += [x.strip() for x in m.group(1).split(',') if x.strip()]
    return out


def _strip(text: str) -> str:
    for name in ('label', 'lean', 'uses'):
        text = re.sub(MACRO_ARG.format(name=name), '', text)
    text = re.sub(r'\\(leanok|mathlibok|notready)\b', '', text)
    return re.sub(r'\n\s*\n+', '\n\n', text).strip()


def read_tex(root: str, files: dict | None = None, problems: list | None = None) -> str:
    """content.tex with \\input/\\include expanded, relative to blueprint/src, staying inside it."""
    src = os.path.join(os.path.realpath(root), 'blueprint', 'src')
    errors = problems if problems is not None else []
    seen, active, parts = set(), set(), []
    # Odd positions in a split are file references. Keep a stack for deeply nested plans.
    stack = [('blueprint/src', iter([(1, 'content.tex')]))]
    while stack:
        origin, chunks = stack[-1]
        chunk = next(chunks, None)
        if chunk is None:
            stack.pop()
            active.discard(origin)
            continue
        index, text = chunk
        if index % 2 == 0:
            parts.append(text)
            continue
        rel = text.strip()
        rel = rel if rel.endswith('.tex') else rel + '.tex'
        path = os.path.normpath(os.path.join(src, rel))
        if os.path.isabs(rel) or not path.startswith(src + os.sep) or os.path.realpath(path) != path:
            errors.append(f'{origin}: expected a file inside blueprint/src, got {rel}')
            continue
        name = os.path.relpath(path, src)
        if name in active:
            errors.append(f'{origin}: circular inclusion of {name}')
            continue
        if name in seen:
            continue
        if not os.path.isfile(path):
            errors.append(f'{origin}: missing blueprint file {name}')
            continue
        seen.add(name)
        active.add(name)
        with open(path, encoding='utf-8', errors='replace') as f:
            raw = f.read()
        if files is not None:
            files['blueprint/src/' + name] = raw
        text = re.sub(r'(?<!\\)%.*', '', raw)
        stack.append((name, enumerate(INPUT_RE.split(text))))
    return ''.join(parts)


def parse(root: str, files: dict | None = None) -> dict:
    """{'nodes': {label: node}, 'problems': [...]}. A node: kind, lean names, uses, proof_uses, statement, proof."""
    nodes, problems = {}, []
    tex = read_tex(root, files, problems)
    if not tex.strip() and not problems:
        problems.append('blueprint/src/content.tex not found or empty')
    for i, m in enumerate(ENV_RE.finditer(tex)):
        kind, body, proof = m.group(1), m.group(2), m.group(4) or ''
        labels = _arg('label', body)
        label = labels[0] if labels else f'_unlabelled_{i + 1}'
        if not labels:
            problems.append(f'a {kind} without \\label (number {i + 1})')
        if label in nodes:
            problems.append(f'duplicate label {label}')
        nodes[label] = {'label': label, 'kind': kind, 'lean': _arg('lean', body), 'uses': _arg('uses', body),
                        'proof_uses': _arg('uses', proof), 'statement': _strip(body), 'proof': _strip(proof),
                        'mathlibok': '\\mathlibok' in body}
    for n in nodes.values():
        for u in n['uses'] + n['proof_uses']:
            if u not in nodes:
                problems.append(f'{n["label"]} uses unknown label {u}')
    return {'nodes': nodes, 'problems': problems}


def snapshot(root: str, decls: list) -> dict:
    """Keep the plan reachable from content.tex and check each public result."""
    files = {}
    plan = parse(root, files)
    index = node_of(plan)
    errors = list(plan['problems'])
    for name in decls:
        node = index.get(name)
        if not node or not node['statement']:
            errors.append(f'Add a statement with \\lean{{{name}}} to blueprint/src/content.tex')
        elif node['kind'] == 'definition':
            errors.append(f'{name} is a target theorem. Use a theorem or lemma environment in the blueprint')
        elif not node['proof']:
            errors.append(f'Add a proof sketch after {name} in the blueprint')
    return {'blueprint': files, 'plan_problems': errors}


def node_of(bp: dict) -> dict:
    """Lean name -> blueprint node."""
    out = {}
    for n in bp['nodes'].values():
        for x in n['lean']:
            out.setdefault(x, n)
    return out


def branches(facts: dict, open_decls: list, min_size: int = 3) -> list:
    """Modules with at least `min_size` declarations whose proofs still use sorry, largest first. Modules holding
    main declarations count too: their statements are frozen, so their proofs can be handed out like any other.

    facts: declaration name -> {'module': ...}; open_decls: declarations whose proofs still use sorry.
    """
    by_mod = {}
    for d in open_decls:
        mod = (facts.get(d) or {}).get('module')
        if mod:
            by_mod.setdefault(mod, []).append(d)
    out = [{'module': m, 'decls': sorted(ds)} for m, ds in by_mod.items() if len(ds) >= min_size]
    return sorted(out, key=lambda b: (-len(b['decls']), b['module']))


def decide_mode(branch_list: list) -> str:
    """'L' when at least two modules have enough open work to run at the same time: the Formalizer keeps the
    largest, workers take the next ones."""
    return 'L' if len(branch_list) >= 2 else 'S'


def user_name(n: str) -> str:
    """Attribute an auxiliary constant (a component starting with `_`, e.g. foo._proof_1) to its declaration."""
    parts = n.split('.')
    for i, p in enumerate(parts):
        if p.startswith('_') and i > 0:
            return '.'.join(parts[:i])
    return n


def worker_order(bp: dict, modules: list, keep: str = '') -> list:
    """Alternate shared prerequisites with large proofs. Dependencies never block dispatch."""
    owner = {d: b['module'] for b in modules for d in b['decls']}
    by_label = {label: {owner[d] for d in map(user_name, node['lean']) if d in owner}
                for label, node in bp['nodes'].items()}
    deps = {b['module']: set() for b in modules}
    for label, node in bp['nodes'].items():
        for module in by_label[label]:
            for used in node['uses'] + node['proof_uses']:
                deps[module].update(by_label.get(used, ()))
            deps[module].discard(module)

    users = Counter(m for inputs in deps.values() for m in inputs)
    # The Formalizer also benefits from prerequisites, but owns its module.
    pending = [b for b in modules if b['module'] != keep]
    pending.sort(key=lambda b: (-len(b['decls']), -users[b['module']]))
    shared = sorted((b for b in pending if users[b['module']] >= 2),
                    key=lambda b: -users[b['module']])
    ordered, selected = [], set()
    large = iter(pending)
    for branch in shared:
        if branch['module'] in selected:
            continue
        ordered.append(branch)
        selected.add(branch['module'])
        other = next((b for b in large if b['module'] not in selected), None)
        if other:
            ordered.append(other)
            selected.add(other['module'])
    return ordered + [b for b in pending if b['module'] not in selected]


def card(bp: dict, decls: list, module: str) -> str:
    """The worker's task description, taken from the blueprint. The Lean files and the book are authoritative."""
    by_name = node_of(bp)
    lines = [f'Module `{module}`: prove every declaration in it that still uses `sorry`.', '']
    shown = set()
    for d in decls:
        n = by_name.get(d)
        if n is None:
            lines += [f'- `{d}`: no blueprint entry.', '']
            continue
        if n['label'] in shown:
            continue
        shown.add(n['label'])
        lines += [f'## {n["kind"]} `{n["label"]}` (Lean: {", ".join(n["lean"])})', '', n['statement'] or '(no text)', '']
        deps = dict.fromkeys(n['uses'] + n['proof_uses'])
        if deps:
            names = [f'{u} ({", ".join(bp["nodes"][u]["lean"])})' if u in bp['nodes'] and bp['nodes'][u]['lean'] else u
                     for u in deps]
            lines += ['Uses: ' + '; '.join(names), '']
        if n['proof']:
            lines += ['Proof sketch:', '', n['proof'], '']
    return '\n'.join(lines).rstrip() + '\n'
