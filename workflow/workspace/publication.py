"""Export a verified Git revision as a standalone Lean project."""
from __future__ import annotations

import os
from pathlib import Path
import re
import tempfile

from . import history, snapshot
from ..common import WORKFLOW_DETAILS, atomic_json, atomic_write, read_json, sha256_file
from ..lean.libraries import PINNED
from ..review import report


def valid_name(name):
    return bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name)) and name.lower() != 'cache'


def _stage(root, result, dest, *, blueprint, evidence, fmt, template):
    files = snapshot.verified_files(root, result)
    reviews = snapshot.approvals(root, result)
    if 'Formal.lean' not in files:
        raise ValueError('Missing Formal.lean in the verified project.')
    record_path = report.saved_record(root / 'report', result)
    record = report.verified_record(record_path, result, reviews)
    atomic_write(dest / f'REPORT.{fmt}', report.render(record, fmt, template).encode())
    atomic_write(dest / 'lean/.gitignore', history.IGNORE)
    folder = dest / 'evidence'
    if evidence:
        snapshot.stage(root / 'input', folder / 'Task')
    for rel, data in files.items():
        if rel in PINNED or rel.endswith('.lean'):
            atomic_write(dest / 'lean' / rel, data)
        elif rel.startswith('blueprint/'):
            if blueprint or evidence:
                atomic_write(dest / rel, data)
        elif evidence:
            atomic_write(folder / rel, data)
    if evidence:
        for name in result['approvals']:
            rel = f'audits/{name}.json'
            atomic_write(folder / rel, (root / rel).read_bytes())
        if snapshot.source_hash(folder / 'Task') != result['source_hash']:
            raise ValueError('Source changed during export.')
        atomic_write(folder / report.RECORD.name, record_path.read_bytes())
        snapshot.verify_reviews(folder, result['approvals'])
        if sha256_file(folder / report.RECORD.name) != result[WORKFLOW_DETAILS]['report_hash']:
            raise ValueError('Report changed during export.')
        keys = ('episode', 'terminal', 'checkpoint', 'source_hash', 'project_hash', 'libraries', 'approvals')
        details = ('frozen_fingerprint', 'approved_audit', 'report_hash')
        summary = {k: result[k] for k in keys}
        summary[WORKFLOW_DETAILS] = {k: result[WORKFLOW_DETAILS][k] for k in details}
        summary['reader'] = {'format': fmt, 'name': 'REPORT', 'sha256': sha256_file(dest / f'REPORT.{fmt}')}
        atomic_json(folder / 'verification.json', summary)


def _matches(directory, expected, *, allow_build=False):
    """Refuse to replace even an untracked directory or a symbolic link."""
    if not expected or directory.is_symlink() or not directory.is_dir():
        return False
    dirs = {str(parent) for rel in expected for parent in Path(rel).parents}
    pending = [directory]
    found = set()
    while pending:
        for path in pending.pop().iterdir():
            rel = str(path.relative_to(directory))
            if path.is_symlink():
                return False
            if allow_build and rel == 'lean/.lake' and path.is_dir():
                continue
            if rel in dirs and path.is_dir():
                pending.append(path)
            elif rel in expected and path.is_file() and sha256_file(path) == expected[rel]:
                found.add(rel)
            else:
                return False
    return found == expected.keys()


def export(root, output, *, blueprint=False, evidence=False, fmt='html', template=None):
    root = Path(root).resolve()
    output = Path(output).resolve()
    dest = output / root.name
    if not valid_name(root.name) or dest == root or root in dest.parents or dest in root.parents:
        raise ValueError('Choose a named run and an output directory outside the run.')
    result = read_json(root / 'result.json', unique=True)
    if result['terminal'] != 'delivered' or not report.is_verified(result):
        raise ValueError(f'{root.name} has no current verified delivery.')
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.export-', dir=output) as tmp:
        staged = Path(tmp, 'project')
        _stage(root, result, staged, blueprint=blueprint, evidence=evidence, fmt=fmt, template=template)
        manifest = snapshot.manifest(staged, project=True)
        receipt = root / 'exports.json'
        previous = read_json(receipt, unique=True) if receipt.exists() else {}
        key = str(dest)
        if os.path.lexists(dest):
            if _matches(dest, manifest, allow_build=True):
                return dest
            if not _matches(dest, previous.get(key)):
                raise ValueError(f'{dest} contains local changes or other files. Use --output DIR to export elsewhere.')
            backup = dest.rename(Path(tmp, 'previous'))
            try:
                staged.rename(dest)
            except OSError:
                backup.rename(dest)
                raise
        else:
            staged.rename(dest)
        previous[key] = manifest
        atomic_json(receipt, previous)
    return dest


def verify(cfg, folder, result):
    """Check an exported project and its optional evidence without editing the export."""
    from ..review.acceptance import accept_episode
    evidence = folder / 'evidence'
    reviews = snapshot.approvals(evidence, result)
    report.verified_record(report.saved_record(evidence, result), result, reviews)
    fmt = result['reader']['format']
    name = result['reader'].get('name', 'TRUSTED')
    if (fmt not in report.FORMATS or name not in ('REPORT', 'TRUSTED')
            or sha256_file(folder / f'{name}.{fmt}') != result['reader']['sha256']):
        raise ValueError('The exported reader changed.')
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp, 'project')
        for src, dest in [(folder / 'lean', project), (folder / 'blueprint', project / 'blueprint'),
                          (evidence / 'Task', project / 'Task')]:
            for rel in snapshot.manifest(src, project=True):
                atomic_write(dest / rel, (src / rel).read_bytes())
        notes = evidence / 'DEVIATIONS.md'
        if notes.is_file():
            atomic_write(project / notes.name, notes.read_bytes())
        if snapshot.project_hash(project) != result['project_hash']:
            raise ValueError('The exported project or evidence changed.')
        return accept_episode(cfg, tmp, project / 'Task', result=result, project_dir=str(project),
                              reviews=reviews)['summary']
