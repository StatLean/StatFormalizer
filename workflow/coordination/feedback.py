"""Read-only progress and inbox summaries for proof sessions."""
from __future__ import annotations

import hashlib
import json

from .blueprint import user_name
from ..workspace.snapshot import declaration_status


def preview(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[:limit].rstrip() + '…'


def inspection(task, check, checkpoint):
    """Keep target evidence tied to the inspected files, even across later Worker merges."""
    rows = []
    facts = check.get('facts', {})
    for target in task['targets']:
        names = check.get('mapping', {}).get(target['id'], [])
        clean = bool(names) and all(declaration_status(facts.get(name, {}), 'partial') == 'proved' for name in names)
        rows.append(dict(id=target['id'], declarations=names, axioms_ok=clean))
    decls = (check.get('surface') or {}).get('decls', [])
    open_names = sorted({user_name(d['name']) for d in decls if d.get('sorry')})
    files = {}
    for path, data in checkpoint.files.items():
        if path.endswith('.json'):
            data = json.dumps(json.loads(data), sort_keys=True).encode()
        files[path] = hashlib.sha256(data).hexdigest()
    return dict(checkpoint=checkpoint.head[:12], targets=rows, open_declarations=open_names, files=files)


def audit_lines(report, missing):
    """Keep the verdict and next steps outside the summary. The full report is attached."""
    findings = report['findings']
    lines = [str(report['summary'])] if report.get('summary') else []
    for row in report.get('revision_responses', []):
        lines.append(f"{row['id']} ({row['decision']}) · {row['reason']}")
    for f in findings:
        lines.append(f'[ADDRESS] {f.get("id", "")} ({f["class"]}) {f["claim"]}')
        for k in ('book_ref', 'lean_ref', 'witness', 'required_change'):
            if f.get(k):
                lines.append(f'    {k}: {f[k]}')
    coverage = [f'{label}: {", ".join(entries)}' for label, entries in
                [('Missing coverage', missing), ('Drift', report.get('drift')), ('Open', report.get('open_items'))]
                if entries]
    if len('\n'.join(lines + coverage)) <= 2000:
        return lines + coverage

    lines = [preview(report['summary'], 220)] if report.get('summary') else []
    for f in findings[:5]:
        lines.append(f'[ADDRESS] {preview(f.get("id", ""), 40)} ({f["class"]}) {preview(f["claim"], 140)}')
        if f.get('required_change'):
            lines.append('    required_change: ' + preview(f['required_change'], 140))
    if len(findings) > 5:
        lines.append(f'{len(findings) - 5} more findings in the report.')
    lines.extend(preview(line, 160) for line in coverage)
    return lines + ['Read the attached report for all findings, references and evidence.']


def worker_message(entry, headline, *, problems=(), action=''):
    """Separate host findings and actions from a Worker's own account."""
    notes = entry['notes']
    body = '\n'.join([headline, *(f'- {p}' for p in problems)])
    if notes:
        body += '\nWorker notes:\n' + notes
    if len(body) > 1600:
        body = preview(body, 1200) + f'\nFull attempt: {entry["saved"]}/report.json'
    return body + ('\n' + action if action else '')
