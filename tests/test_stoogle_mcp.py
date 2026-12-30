"""Exercise the shared Stoogle stdio connection with an offline test executable."""
import concurrent.futures
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow.lean import search  # noqa: E402


STOOGLE = r'''
import json, os, sys, time
from pathlib import Path

op, _, index = sys.argv[1:4]
root = Path(index)
with (root / 'calls').open('a') as log:
    print(json.dumps([os.getpid(), sys.argv[1:]]), file=log)
assert os.environ['HF_HUB_OFFLINE'] == os.environ['TRANSFORMERS_OFFLINE'] == '1'
info = dict(commit='a' * 40, mode='hybrid', corpus_sha256='c' * 64)
if op == 'search':
    assert sys.argv[-2] == '--'
    if sys.argv[-1] == 'hang-cli':
        (root / 'waiting').touch()
        time.sleep(30)
    print(json.dumps(dict(info, results=[dict(name='cli', module='Stats')])))
    sys.exit()

assert op == 'mcp'
ready = False
for line in sys.stdin:
    msg = json.loads(line)
    if msg['method'] == 'initialize':
        if (root / 'stall').exists():
            time.sleep(30)
        result = dict(protocolVersion=msg['params']['protocolVersion'], capabilities=dict(tools={}))
    elif msg['method'] == 'notifications/initialized':
        ready = True
        continue
    else:
        assert ready and msg['method'] == 'tools/call'
        params = msg['params']
        if params['name'] == 'corpus_info':
            result = dict(structuredContent=info)
        else:
            assert params['name'] == 'search_theorems' and params['arguments']['limit'] == 8
            q = params['arguments']['query']
            if q == 'hang':
                print('{', end='', flush=True)
                (root / 'waiting').touch()
                time.sleep(30)
            data = dict(info, results=[dict(name=q, module='Stats')])
            if q in ('wrong', 'hang-cli'):
                data['commit'] = 'b' * 40
            print(json.dumps(dict(jsonrpc='2.0', method='notifications/message')))
            result = dict(content=[dict(type='text', text=json.dumps(data))])
    print(json.dumps(dict(jsonrpc='2.0', id=msg['id'], result=result)), flush=True)
'''


class SharedStoogle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        executable = self.root / 'stoogle'
        executable.write_text('#!' + sys.executable + '\n' + STOOGLE)
        executable.chmod(0o700)
        self.tool = search.Stoogle(str(executable), self.root, 'a' * 40, 'c' * 64, 'hybrid', cpu_only=True)

    def calls(self):
        return [json.loads(line) for line in (self.root / 'calls').read_text().splitlines()]

    def client(self, directory, name):
        folder = self.root / name
        client = folder / 'bin/wf'
        client.parent.mkdir(parents=True)
        client.write_bytes((Path(__file__).resolve().parents[1] / 'wf/wf').read_bytes())
        (folder / 'session.json').write_text(json.dumps(
            dict(commands=['search'], search=['stoogle'], stoogle_dir=directory)))
        return [sys.executable, str(client), 'search', 'stoogle']

    def test_workers_share_one_lazy_server_and_recover_from_exit(self):
        with search.serve_stoogle(self.tool) as directory:
            first = self.client(directory, 'formalizer')
            second = self.client(directory, 'worker')
            self.assertFalse((self.root / 'calls').exists())
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                jobs = [pool.submit(subprocess.check_output, cmd + [q], text=True, timeout=10)
                        for cmd, q in [(first, 'variance σ²'), (second, 'mean')]]
                self.assertIn('variance σ² — Stats', jobs[0].result())
                self.assertIn('mean — Stats', jobs[1].result())
            [(pid, args)] = self.calls()
            self.assertEqual(args, ['mcp', '--index', str(self.root), '--device', 'cpu', '--rerank', 'off'])
            os.kill(pid, signal.SIGKILL)
            self.assertIn('retry — Stats', subprocess.check_output(first + ['retry'], text=True, timeout=10))
            self.assertEqual([args[0] for _, args in self.calls()], ['mcp', 'mcp'])
        for pid, _ in self.calls():
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_wrong_snapshot_falls_back_to_pinned_cli_for_the_run(self):
        with search.serve_stoogle(self.tool) as directory:
            cmd = self.client(directory, 'worker')
            for text in ('wrong', 'next'):
                self.assertIn('cli — Stats', subprocess.check_output(cmd + [text], text=True, timeout=10))
        calls = self.calls()
        self.assertEqual([args[0] for _, args in calls], ['mcp', 'search', 'search'])
        for _, args in calls:
            self.assertEqual(args[1:7], ['--index', str(self.root), '--device', 'cpu', '--rerank', 'off'])

    def test_cli_fallback_rejects_a_mismatched_index(self):
        server = search.StoogleServer(self.tool)
        server.disabled = True
        response = dict(commit=self.tool.commit, mode=self.tool.mode, results=[])
        for field, value in [('mode', 'lexical'), ('commit', 'b' * 40), ('corpus_sha256', 'd' * 64)]:
            data = json.dumps({**response, field: value})
            with self.subTest(field=field), patch.object(search, '_fallback_output', return_value=data):
                with self.assertRaises(ValueError):
                    self.tool.query('variance', server=server)

    def test_stalled_startup_leaves_time_for_cli(self):
        (self.root / 'stall').touch()
        with patch.object(search, 'QUERY_TIMEOUT', 5), search.serve_stoogle(self.tool) as directory:
            cmd = self.client(directory, 'worker')
            self.assertIn('cli — Stats', subprocess.check_output(cmd + ['test'], text=True, timeout=9))
        self.assertEqual([args[0] for _, args in self.calls()], ['mcp', 'search'])

    def test_stop_interrupts_a_partial_reply(self):
        self.check_stop('hang', ['mcp'])

    def test_stop_interrupts_cli_fallback(self):
        self.check_stop('hang-cli', ['mcp', 'search'])

    def check_stop(self, query, expected):
        with search.serve_stoogle(self.tool) as directory:
            Path(directory, 'request.query').write_text(json.dumps(query))
            end = time.monotonic() + 5
            while not (self.root / 'waiting').exists() and time.monotonic() < end:
                time.sleep(0.02)
            self.assertTrue((self.root / 'waiting').exists())
            start = time.monotonic()
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual([args[0] for _, args in self.calls()], expected)
        for pid, _ in self.calls():
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
