"""Check version selection and the boundary between the proof environment and search."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow import cli, config  # noqa: E402
from workflow.lean import libraries, search  # noqa: E402

STATLEAN = 'a' * 40
MATHLIB = 'b' * 40
TOOLCHAIN = 'leanprover/lean4:v4.35.0'
VERSIONS = dict(statlean=STATLEAN, mathlib=MATHLIB, lean_toolchain=TOOLCHAIN)


class Installed(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        variables = patch.dict(os.environ, STATLEAN_CACHE=temp.name, STOOGLE_HOME=temp.name)
        variables.start()
        self.addCleanup(variables.stop)


class Dependencies(Installed):
    def setUp(self):
        super().setUp()
        self.cfg = config.resolve({'statlean': STATLEAN})
        self.src = self.root / 'lean-envs/statlean-aaaaaaaa/src'
        self.statlean = self.src / '.lake/packages/StatLean'
        self.mathlib = self.src / '.lake/packages/mathlib'
        for folder, module in [(self.statlean, 'StatLean'), (self.mathlib, 'Mathlib')]:
            build = folder / '.lake/build/lib/lean'
            build.mkdir(parents=True)
            (build / (module + '.olean')).touch()
            (folder / '.git').mkdir()
        built = self.src / '.lake/build/lib/lean/Formal.olean'
        built.parent.mkdir(parents=True)
        built.touch()
        for folder in [self.src, self.statlean]:
            (folder / 'lean-toolchain').write_text(TOOLCHAIN + '\n')
        self.manifest = [{'name': 'StatLean', 'rev': STATLEAN}, {'name': 'mathlib', 'rev': MATHLIB}]
        self.write_packages(self.src, self.manifest)
        self.write_packages(self.statlean, self.manifest[1:])
        def git(cmd, **kwargs):
            if cmd[3] in ('status', 'ls-files'):
                return subprocess.CompletedProcess(cmd, 0, stdout='')
            sha = STATLEAN if cmd[2] == str(self.statlean) else MATHLIB
            return subprocess.CompletedProcess(cmd, 0, stdout=sha + '\n')
        self.git = patch.object(subprocess, 'run', side_effect=git)
        self.git.start()
        self.addCleanup(self.git.stop)

    def write_packages(self, folder, packages):
        (folder / 'lake-manifest.json').write_text(json.dumps({'packages': packages}))

    def test_pin_resolves_toolchain_and_full_revisions(self):
        self.assertEqual(self.cfg['lean_env'], 'statlean-aaaaaaaa')
        self.assertEqual(libraries.inspect_environment(self.cfg), VERSIONS)

    def test_remote_head_must_be_an_exact_commit(self):
        with patch.object(subprocess, 'run') as remote:
            remote.return_value.stdout = STATLEAN + '\tHEAD\n'
            self.assertEqual(libraries.latest_commit(), STATLEAN)
            self.assertEqual(remote.call_args.args[0][-2:], [libraries.STATLEAN_URL, 'HEAD'])
            for response in ('', 'abc12345 HEAD', STATLEAN + ' refs/heads/test', STATLEAN + ' HEAD\n' * 2):
                remote.return_value.stdout = response
                with self.assertRaises(ValueError):
                    libraries.latest_commit()
            remote.side_effect = subprocess.TimeoutExpired('git', 30)
            with self.assertRaisesRegex(ValueError, '--no-statlean'):
                libraries.latest_commit()

    def test_same_prefix_cannot_override_the_requested_full_commit(self):
        with self.assertRaisesRegex(ValueError, 'Requested StatLean'):
            libraries.inspect_environment(dict(self.cfg, statlean='a' * 39 + 'f'))

    def test_missing_duplicate_and_malformed_dependency(self):
        for packages in (self.manifest[1:], self.manifest * 2, [{'name': 'mathlib', 'rev': 'main'}]):
            with self.subTest(packages=packages), self.assertRaises(ValueError):
                self.write_packages(self.src, packages)
                libraries.inspect_environment(self.cfg)

    def test_mathlib_must_match_statlean_even_if_stoogle_is_off(self):
        self.write_packages(self.statlean, [{'name': 'mathlib', 'rev': 'c' * 40}])
        self.cfg['search']['stoogle'] = 'off'
        with self.assertRaisesRegex(SystemExit, 'StatLean requires Mathlib'):
            cli._dependencies(self.cfg)

    def test_toolchain_must_match_statlean(self):
        (self.statlean / 'lean-toolchain').write_text('leanprover/lean4:v4.36.0')
        with self.assertRaisesRegex(ValueError, 'requires leanprover'):
            libraries.inspect_environment(self.cfg)

    def test_checkout_and_compiled_files_are_checked(self):
        self.write_packages(self.src, [self.manifest[0], {'name': 'mathlib', 'rev': 'c' * 40}])
        self.write_packages(self.statlean, [{'name': 'mathlib', 'rev': 'c' * 40}])
        with self.assertRaisesRegex(ValueError, 'mathlib checkout'):
            libraries.inspect_environment(self.cfg)
        self.write_packages(self.src, self.manifest)
        self.write_packages(self.statlean, self.manifest[1:])
        (self.statlean / '.lake/build/lib/lean/StatLean.olean').unlink()
        with self.assertRaisesRegex(ValueError, 'StatLean.olean'):
            libraries.inspect_environment(self.cfg)

    def test_stoogle_settings_and_legacy_values(self):
        for value, expected in [(True, True), (False, False), ('auto', True), ('off', False),
                                ('required', 'required')]:
            with self.subTest(value=value):
                raw = {'search': {'stoogle': value}}
                cfg = config.resolve(config.resume_settings(raw))
                self.assertEqual(cfg['search']['stoogle'], expected)
                self.assertIs(config.resolve(raw, {'stoogle': 'auto'})['search']['stoogle'], True)
                self.assertIs(config.resolve(raw, {'stoogle': 'off'})['search']['stoogle'], False)

    def test_default_tools_and_overrides(self):
        self.assertEqual(self.cfg['search'], dict(stoogle=True, stoogle_device='auto', loogle=True, leanexplore=True))
        args = dict(statlean='b' * 8, stoogle='off', loogle=True, leanexplore=False)
        cfg = config.resolve({'search': {'leanexplore': True}, 'statlean': STATLEAN}, args)
        self.assertEqual(cfg['lean_env'], 'statlean-bbbbbbbb')
        self.assertIsNone(cfg['stoogle_fallback'])
        self.assertEqual(cfg['search'], dict(stoogle=False, stoogle_device='auto', loogle=True, leanexplore=False))
        for raw in [{'statlean': 'main'}, {'search': {'loogle': 1}}, {'search': {'stoogle': 1}}, {'search': {'stoogle': 'true'}},
                    {'search': {'stoogle_device': 'invalid'}}, {'search': {'leanexplore': 'false'}}, {'search': {'typo': True}}]:
            with self.subTest(raw=raw), self.assertRaises(SystemExit):
                config.resolve(raw)


class LockedPackages(Installed):
    def test_transitive_sources_and_private_checkout(self):
        package = self.root / '.lake/packages/external'
        package.mkdir(parents=True)

        def git(*args):
            return subprocess.check_output(['git', '-C', str(package), '-c', 'user.name=Test',
                                            '-c', 'user.email=test@localhost', *args], text=True).strip()

        git('init', '-q')
        source = package / 'External.lean'
        source.write_text('def cutoff := 99\n')
        (package / '.gitignore').write_text('Hidden.lean\n')
        git('add', '.')
        git('commit', '-qm', 'Define cutoff')
        lock = {'name': 'external', 'type': 'git', 'rev': git('rev-parse', 'HEAD'), 'url': package.as_uri()}
        (self.root / 'lake-manifest.json').write_text(json.dumps({'packages': [lock]}))
        build = package / '.lake/build'
        build.mkdir(parents=True)
        (build / 'External.olean').touch()
        libraries.check_packages(self.root)
        dest = self.root / 'verification'
        libraries.checkout_packages(self.root, dest)
        for name in ('Hidden.lean', 'Untracked.lean'):
            extra = package / name
            extra.write_text('def injected := 0\n')
            with self.assertRaisesRegex(ValueError, 'local changes'):
                libraries.check_packages(self.root)
            extra.unlink()
        source.write_text('def cutoff := 1\n')
        with self.assertRaisesRegex(ValueError, 'local changes'):
            libraries.check_packages(self.root)
        git('add', 'External.lean')
        with self.assertRaisesRegex(ValueError, 'local changes'):
            libraries.check_packages(self.root)
        self.assertEqual((dest / 'external/External.lean').read_text(), 'def cutoff := 99\n')


class Index(Installed):
    def setUp(self):
        super().setUp()
        executable = patch.object(search.shutil, 'which', return_value='/bin/stoogle')
        executable.start()
        self.addCleanup(executable.stop)
        self.source = dict(commit=STATLEAN, mathlib_rev=MATHLIB, lean_toolchain=TOOLCHAIN, corpus_sha256='c' * 64)

    def install(self, name, mode=None, **override):
        folder = self.root / name
        folder.mkdir()
        (folder / 'manifest.json').write_text(json.dumps({**self.source, **override}))
        meta = {'corpus_sha256': self.source['corpus_sha256']}
        if mode:
            meta['mode'] = mode
        (folder / 'index.json').write_text(json.dumps(meta))
        return folder

    def test_offline_stoogle_round_trip(self):
        client = self.root / 'bin/wf'
        client.parent.mkdir()
        client.write_bytes((Path(__file__).resolve().parents[1] / 'wf/wf').read_bytes())
        tool = Mock()
        tool.query.side_effect = [{'results': [{'name': 'variance', 'module': 'Stats'}]}, ValueError()]
        with search.serve_stoogle(tool) as directory:
            session = dict(commands=['search'], search=['stoogle'], stoogle_dir=directory)
            (self.root / 'session.json').write_text(json.dumps(session))
            cmd = [sys.executable, str(client), 'search', 'stoogle', 'variance σ²']
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('variance — Stats', result.stdout)
            tool.query.assert_called_once_with('variance σ²', server=ANY)
            failed = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            self.assertEqual(failed.returncode, 1)
            self.assertIn('local index unavailable', failed.stderr)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertFalse(Path(directory).exists())

    def test_ignores_current_if_another_installed_release_matches(self):
        self.install('current', commit='a' * 39 + 'f')
        index = self.install('statlean-matching')
        with patch.object(search.Stoogle, '_run', return_value={'results': []}) as run:
            tool, _ = search.find_stoogle(VERSIONS, 'required')
            run.assert_called_once_with('search', '--limit', '1', '--', '')
        self.assertEqual(tool.index, index.resolve(strict=True))

    def test_configured_fallback_respects_pins_and_exact_index_precedence(self):
        previous = 'f' * 40
        self.install('current', commit=previous)
        with patch.object(search.Stoogle, '_run', return_value={'results': []}):
            tool, _ = search.find_stoogle(VERSIONS, 'required', previous)
            self.assertEqual(tool.commit, previous)
            for wrong in (dict(mathlib='d' * 40), dict(lean_toolchain='leanprover/lean4:v4.36.0')):
                self.assertIsNone(search.find_stoogle(dict(VERSIONS, **wrong), 'auto', previous)[0])
            self.install('new')
            self.assertEqual(search.find_stoogle(VERSIONS, 'required', previous)[0].commit, STATLEAN)

    @staticmethod
    def response(mode, reranked=False):
        data = dict(commit=STATLEAN, mode=mode, reranked=reranked,
                    results=[{'name': 'example'}] if mode == 'hybrid' else [])
        return subprocess.CompletedProcess([], 0, stdout=json.dumps(data))

    def test_prefers_hybrid_for_same_revision_and_leaves_cuda_selection_to_stoogle(self):
        self.install('current', mode='lexical')
        index = self.install('other', mode='hybrid')
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES='2'), patch.object(
                subprocess, 'run', return_value=self.response('hybrid', reranked=True)) as run:
            tool, detail = search.find_stoogle(VERSIONS, 'required')
            self.assertEqual(tool.index, index.resolve())
            self.assertIn('GPU reranking', detail)
            self.assertTrue(tool.query('credible set')['reranked'])
            for call in run.call_args_list:
                self.assertTrue(call.args[0][-1].strip())
                self.assertNotIn('--device', call.args[0])
                self.assertNotIn('--rerank', call.args[0])
                self.assertEqual(call.kwargs['env']['CUDA_VISIBLE_DEVICES'], '2')
                self.assertEqual(call.kwargs['env']['HF_HUB_OFFLINE'], '1')
                self.assertEqual(call.kwargs['env']['TRANSFORMERS_OFFLINE'], '1')

    def test_cpu_hybrid_when_cuda_hidden(self):
        self.install('current', mode='hybrid')
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES=''), patch.object(
                subprocess, 'run', return_value=self.response('hybrid')) as run:
            tool, detail = search.find_stoogle(VERSIONS, 'required')
            self.assertEqual(tool.mode, 'hybrid')
            self.assertIn('no reranking', detail)
            self.assertEqual(run.call_args.kwargs['env']['CUDA_VISIBLE_DEVICES'], '')
            self.assertEqual(run.call_count, 1)

    def test_configured_cpu_applies_to_probe_and_queries_after_resume(self):
        self.install('current', mode='hybrid')
        cfg = config.resolve({'search': {'stoogle_device': 'cpu'}})
        restored = config.resolve(config.resume_settings(cfg))
        with patch.object(cli, 'inspect_environment', return_value=VERSIONS), \
                patch.object(cli.lean_mcp, 'launcher', return_value=None), \
                patch.dict(os.environ, CUDA_VISIBLE_DEVICES='0'), \
                patch.object(subprocess, 'run', return_value=self.response('hybrid')) as run:
            tool = cli._dependencies(restored)['stoogle']
            tool.query('credible set')
            self.assertEqual(run.call_count, 2)
            for call in run.call_args_list:
                self.assertEqual(call.args[0][4:8], ['--device', 'cpu', '--rerank', 'off'])
                self.assertEqual(call.kwargs['env']['CUDA_VISIBLE_DEVICES'], '0')

    def test_failed_hybrid_probe_retries_and_keeps_cpu_for_queries(self):
        self.install('current', mode='hybrid')
        results = [subprocess.CalledProcessError(1, 'stoogle'), self.response('hybrid'), self.response('hybrid')]
        with patch.object(subprocess, 'run', side_effect=results) as run:
            tool, detail = search.find_stoogle(VERSIONS, 'required')
            self.assertIn('CPU fallback', detail)
            tool.query('credible set')
            auto, retry, query = run.call_args_list
            self.assertNotIn('--device', auto.args[0])
            self.assertLessEqual(retry.kwargs['timeout'], auto.kwargs['timeout'])
            for call in (retry, query):
                self.assertEqual(call.args[0][4:8], ['--device', 'cpu', '--rerank', 'off'])
            self.assertEqual(query.args[0][-2:], ['--', 'credible set'])

    def test_runtime_retry_keeps_the_query_deadline_and_index(self):
        self.install('current', mode='hybrid')
        results = [self.response('hybrid', reranked=True), subprocess.CalledProcessError(1, 'stoogle'),
                   self.response('hybrid')]
        with patch.object(subprocess, 'run', side_effect=results) as run, \
                patch.object(search.time, 'monotonic', side_effect=[0, 100, 115]):
            tool, _ = search.find_stoogle(VERSIONS, 'required')
            self.assertFalse(tool.query('credible set')['reranked'])
            probe, query, retry = run.call_args_list
            self.assertGreater(probe.kwargs['timeout'], query.kwargs['timeout'])
            self.assertEqual(query.kwargs['timeout'], 90)
            self.assertEqual(retry.kwargs['timeout'], 75)
            self.assertEqual(query.args[0][:4], retry.args[0][:4])
            self.assertEqual(retry.args[0][4:8], ['--device', 'cpu', '--rerank', 'off'])

    def test_missing_models_fall_back_to_exact_lexical_before_older_hybrid(self):
        previous = 'f' * 40
        self.install('current', mode='hybrid', commit=previous)
        self.install('hybrid', mode='hybrid')
        index = self.install('lexical', mode='lexical')
        failure = subprocess.CalledProcessError(1, 'stoogle')
        with patch.object(subprocess, 'run', side_effect=[failure, failure, self.response('lexical')]) as run:
            tool, _ = search.find_stoogle(VERSIONS, 'required', previous)
            self.assertEqual(tool.index, index.resolve())
            self.assertEqual([Path(c.args[0][3]).name for c in run.call_args_list], ['hybrid', 'hybrid', 'lexical'])

    def test_unreadable_index_is_skipped(self):
        self.install('current')
        with patch.object(search.Stoogle, '_run', side_effect=subprocess.CalledProcessError(1, 'stoogle')):
            self.assertIsNone(search.find_stoogle(VERSIONS, 'auto')[0])
            with self.assertRaisesRegex(ValueError, 'integrity'):
                search.find_stoogle(VERSIONS, 'required')

    def test_unverified_or_mismatched_index_is_never_used(self):
        self.install('current', commit='a' * 39 + 'f')
        self.install('wrong-mathlib', mathlib_rev='e' * 40)
        self.install('wrong-lean', lean_toolchain='leanprover/lean4:v4.36.0')
        self.install('bad-index', corpus_sha256='e' * 64)
        with patch.object(search.Stoogle, '_run') as run:
            self.assertIsNone(search.find_stoogle(VERSIONS, 'auto')[0])
            with self.assertRaisesRegex(ValueError, 'Stoogle required'):
                search.find_stoogle(VERSIONS, 'required')
            run.assert_not_called()

    def test_boolean_stoogle_setting_controls_discovery(self):
        self.install('current')
        with patch.object(search.Stoogle, '_run', return_value={'results': []}) as run:
            self.assertIsNone(search.find_stoogle(VERSIONS, False)[0])
            run.assert_not_called()
            self.assertIsNotNone(search.find_stoogle(VERSIONS, True)[0])

    def test_unavailable_cli_and_no_statlean(self):
        with patch.object(search.shutil, 'which', return_value=None):
            self.assertIsNone(search.find_stoogle(VERSIONS, 'auto')[0])
            with self.assertRaisesRegex(ValueError, 'PATH'):
                search.find_stoogle(VERSIONS, 'required')
        with self.assertRaisesRegex(ValueError, 'no StatLean'):
            search.find_stoogle(dict(VERSIONS, statlean=None), 'required')
        self.assertIsNone(search.find_stoogle(VERSIONS, 'off')[0])

    def test_query_cannot_change_index_or_return_a_different_snapshot(self):
        tool = search.Stoogle('/bin/stoogle', self.root, STATLEAN, 'c' * 64)
        query = '--index /somewhere'
        with patch.object(subprocess, 'run') as run:
            run.return_value.stdout = json.dumps({'commit': MATHLIB, 'results': []})
            with self.assertRaisesRegex(ValueError, 'different StatLean'):
                tool.query(query)
            self.assertEqual(run.call_args.args[0][-2:], ['--', query])
            self.assertEqual(run.call_args.kwargs['env']['HF_HUB_OFFLINE'], '1')
        for invalid in ('', 'a' * 2001, {'path': '/tmp'}, '\x00'):
            with self.assertRaises(ValueError):
                tool.query(invalid)
