"""Build and inspect a workspace snapshot. Report elaborated types, binders and proof dependencies."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import defaultdict, deque
from pathlib import Path

from . import references
from ..common import CLI_EXCLUDES, read_json, sha256_file
from ..coordination import blueprint, contracts
from ..review import fidelity, trusted
from .libraries import PINNED, check_packages
from .sandbox import LocalLake

STANDARD_AXIOMS = {'propext', 'Classical.choice', 'Quot.sound'}
IMPORT = re.compile(r'^\s*(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?([A-Za-z0-9_.«»]+)', re.M)
SUSPECT = re.compile(r'\b(native_decide|implemented_by|extern|unsafe)\b|linter\.unusedVariables\s+false')
BUILD_TIMEOUT = 3600
INSPECT_TIMEOUT = 1200


def module_of(path: str) -> str:
    return path[:-len('.lean')].replace('/', '.')


def closure_from_root(work: str, root: str = 'Formal') -> set:
    """Estimate imports for Worker scheduling. Verification uses Lean's imported module list."""
    seen, stack = set(), [root]
    while stack:
        m = stack.pop()
        if m in seen:
            continue
        seen.add(m)
        p = os.path.join(work, m.replace('.', '/') + '.lean')
        if not os.path.isfile(p):
            continue
        with open(p, encoding='utf-8', errors='replace') as f:
            text = f.read()
        stack += [i for i in IMPORT.findall(text) if i.split('.')[0] == 'Formal']
    return seen


def formal_files(work: str) -> list:
    out = []
    if os.path.isfile(os.path.join(work, 'Formal.lean')):
        out.append('Formal.lean')
    for d, _dirs, files in os.walk(os.path.join(work, 'Formal')):
        for n in files:
            if n.endswith('.lean'):
                out.append(os.path.relpath(os.path.join(d, n), work))
    return sorted(out)


def template_files(src: str) -> dict:
    """Only the import-only starter may be left unused by the project."""
    starter = 'Formal/Basic.lean'
    path = Path(src, starter)
    if path.is_file() and all(IMPORT.fullmatch(line) for line in path.read_text(encoding='utf-8').splitlines()
                              if line.strip()):
        return {starter: sha256_file(path)}
    return {}


def summarize_build(log: str) -> dict:
    errors = re.findall(r'^error:.*$', log, re.M)
    sorries = len(re.findall(r"declaration uses [`']?sorry", log))
    return {'errors': len(errors), 'first_errors': errors[:40], 'sorry_warnings': sorries}


def _mark_refutations(decls):
    """Keep one shortest chain to a checked negation. Discard the temporary proof graph."""
    users = defaultdict(list)
    by_name = {d['name']: d for d in decls}
    pending = deque()
    for d in decls:
        for dep in d.pop('refs'):
            users[dep].append(d['name'])
        neg = d.pop('counterexample')
        if neg and set(neg['axioms']) <= STANDARD_AXIOMS:
            d['refuted_by'] = neg['name']
            pending.append(d['name'])
    while pending:
        dep = pending.popleft()
        for name in users[dep]:
            d = by_name[name]
            if 'refuted_by' in d or 'refuted_path' in d:
                continue
            d['refuted_path'] = [name, *by_name[dep].get('refuted_path', [dep])]
            pending.append(name)


