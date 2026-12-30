"""Prepare task sources and capture the files used for review and delivery."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from . import history
from .. import AGENT
from ..common import CLI_EXCLUDES, WORKFLOW_DETAILS, atomic_json, atomic_write, read_json, sha256_file
from ..coordination import contracts
from ..lean.libraries import PINNED
from ..review import fidelity


def digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def manifest(root, *, project=False):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f'Missing or linked snapshot: {root}')
    files = {}
    for directory, dirs, names in os.walk(root):
        if Path(directory) == root:
            dirs[:] = [d for d in dirs if d not in ('.git', '.lake', '.wf', '.wf-out')]
        for name in dirs + names:
            path = Path(directory, name)
            if path.is_symlink():
                raise ValueError(f'Expected a regular snapshot file: {path}')
        for name in names:
            path = Path(directory, name)
            rel = path.relative_to(root).as_posix()
            if not project and rel == 'mapping.json':
                continue
            if not path.is_file():
                raise ValueError(f'Expected a regular snapshot file: {path}')
            files[rel] = sha256_file(path)
    return files


def source_hash(task):
    return digest(manifest(task))


def project_hash(root):
    return digest(manifest(root, project=True))


def working_files(root):
    """Collect the project files that can be checked and committed by verify."""
    stable = Path(root, 'stable')
    files = {}
    for rel in manifest(stable, project=True):
        if rel not in PINNED and not history.source_path(rel):
            raise ValueError(f'Unexpected file in stable/: {rel}. Move it outside the project before verifying.')
        files[rel] = (stable / rel).read_bytes()
    return files


def full_hash(task, files):
    """Identity of the project as reconstructed from its source and Git checkpoint."""
    hashes = {'Task/' + rel: value for rel, value in manifest(task).items()}
    hashes['.gitignore'] = history.digest(history.IGNORE)
    hashes.update({rel: history.digest(data) for rel, data in files.items()})
    return digest(hashes)


def reconstruct(task, files, dest):
    dest = Path(dest)
    stage(task, dest / 'Task')
    atomic_write(dest / '.gitignore', history.IGNORE)
    for rel, data in files.items():
        atomic_write(dest / rel, data)


def rsync(src: str, dst: str, *excludes) -> None:
    os.makedirs(dst, exist_ok=True)
    cmd = ['rsync', '-rltp', '--delete', *CLI_EXCLUDES, *(f'--exclude={e}' for e in excludes),
           src.rstrip('/') + '/', dst + '/']
    subprocess.run(cmd, check=True)


def _tex(path, book):
    """Expand literal project-local includes and preserve each original file."""
    folder = path.parent
    include = re.compile(r'\\(?:input|include)\s*\{([^{}]+)\}')
    files = {}
    def load(file, stack):
        if not file.is_relative_to(folder) or not file.is_file():
            raise ValueError(f'Missing or external TeX include: {file}. Supply a complete project or PDF.')
        if file in stack:
            raise ValueError(f'Cyclic TeX input: {file}')
        if file in files:
            return files[file]
        text = file.read_text(encoding='utf-8')
        dest = book / 'tex' / file.relative_to(folder)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, dest)
        def expand(m):
            name = m[1].strip()
            if not name.endswith('.tex'):
                name += '.tex'
            return load((folder / name).resolve(), stack + [file])
        text = re.sub(r'(?<!\\)%[^\n]*', '', text) if include.search(text) else text
        files[file] = include.sub(expand, text)
        return files[file]
    return load(path, [])


def preview(task):
    """Warn when a task has no source text or no source files."""
    source = Path(task, 'source')
    text = source / 'book.txt'
    pdf = source / 'book.pdf'
    if pdf.is_file() and (not text.is_file() or not text.read_text(encoding='utf-8').strip()):
        print('Warning: PDF has no extracted text. Check the pages or supply OCR text before proof work.',
              file=sys.stderr)
    if not source.is_dir() or not any(source.iterdir()):
        print('Check that the prepared task includes the original statements and definitions.', file=sys.stderr)


def prepare_task(directory, source, targets, *, pdf=None):
    """Build a self-contained source snapshot shared by every role and the final report."""
    path = Path(source).expanduser().resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in ('.pdf', '.txt', '.tex', '.md'):
        raise ValueError('--source must be a PDF, TXT, TeX or Markdown file')
    if not targets or not all(t.strip() for t in targets):
        raise ValueError('Provide --target for each result to formalize')
    if pdf is not None:
        pdf = Path(pdf).expanduser().resolve(strict=True)
        if path.suffix.lower() != '.tex' or not pdf.is_file() or pdf.suffix.lower() != '.pdf':
            raise ValueError('Use --pdf FILE.pdf with --source FILE.tex')
    task = Path(directory)
    book = task / 'source'
    book.mkdir(parents=True, exist_ok=False)
    guidance = 'Check formulas against the PDF when available.'
    if path.suffix.lower() == '.pdf':
        shutil.copyfile(path, book / 'book.pdf')
        if shutil.which('pdftotext'):
            subprocess.run(['pdftotext', '-layout', str(book / 'book.pdf'), str(book / 'book.txt')], check=True)
    else:
        text = _tex(path, book) if path.suffix.lower() == '.tex' else path.read_text(encoding='utf-8')
        if not text.strip():
            raise ValueError('The source contains no readable text.')
        (book / 'book.txt').write_text(text, encoding='utf-8')
        if path.suffix.lower() == '.tex':
            guidance = (f'Use Task/source/tex/{path.name} and its included files for formulas, notation and labels. '
                        'Task/source/book.txt expands literal includes and preserves macros.')
            if pdf is not None:
                shutil.copyfile(pdf, book / 'book.pdf')
                guidance += (' Check the rendered formulas, numbering and pages against the PDF. '
                             'If the versions differ, follow the TeX and record discrepancies in DEVIATIONS.md. '
                             'Flag any unresolved interpretation in the audit.')
    ids = [f'T{i+1}' for i in range(len(targets))]
    atomic_json(task / 'targets.json', {'id': path.stem, 'targets': [{'id': t} for t in ids]})
    common = Path(AGENT, 'prompts/problem_common.md').read_text(encoding='utf-8')
    files = ', '.join('Task/source/' + item.name for item in sorted(book.iterdir()))
    lines = [f'# {path.name}', '', *(f'- {t} — {label}' for t, label in zip(ids, targets)), '',
             f'Source: {files}. {guidance}', common]
    (task / 'PROBLEM.md').write_text('\n'.join(lines), encoding='utf-8')
    return str(task)


def stage(task, dest):
    """Snapshot prepared tasks once, even if the author keeps editing the paper."""
    task, dest = Path(task).resolve(), Path(dest).resolve()
    if task == dest:
        return
    if task in dest.parents:
        raise ValueError('Use a dedicated task directory outside the run directory.')
    files = manifest(task)
    dest.mkdir(parents=True)
    for rel in files:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(task / rel, dest / rel)
    if files != manifest(dest):
        raise ValueError('Task changed during capture. Retry with a stable copy.')


def targets(task):
    data = read_json(Path(task, 'targets.json'), unique=True)
    rows = data.get('targets') if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows or not all(isinstance(t, dict) and
            isinstance(t.get('id'), str) and t['id'].strip() for t in rows):
        raise ValueError('targets.json must list at least one target with a nonempty ID.')
    if len({t['id'] for t in rows}) != len(rows):
        raise ValueError('Duplicate target IDs in targets.json.')
    return data


def check_source(check, task, expected):
    check['source_hash'] = expected
    if source_hash(task) != expected:
        check['passed'] = False
        check['problems'].append('The source or task instructions changed. Restore the original input.')


def release_source(run, work, expected):
    """Remove a private source copy only while the same input is still archived."""
    run = Path(run)
    task = Path(work, 'Task')
    source = task / 'source'
    if not source.is_dir():
        return
    relative = source.relative_to(run)
    if '..' in relative.parts or source.resolve() != run.resolve() / relative:
        return
    if source_hash(task) == expected and source_hash(run / 'input') == expected:
        shutil.rmtree(source)


def verified_files(root, result):
    """Read the delivered commit even when stable/ contains later edits."""
    files = history.revision_files(root, result['checkpoint'])
    task = root / 'input'
    if source_hash(task) != result['source_hash'] or full_hash(task, files) != result['project_hash']:
        raise ValueError('Project or input changed. Run verify to check this revision.')
    return files


def verify_reviews(root, hashes):
    for name, expected in hashes.items():
        path = Path(root, 'audits', name + '.json')
        if Path(name).name != name or path.parent.is_symlink() or path.is_symlink() or sha256_file(path) != expected:
            raise ValueError(f'Approval record changed: {name}')


def check_revision(review, revision):
    """Keep the private request bound to the review without publishing its text."""
    expected = digest(revision) if revision else None
    if review.get('revision_hash') != expected:
        raise ValueError('The approval covers a different revision request.')


def approvals(root, result, *, allow_partial=False):
    """Only the reader can use statement approval from a partial run."""
    details = result[WORKFLOW_DETAILS]
    fingerprint = details.get('frozen_fingerprint')
    fidelity.require_current(fingerprint)
    main = details.get('approved_audit')
    index = result.get('approvals')
    states = ('delivered', 'partial') if allow_partial else ('delivered',)
    if (result.get('terminal') not in states or not isinstance(index, dict) or len(index) not in (1, 2)
            or not isinstance(main, str) or not main or main not in index):
        raise ValueError('A delivered project requires the primary approval in its audit index.')
    verify_reviews(root, index)
    records = {}
    for name in index:
        review = contracts.validate_audit_report(read_json(Path(root, 'audits', name + '.json'), unique=True))
        stages = ('statements', 'change', 'final') if name == main else ('alarm',)
        if (review.get('auditor') != name or review.get('stage') not in stages
                or review.get('verdict') != 'PASS' or review.get('valid') is not True or review['findings']
                or review.get('fingerprint') != fingerprint):
            raise ValueError(f'Approval {name} does not cover the delivered statements.')
        records[name] = review
    primary = records.pop(main)
    if result.get('revision'):
        check_revision(primary, result['revision'])
    return primary, next(iter(records.values()), None)


def declaration_status(fact, terminal):
    from ..lean.verify import STANDARD_AXIOMS
    if fact.get('kind') == 'theorem' and 'axioms' in fact:
        if set(fact['axioms']) <= STANDARD_AXIOMS:
            return 'verified' if terminal == 'delivered' else 'proved'
        neg = fact.get('counterexample')
        if (terminal == 'partial' and 'sorryAx' in fact['axioms'] and neg
                and 'axioms' in neg and set(neg['axioms']) <= STANDARD_AXIOMS):
            return 'counterexample_verified'
    return 'incomplete'


def outcomes(task, terminal, check):
    """Only an audited, checked project can establish a target or its negation."""
    checked = terminal in ('delivered', 'partial')
    rows = []
    for target in task['targets']:
        tid = target['id']
        names = (check or {}).get('mapping', {}).get(tid, [])
        row = {'id': tid, 'status': 'incomplete', 'declarations': names}
        if checked and names:
            facts = [check['facts'][name] for name in names]
            states = [declaration_status(f, terminal) for f in facts]
            counters = [f['counterexample']['name'] for f, state in zip(facts, states)
                        if state == 'counterexample_verified']
            if counters:
                row.update(status='counterexample_verified', counterexamples=counters)
            elif 'incomplete' not in states:
                row['status'] = states[0]
        rows.append(row)
    return rows
