"""Test backend defaults, overrides, validation and session launch arguments."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from workflow import cli, config


class Config(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = tmp.name
        project = mock.patch.dict(os.environ, LW_ROOT=self.d)
        project.start()
        self.addCleanup(project.stop)
        Path(self.d, 'targets.json').write_text('{"id":"Example","targets":[{"id":"A"}]}')
        ready = mock.patch.object(cli.environment, 'ensure_project')
        ready.start()
        self.addCleanup(ready.stop)

    def test_backend_session_defaults(self):
        for raw, over in [({'backend': 'claude'}, {}), ({}, {'backend': 'claude'})]:
            cfg = config.resolve(raw, over)
            self.assertEqual((cfg['model'], cfg['effort'], cfg['auditor_effort']), ('', '', ''))
        cfg = config.resolve({'model': 'claude-example', 'auditor_effort': 'high'})
        self.assertEqual((cfg['backend'], cfg['model'], cfg['effort'], cfg['auditor_effort']),
                         ('claude', 'claude-example', '', 'high'))

    def test_overrides(self):
        cfg = config.resolve({}, dict(backend='claude', workers=0, wall_s=700, effort='high'))
        self.assertEqual((cfg['backend'], cfg['workers'], cfg['effort']), ('claude', 0, 'high'))
        self.assertEqual(cfg['limits']['wall_s'], 700)
        standalone = config.resolve({}, dict(statlean='off'))
        self.assertEqual(standalone['lean_env'], 'mathlib-' + standalone['mathlib_only']['mathlib'][:8])
        self.assertEqual(config.resolve({}, dict(model='claude-example'))['backend'], 'claude')

    def test_resource_overrides(self):
        for args, expected in [
                ([], ('auto', '70%', '75%')),
                (['--workers', '0'], (0, '70%', '75%')),
                (['--workers', '5', '--memory', '16GiB'], (5, '16GiB', '75%')),
                (['--memory', '55%', '--cpu', '40%'], ('auto', '55%', '40%'))]:
            with mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(cli.main(['config', *args]), 0)
            cfg = json.loads(out.getvalue())
            self.assertEqual((cfg['workers'], cfg['memory'], cfg['cpu']), expected)
        cfg = config.resolve({'workers': 3, 'memory': '16GB', 'cpu': '40%'},
                             {'workers': 'auto', 'memory': 'auto', 'cpu': 'auto'})
        self.assertEqual((cfg['workers'], cfg['memory'], cfg['cpu']), ('auto', '70%', '75%'))

    def test_scheduling_defaults_and_saved_percentages(self):
        folder = Path(config.DEFAULT_CONFIG).parent
        defaults = json.loads((folder / 'default.json').read_text())
        self.assertNotIn('scheduling', defaults)
        policy = json.loads((folder / 'scheduling.json').read_text())
        self.assertEqual(config.resolve({})['scheduling'], policy)
        old = {'memory': 'auto', 'scheduling': {'cpu_percent': 50, 'memory_percent': 40}}
        cfg = config.resolve(old)
        self.assertEqual((cfg['memory'], cfg['cpu']), ('40%', '50%'))
        self.assertEqual(cfg['scheduling'], policy)
        cfg = config.resolve(dict(old, memory='12GiB', cpu='25%'))
        self.assertEqual((cfg['memory'], cfg['cpu']), ('12GiB', '25%'))
        cfg = config.resolve(old, {'memory': '20GiB', 'cpu': 'auto'})
        self.assertEqual((cfg['memory'], cfg['cpu']), ('20GiB', defaults['cpu']))
        self.assertEqual(config.resolve({'memory': 'auto', 'cpu': 'auto'}), config.resolve({}))

    def test_invalid_configuration(self):
        for raw in [{'unknown': True}, {'workers': -1}, {'workers': True}, {'memory': '0GiB'},
                    {'memory': '16'}, {'memory': 123}, {'workers': 'many'}, {'backend': 'invalid'}, {'model': 10}, {'report_format': 'pdf'},
                    {'memory': '0%'}, {'memory': '101%'}, {'memory': '1.5%'}, {'memory': '0g'},
                    {'cpu': 50}, {'cpu': '50'}, {'cpu': '1GiB'}, {'cpu': '0%'}, {'cpu': '101%'},
                    {'scheduling': {'macos_warm_rss_mib': False}}, {'scheduling': {'linux_warm_file_mib': 0}},
                    {'limits': {'wall_s': 0}}, {'limits': {'unknown': 1}}, {'limits': {'poll_s': -2}},
                    {'limits': {'worker_timeout_s': 0}}, {'limits': {'auditor_timeout_s': False}},
                    {'limits': {'worker_attempts': None}},
                    {'mathlib_only': {'mathlib': 'main'}}, {'mathlib_only': {'lean_toolchain': 'invalid'}},
                    {'scheduling': {'threads_per_session': 0}}, {'scheduling': {'memory_percent': 101}},
                    {'scheduling': {'resume_cpu_percent': 90}}, {'scheduling': {'unknown': 1}},
                    {'wait_timeout': 0}, {'lean_lsp_version': 'latest'}, {'stoogle_fallback': 'invalid'}]:
            with self.subTest(raw=raw), self.assertRaises(SystemExit):
                config.resolve(raw)

    def test_dry_run_checks_a_complete_multi_target_report(self):
        task = Path(self.d, 'task')
        task.mkdir()
        (task / 'targets.json').write_text('{"id":"Example","targets":[{"id":"A"},{"id":"B"}]}')
        with mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(['dry-run', '--task', str(task), '--no-statlean', '--verbose']), 0)
        self.assertIn('terminal: delivered audits: 1', out.getvalue())
        self.assertNotIn('./wf search stoogle', out.getvalue())
        self.assertIn('./wf search loogle', out.getvalue())
        self.assertIn('./wf search leanexplore', out.getvalue())

    def test_online_search_opt_out(self):
        for flags, tools in [(['--no-loogle'], ['leanexplore']), (['--no-leanexplore'], ['loogle']),
                             (['--no-loogle', '--no-leanexplore'], [])]:
            with self.subTest(flags=flags), mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(cli.main(['dry-run', '--task', self.d, '--verbose', *flags]), 0)
                for tool in ('loogle', 'leanexplore'):
                    self.assertEqual('./wf search ' + tool in out.getvalue(), tool in tools)

    def test_needs_review_returns_failure_without_acceptance(self):
        result = dict(episode='E', terminal='needs_review', elapsed_s=1,  audits=1,
                      violations=[], workflow={'mode': None}, review_reason='Missing coverage')
        with mock.patch.object(cli, 'make_episode') as make, mock.patch('sys.stdout', new_callable=io.StringIO), \
                mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            make.return_value.admission = None
            make.return_value.run.return_value = result
            self.assertEqual(cli.main(['run', '--task', self.d, '--id', 'E', '--accept', '--no-statlean']), 1)
            self.assertIn('Missing coverage', err.getvalue())

    def test_failed_reader_export_fails_even_after_successful_recheck(self):
        with mock.patch.object(cli, 'make_episode') as make, \
                mock.patch('sys.stdout', new_callable=io.StringIO), mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            make.return_value.root = self.d
            make.return_value.admission = None
            make.return_value.run.return_value = dict(episode='E', terminal='delivered', elapsed_s=1,
                audits=1, violations=[], workflow={'mode': 'solo', 'report_verified': False})
            self.assertEqual(cli.main(['run', '--task', self.d, '--id', 'E', '--accept', '--no-statlean']), 1)
            self.assertIsNotNone(make.return_value.accept_cfg)
            self.assertEqual(cli.main(['run', '--task', self.d, '--id', 'E', '--no-statlean']), 1)
            self.assertIsNone(make.return_value.accept_cfg)
            self.assertIn('Report export failed', err.getvalue())
