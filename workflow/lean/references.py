"""Read the declarations identified by Lean from the packages used for this build."""
from __future__ import annotations

import re
from pathlib import Path

PACKAGES = {'Mathlib': 'mathlib', 'StatLean': 'StatLean'}


def _excerpt(lines, entry):
    start, end = entry['line'], entry['end_line']
    if not start or not end or not 1 <= start <= end <= len(lines):
        return ''
    block = lines[start - 1:end]
    block[-1] = block[-1][:entry.get('end_column')]
    block[0] = block[0][entry.get('column', 0):]
    # The documentation is already present in the record from findDocString?.
    return re.sub(r'^\s*/--(?:(?!/-|-/).)*-/\s*', '', '\n'.join(block), flags=re.S).strip()


def collect(raw: dict | None, work: str, surface: dict | None) -> list:
    """Keep one copy per library name, with the project declarations that depend on it."""
    if not raw or not surface:
        return []
    owners = {item['name'] for item in surface['items']}
    uses = {}
    for owner, names in raw['links'].items():
        if owner in owners:
            for name in names:
                uses.setdefault(name, []).append(owner)
    files = {}
    result = []
    for entry in sorted(raw['entries'], key=lambda e: e['name']):
        module, name = entry['module'], entry['name']
        package = PACKAGES.get(module.split('.')[0])
        if name not in uses or not package or not re.fullmatch(r"[\w'!?]+(?:\.[\w'!?]+)*", module):
            continue
        item = {key: entry[key] for key in ('name', 'module', 'kind', 'type', 'line', 'end_line', 'doc')}
        item['owners'] = sorted(uses[name])
        if entry.get('signature'):
            item['signature'] = entry['signature']
        if item['kind'] != 'theorem' and item['line']:
            path = Path(work, '.lake/packages', package, module.replace('.', '/') + '.lean')
            if path not in files:
                try:
                    files[path] = path.read_text(encoding='utf-8').split('\n')
                except OSError:
                    files[path] = []
            item['source'] = _excerpt(files[path], entry)
        result.append(item)
    return result