class Verifier:
    """One per episode; call from one thread at a time (the episode's verify queue)."""

    def __init__(self, sandbox: LocalLake, scratch: str, seed_pins: dict, targets: list, template: dict = None):
        self.sb, self.scratch, self.seed_pins, self.targets = sandbox, scratch, seed_pins, targets
        self.template = template or {}
        self.n = 0

    def _copy(self, live: str, overlay: dict = None) -> str:
        self.n += 1
        work = os.path.join(self.scratch, 'work')
        os.makedirs(work, exist_ok=True)
        subprocess.run(['rsync', '-rltp', '--checksum', '--delete', '--exclude=/.lake', '--exclude=/.wf', '--exclude=/.git',
                        '--exclude=/.wf-out', *CLI_EXCLUDES, live.rstrip('/') + '/', work + '/'], check=True)
        for rel, src in (overlay or {}).items():
            dst = os.path.join(work, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        return work

    def _inspect(self, work: str, module, decls: list, *, library=False, fact_decls=None) -> dict:
        """module: one module name, or a list of them (imported together)."""
        mods = [module] if isinstance(module, str) else list(module)
        os.makedirs(os.path.join(work, '.wf-out'), exist_ok=True)
        with open(os.path.join(work, '.wf-out', 'targets.txt'), 'w', encoding='utf-8') as f:
            f.write('\n'.join(decls) + '\n')
        # Integration needs facts about the assignment, but the audit must keep its original roots.
        facts_path = '.wf-out/targets.txt'
        if fact_decls is not None:
            facts_path = '.wf-out/fact-targets.txt'
            Path(work, facts_path).write_text('\n'.join(fact_decls) + '\n', encoding='utf-8')
        # Import the project modules before the inspection code.
        tools = Path(self.sb.tools_dir)
        parts = [tools / 'WfCore.lean', tools / 'WfMain.lean', tools / 'WfSurface.lean']
        if library:
            parts.append(tools / 'WfLibrary.lean')
        driver = '\n'.join([*(f'import {m}' for m in mods), 'import Lean',
                            *(p.read_text(encoding='utf-8') for p in parts)])
        Path(work, '.wf-out/WfAnalyze.lean').write_text(driver, encoding='utf-8')
        script = ['lake', 'env', 'lean', '.wf-out/WfAnalyze.lean']
        surface_path = os.path.join(work, '.wf-out', 'surface.json')
        refs = Path(work, '.wf-out/library.json')
        for output in (refs, Path(surface_path), Path(work, '.wf-out/facts.jsonl')):
            output.unlink(missing_ok=True)
        rc, log = self.sb.run(work, script,
                              INSPECT_TIMEOUT, env={'WF_TARGETS': '.wf-out/targets.txt',
                                                    'WF_FACT_TARGETS': facts_path,
                                                    'WF_OUT': '.wf-out/facts.jsonl',
                                                    'WF_SURFACE_OUT': '.wf-out/surface.json',
                                                    'WF_LIBRARY': '.wf-out/library.json',
                                                    'WF_MODULE_PREFIXES': 'Formal'})
        facts, surface = {}, None
        if rc == 0:
            try:
                with open(Path(work, '.wf-out/facts.jsonl'), encoding='utf-8') as f:
                    for line in f:
                        entry = json.loads(line)
                        trusted.digest_entry(entry)
                        if neg := entry.get('counterexample'):
                            neg['source'] = trusted.declaration_source(work, neg)
                        facts[entry['name']] = entry
                raw = read_json(surface_path, unique=True)
                _mark_refutations(raw['decls'])
                for entry in raw['entries']:
                    trusted.digest_entry(entry, surface=True)
                if (set(raw['roots']) != set(decls) or not isinstance(raw['modules'], list)
                        or not isinstance(raw['decls'], list)):
                    raise ValueError('Incomplete project inspection')
                surface = raw
            except (OSError, ValueError, KeyError, TypeError) as e:
                rc, log = 1, f'{log}\nCould not read Lean inspection: {e}'
        docs = read_json(refs) if library and rc == 0 and refs.is_file() else {}
        return {'rc': rc, 'log_tail': log[-4000:], 'facts': facts, 'surface': surface, 'library': docs}

    def _pin_problems(self, work: str) -> list:
        return [f'{name} was modified' for name in PINNED
                if name in self.seed_pins and (not os.path.exists(os.path.join(work, name))
                                               or sha256_file(os.path.join(work, name)) != self.seed_pins[name])]

    def check(self, live: str, stage: str) -> dict:
        """Whole-project check. stage=statements allows sorry; stage=final does not."""
        work = self._copy(live)
        problems = self._pin_problems(work)
        if problems:
            rc, log = 1, 'Skipped build because the dependency files changed.'
        else:
            rc, log = self.sb.run(work,
                                  ['lake', 'build'], BUILD_TIMEOUT)
        b = summarize_build(log)
        if rc != 0:
            problems.append(f'lake build failed (exit {rc}, {b["errors"]} errors)')
        mapping = {}
        mp = os.path.join(work, 'Task', 'mapping.json')
        try:
            mapping = read_json(mp, unique=True)
            if not isinstance(mapping, dict):
                raise ValueError('not an object')
        except (OSError, ValueError) as e:
            problems.append(f'Task/mapping.json unreadable: {e}')
            mapping = {}
        decls = []
        for t in self.targets:
            names = mapping.get(t['id'])
            if not (isinstance(names, list) and names and all(isinstance(x, str) and x for x in names)):
                problems.append(f'target {t["id"]} has no declaration in Task/mapping.json')
            else:
                decls += names
        decls = sorted(set(decls))
        suspect = []
        for f in formal_files(work):
            with open(os.path.join(work, f), encoding='utf-8', errors='replace') as h:
                for i, line in enumerate(h, 1):
                    if SUSPECT.search(line):
                        suspect.append(f'{f}:{i}: {line.strip()[:160]}')
        insp = {'facts': {}, 'rc': None, 'log_tail': '', 'surface': None}
        if rc == 0 and decls:
            insp = self._inspect(work, 'Formal', decls, library=stage in ('final', 'partial'))
            if insp['rc'] != 0:
                problems.append(f'inspection tool failed (exit {insp["rc"]}); facts unavailable, this says nothing about the mathematics')
            for d in decls if insp['rc'] == 0 else []:
                f = insp['facts'].get(d)
                if f is None or f.get('missing') or f.get('error'):
                    problems.append(f'declaration {d} not found: {(f or {}).get("error", "missing")}')
                    continue
                axioms = set(f.get('axioms', []))
                bad = axioms - STANDARD_AXIOMS - {'sorryAx'}
                if bad:
                    problems.append(f'{d} uses non-standard axioms {sorted(bad)}')
                if 'sorryAx' in axioms and stage == 'final':
                    problems.append(f'{d} depends on sorry')
        surface = None
        if insp.get('surface') is not None:
            raw = insp['surface']
            imported = set(raw['modules'])
            orphan = [f for f in formal_files(work) if module_of(f) not in imported
                      and self.template.get(f) != sha256_file(os.path.join(work, f))]
            if orphan and stage in ('resume', 'dispatch'):
                # An integrated helper can precede the Formalizer's import of that helper.
                rc, extra = self.sb.run(work, ['lake', 'build', *(module_of(f) for f in orphan)], BUILD_TIMEOUT)
                if rc:
                    problems.append('A detached helper failed to rebuild: ' + extra[-1000:])
            elif orphan:
                problems.append(f'modules not reached from Formal.lean, so not built: {orphan}')
            local_theorems = {d['name'] for d in raw['decls'] if d['kind'] == 'theorem'}
            for d in decls:
                if d not in local_theorems or insp['facts'].get(d, {}).get('kind') != 'theorem':
                    problems.append(f'{d}: each target must map to a theorem declared in this project')
            surface = trusted.summarize(raw, work)
            problems += trusted.problems(surface, stage)
        elif rc == 0 and decls and insp['rc'] == 0:
            problems.append('trusted surface could not be computed; this says nothing about the mathematics')
        if stage == 'final' and b['sorry_warnings']:
            problems.append(f'{b["sorry_warnings"]} declarations use sorry in the build')
        if self.sb.isolated and not problems:
            check_packages(Path(work))
        return {'stage': stage, 'passed': not problems, 'problems': problems, 'build_rc': rc, 'build': b,
                'build_log_tail': log[-3000:], 'decls': decls, 'facts': insp['facts'], 'inspect_rc': insp['rc'],
                'inspect_log_tail': insp['log_tail'] if insp['rc'] else '', 'suspect_lines': suspect,
                'mapping': mapping, 'tree': {f: sha256_file(os.path.join(work, f)) for f in formal_files(work)},
                'library': references.collect(insp.get('library'), work, surface),
                'texts': _texts(work), 'surface': surface, 'n': self.n,
                **blueprint.snapshot(work, decls), **fidelity.snapshot(work)}

    def signatures(self, live: str, file: str, decls: list, overlay: dict = None) -> dict:
        """Build one module (other files may be mid-edit) and read its declarations."""
        batch = self.signatures_many(live, {file: decls}, overlay)
        if not batch['ok']:
            return {**batch, 'facts': {}}
        return batch['per'][file]

    def build_tree(self, live: str, overlay: dict = None, *, roots=(), files_decls=None) -> dict:
        """Build the project with the overlay to catch conflicts in downstream modules."""
        work = self._copy(live, overlay)
        # Counterexamples and new helpers can be separate from the assignment's imports.
        # Inspect the entire integration candidate in one Lean environment.
        modules = ['Formal']
        if roots and files_decls:
            for file in formal_files(work):
                if file == 'Formal.lean':
                    continue
                if not contracts.MODULE_FILE.fullmatch(file):
                    error = f'Invalid Lean module path: {file!r}'
                    return {'ok': False, 'build': summarize_build('error: ' + error), 'log_tail': error}
                modules.append(module_of(file))
        rc, log = self.sb.run(work, ['lake', 'build', *modules] if len(modules) > 1 else ['lake', 'build'],
                              BUILD_TIMEOUT)
        result = {'ok': rc == 0, 'build': summarize_build(log), 'log_tail': log[-3000:]}
        if rc or not roots:
            return result
        names = sorted({d for ds in files_decls.values() for d in ds}) if files_decls else None
        insp = self._inspect(work, modules, list(roots), fact_decls=names)
        if insp['rc']:
            result['ok'] = False
            result['build']['first_errors'].append(insp['log_tail'])
            return result
        result['surface'] = trusted.summarize(insp['surface'], work)
        if not files_decls:
            return result

        result['per'] = self._per_file(files_decls, insp, result['build'])
        return result

    def signatures_many(self, live: str, files_decls: dict, overlay: dict = None) -> dict:
        """Check several modules in one build and inspection. The `per` field maps files to signature results."""
        work = self._copy(live, overlay)
        mods = [module_of(f) for f in files_decls]
        rc, log = self.sb.run(work,
                              ['lake', 'build', *mods], BUILD_TIMEOUT)
        b = summarize_build(log)
        if rc != 0:
            return {'ok': False, 'reason': 'lake build failed', 'build': b, 'log_tail': log[-3000:], 'per': {}}
        decls = sorted({d for ds in files_decls.values() for d in ds})
        insp = self._inspect(work, mods, decls)
        if insp['rc'] != 0:
            return {'ok': False, 'reason': 'inspection failed', 'build': b, 'log_tail': insp['log_tail'], 'per': {}}
        return {'ok': True, 'reason': '', 'build': b, 'per': self._per_file(files_decls, insp, b)}

    @staticmethod
    def _per_file(files_decls, insp, build):
        per = {}
        for f, ds in files_decls.items():
            m = module_of(f)
            own = None
            paths = []
            if insp.get('surface') is not None:
                local = [d for d in insp['surface']['decls'] if d['module'] == m]
                own = sorted({blueprint.user_name(d['name']) for d in local if d['sorry']})
                paths = [d['refuted_path'] for d in local if d.get('refuted_path')]
            facts = {}
            for name in ds:
                fact = insp['facts'].get(name, {})
                facts[name] = fact if fact.get('module') == m else {'name': name, 'missing': True}
            per[f] = {'ok': True, 'reason': '', 'build': build, 'facts': facts,
                      'log_tail': insp['log_tail'], 'own_sorry': own, 'refuted_paths': paths}
        return per


def _texts(work: str) -> dict:
    """Capture the exact Lean sources used for this check so later edits cannot change the audited copy."""
    out = {}
    for f in formal_files(work):
        try:
            with open(os.path.join(work, f), encoding='utf-8') as fh:
                out[f] = fh.read()
        except (OSError, UnicodeDecodeError):
            pass
    return out


def task_verdict(sig: dict, stub_facts: dict, decls: list, foreign_sorry_ok: bool = False) -> list:
    """Check the worker's declarations against the assigned statements.

    While workers prove modules in parallel, `foreign_sorry_ok` permits placeholders in imported modules.
    The final check rejects all remaining placeholders."""
    problems = ['Proof uses a refuted claim: ' + ' → '.join(path) for path in sig.get('refuted_paths', [])]
    if foreign_sorry_ok:
        own = sig.get('own_sorry')
        if own is None:
            problems.append('could not determine which declarations of this module use sorry')
        else:
            problems += [f'{d}: uses sorry in this module' for d in own]
    for d in decls:
        f = sig['facts'].get(d)
        if f is None or f.get('missing') or f.get('error'):
            problems.append(f'{d}: not found')
            continue
        axioms = set(f.get('axioms', []))
        if 'sorryAx' in axioms and not foreign_sorry_ok:
            problems.append(f'{d}: still depends on sorry')
        bad = axioms - STANDARD_AXIOMS - {'sorryAx'}
        if bad:
            problems.append(f'{d}: non-standard axioms {sorted(bad)}')
        stub = stub_facts.get(d)
        if stub and stub.get('type_hash') and f.get('type_hash') != stub['type_hash']:
            problems.append(f'{d}: statement changed from the dispatched stub')
    return problems


def facts_markdown(check: dict) -> str:
    """The Auditor's view of what actually elaborated. Never truncated."""
    out = ['# Lean elaboration', '',
           f'build exit code: {check["build_rc"]}; sorry warnings: {check["build"]["sorry_warnings"]}', '']
    for target, names in sorted(check.get('mapping', {}).items()):
        out += [f'## Target {target}', '']
        for n in names if isinstance(names, list) else []:
            f = check['facts'].get(n) or {}
            out += [f'### `{n}`', f'- kind: {f.get("kind")}; module: {f.get("module")}; line: {f.get("line")}',
                    f'- axioms: {f.get("axioms")}', '- actual type:', '```lean', str(f.get('type')), '```']
            if f.get('value_pp'):
                out += ['- definition body:', '```lean', str(f['value_pp']), '```']
            for v in fidelity.variable_inventory(f):
                out.append(f"- Variable {v['variable']} · {v['quantifier']} `{v['name']} : {v['type']}`"
                           f" · enclosing variables {v['scope']}")
            binders = f.get('binders') or []
            if binders:
                out += ['- binders:', '', '| # | name | visibility | Prop | used in proof | type |', '|---|---|---|---|---|---|']
                for i, b in enumerate(binders, 1):
                    used = 'n/a' if not b.get('is_prop') else ('yes' if b.get('effectively_used') else 'NO')
                    ty = str(b.get('type')).replace('|', '\\|').replace('\n', ' ')
                    out.append(f'| {i} | {b.get("name")} | {b.get("visibility")} | {b.get("is_prop")} | {used} | `{ty}` |')
                out.append('')
    if check.get('suspect_lines'):
        out += ['## Lines needing attention', ''] + [f'- `{x}`' for x in check['suspect_lines']]
    return '\n'.join(out) + '\n'
