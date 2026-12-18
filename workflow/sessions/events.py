"""Append and sync each episode event on the host thread before applying its effects."""
from __future__ import annotations

import json
import os
import threading
import time

from ..common import utcnow


class EventLog:
    def __init__(self, path: str):
        self.path = path
        self.seq = 0
        self._writer = None
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            with open(path, encoding='utf-8') as f:
                self.seq = sum(1 for _ in f)
        self._f = open(path, 'a', encoding='utf-8')

    def emit(self, event: str, **fields) -> dict:
        me = threading.get_ident()
        with self._lock:
            if self._writer is None:
                self._writer = me
            elif self._writer != me:
                raise RuntimeError('EventLog has a single writer; use the main loop')
            self.seq += 1
            rec = {'seq': self.seq, 't': utcnow(), 'mono': round(time.monotonic(), 3), 'event': event, **fields}
            self._f.write(json.dumps(rec, ensure_ascii=False, default=str) + '\n')
            self._f.flush()
            os.fsync(self._f.fileno())
            return rec

    def close(self) -> None:
        self._f.close()
