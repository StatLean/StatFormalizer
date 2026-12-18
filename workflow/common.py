"""Shared host utilities for JSON records, hashes and timestamps."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import uuid

WORKFLOW_DETAILS = 'workflow'  # Key for the review and scheduling section of result.json.
# Codex creates and removes these workspace directories while commands run.
CLI_EXCLUDES = ('--exclude=/.codex', '--exclude=/.agents')


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'duplicate JSON field {key!r}')
        obj[key] = value
    return obj


def read_json(path: str, *, unique=False):
    with open(path, encoding='utf-8') as f:
        return json.load(f, object_pairs_hook=_unique_keys if unique else None)


def atomic_write(path: str, data: bytes) -> None:
    """Write through a sibling temp file and rename, so a reader never sees a partial file."""
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp = f'{path}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}'
    with open(tmp, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_json(path: str, value) -> None:
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))


def tree_manifest(root: str, exclude_top=('.lake', '.git', '.wf')) -> dict:
    """relative path -> sha256 for every regular file under root; never follows symlinks."""
    out = {}
    for d, dirs, files in os.walk(root, followlinks=False):
        rel = os.path.relpath(d, root)
        if rel == '.':
            dirs[:] = [x for x in dirs if x not in exclude_top]
        for name in files:
            p = os.path.join(d, name)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            out[os.path.normpath(os.path.join(rel, name))] = sha256_file(p)
    return out
