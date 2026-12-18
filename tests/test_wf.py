"""Check mailbox commands, search requests and Lean error summaries in the session client."""
import io
import importlib.machinery
import importlib.util
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import mock_open, patch
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))

_loader = importlib.machinery.SourceFileLoader('wf_tool', os.path.join(HERE, '..', 'wf', 'wf'))
_spec = importlib.util.spec_from_loader('wf_tool', _loader)
wf = importlib.util.module_from_spec(_spec)
_loader.exec_module(wf)


class Mailbox(unittest.TestCase):
    def invoke(self, *args):
        with patch.object(wf, 'load', return_value={'commands': ['audit', 'check']}), \
                patch.object(wf.sys, 'argv', ['wf', *args]), patch.object(wf, 'post') as post, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(wf.main(), 0)
            post.assert_called_once()
            return post.call_args.args[0]

    def test_audit_sends_only_the_note(self):
        self.assertEqual(self.invoke('audit'), {'kind': 'audit', 'note': ''})
        self.assertEqual(self.invoke('audit', '--note', 'changed'), {'kind': 'audit', 'note': 'changed'})
        with patch('builtins.open', mock_open(read_data='details')):
            self.assertEqual(self.invoke('audit', '--note-file', 'note.txt'), {'kind': 'audit', 'note': 'details'})

    def test_only_check_accepts_stage(self):
        for stage in ('statements', 'final'):
            with patch('sys.stderr', new_callable=io.StringIO) as err, self.assertRaises(SystemExit) as exit_:
                self.invoke('audit', '--stage', stage)
            self.assertEqual(exit_.exception.code, 2)
            self.assertIn('--stage', err.getvalue())
            self.assertEqual(self.invoke('check', '--stage', stage), {'kind': 'check', 'stage': stage})


class Search(unittest.TestCase):
    def test_only_enabled_search_commands_are_exposed(self):
        session = {'commands': ['search'], 'search': ['stoogle']}
        with patch.object(wf, 'load', return_value=session), \
                patch.object(wf.sys, 'argv', ['wf', 'search', 'loogle', 'query']), \
                patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
            wf.main()

    def test_online_query_is_encoded_and_key_free(self):
        for tool, host, key in [('loogle', 'loogle.lean-lang.org', 'hits'),
                                ('leanexplore', 'www.leanexplore.com', 'results')]:
            a = SimpleNamespace(tool=tool, query='∫ x &limit=1')
            response = {key: [{'name': 'sample', 'module': 'Mathlib', 'type': 'True'}]}
            with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(response).encode())) as fetch, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertIsNone(wf.cmd_search(a))
            request = fetch.call_args.args[0]
            url = urlparse(request.full_url)
            self.assertEqual((url.scheme, url.hostname), ('https', host))
            self.assertFalse(request.has_header('Authorization'))
            self.assertEqual(parse_qs(url.query)['q'], [a.query])
            self.assertIn('sample', out.getvalue())

    def test_stoogle_uses_local_transport_only(self):
        with patch.object(wf, 'search_stoogle', return_value={'results': []}) as local, \
                patch.object(wf, 'search_online') as remote, patch('sys.stdout', new_callable=io.StringIO):
            wf.cmd_search(SimpleNamespace(tool='stoogle', query='score'))
        local.assert_called_once_with('score')
        remote.assert_not_called()

    def test_search_failure_leaves_a_local_fallback(self):
        with patch.object(wf, 'search_online', side_effect=TimeoutError()), \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(wf.cmd_search(SimpleNamespace(tool='loogle', query='query')), 1)
        self.assertIn('rg', err.getvalue())


class LeanOutput(unittest.TestCase):
    def test_successful_probe_keeps_multiline_output(self):
        cmd = 'lake lean Formal/Probe.lean'
        log = 'Formal/Probe.lean:2:1: warning: unused variable\nNat.add_comm (n m : ℕ) :\n  n + m = m + n\n'
        out = wf.summarize_lean(cmd, 0, log)
        self.assertIn(log.rstrip(), out)
        self.assertEqual(out.count('unused variable'), 1)
        self.assertIn('last-lean.log', wf.summarize_lean(cmd, 0, 'x' * (wf.OUT_CAP + 1)))

    def test_errors_after_the_third_are_short(self):
        log = ''
        for i in range(1, 6):
            log += f'Formal/A.lean:{i}:0: error: unsolved goals\n' + ''.join(f'  goal line {j}\n' for j in range(10))
        out = wf.summarize_lean('lean Formal/A.lean', 1, log)
        self.assertIn('5 errors', out)
        self.assertEqual(out.count('goal line 9'), 3, 'the first three errors in full')
        self.assertEqual(out.count('goal line 1\n'), 5, 'every error keeps its first lines')
        self.assertIn('last-lean.log', out)

    def test_few_errors_unchanged(self):
        log = 'Formal/A.lean:1:0: error: bad\n  detail\n'
        out = wf.summarize_lean('lean Formal/A.lean', 1, log)
        self.assertIn('detail', out)
        self.assertNotIn('first 3', out)


if __name__ == '__main__':
    unittest.main()
