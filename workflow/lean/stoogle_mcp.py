"""A run's single, lazy Stoogle MCP connection. The search thread serializes calls."""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import threading
import time

from .. import __version__

PROTOCOL = '2025-06-18'
MAX_REPLY = 2 * 1024 * 1024


class StoogleServer:
    def __init__(self, tool):
        self.tool = tool
        self.stop = threading.Event()
        self.process = None
        self.request_id = 0
        self.disabled = False

    def close(self):
        proc, self.process = self.process, None
        if proc is None:
            return
        # EOF lets Stoogle release its models. Bound shutdown even during inference.
        proc.stdin.close()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            proc.stdout.close()

    def _wait(self, stream, event, deadline):
        with selectors.DefaultSelector() as selector:
            selector.register(stream, event)
            while not self.stop.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if selector.select(min(0.2, left)):
                    return
        raise TimeoutError('Stoogle MCP stopped or timed out')

    def _send(self, message, deadline):
        data = memoryview((json.dumps(message, ensure_ascii=False) + '\n').encode())
        stream = self.process.stdin
        while data:
            self._wait(stream, selectors.EVENT_WRITE, deadline)
            data = data[os.write(stream.fileno(), data):]

    def _request(self, method, params, deadline):
        self.request_id += 1
        self._send(dict(jsonrpc='2.0', id=self.request_id, method=method, params=params), deadline)
        while True:
            while b'\n' not in self.buffer:
                stream = self.process.stdout
                self._wait(stream, selectors.EVENT_READ, deadline)
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    raise BrokenPipeError('Stoogle MCP exited')
                self.buffer.extend(chunk)
                if len(self.buffer) > MAX_REPLY:
                    raise ValueError('Oversized Stoogle MCP reply')
            line, _, self.buffer = self.buffer.partition(b'\n')
            msg = json.loads(line)
            if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0':
                raise ValueError('Invalid Stoogle MCP message')
            if 'id' not in msg and 'method' in msg:
                continue  # Server notification.
            if msg.get('id') != self.request_id or not isinstance(msg.get('result'), dict):
                raise ValueError('Unexpected Stoogle MCP response')
            return msg['result']

    def _call(self, name, args, deadline):
        result = self._request('tools/call', dict(name=name, arguments=args), deadline)
        if result.get('isError'):
            raise ValueError('Stoogle MCP tool failed')
        data = result.get('structuredContent')
        if data is None:
            # Older Stoogle releases return the object as one text block.
            content = result.get('content')
            if isinstance(content, list) and content and isinstance(content[0], dict):
                text = content[0].get('text')
                if isinstance(text, str):
                    data = json.loads(text)
        return self.tool.validate_index(data)

    def _start(self, deadline):
        self.buffer = bytearray()
        self.process = subprocess.Popen(self.tool.command('mcp'), env=self.tool.environment(),
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True)
        os.set_blocking(self.process.stdin.fileno(), False)
        params = dict(protocolVersion=PROTOCOL, capabilities={},
                      clientInfo=dict(name='StatFormalizer', version=__version__))
        hello = self._request('initialize', params, deadline)
        if hello.get('protocolVersion') != PROTOCOL:
            raise ValueError('Unsupported Stoogle MCP protocol')
        self._send(dict(jsonrpc='2.0', method='notifications/initialized'), deadline)
        info = self._call('corpus_info', {}, deadline)
        if info.get('corpus_sha256') != self.tool.checksum:
            raise ValueError('Stoogle corpus changed')

    def search(self, text, deadline):
        """Retry a broken established connection once. Use the CLI if startup fails."""
        for attempt in range(2):
            if self.disabled or self.stop.is_set() or time.monotonic() >= deadline:
                break
            connected = self.process is not None
            try:
                if not connected:
                    # Reserve half the remaining time for the CLI if initialization stalls.
                    self._start((time.monotonic() + deadline) / 2)
                data = self._call('search_theorems', dict(query=text, limit=8), deadline)
                if not isinstance(data.get('results'), list):
                    raise ValueError('Invalid Stoogle results')
                return data
            except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
                self.close()
                if self.stop.is_set():
                    break
                if not connected or attempt or time.monotonic() >= deadline:
                    self.disabled = True
                    print('Stoogle MCP unavailable. Using the local CLI for this run.', file=sys.stderr)
                    break
        return None
