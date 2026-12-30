"""Native session transport, source preparation and Lean acceptance."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow import cli, config
from workflow.common import read_json
from workflow.lean import environment, lean_mcp, libraries
from workflow.lean.sandbox import LocalLake
from workflow.lean.verify import Verifier
from workflow.sessions import resources
from workflow.sessions.base import SessionSpec
from workflow.sessions.local import LocalBackend, command, session_env
from workflow.workspace import snapshot


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='local agent ')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, LW_ROOT=tmp.name, STATLEAN_CACHE=str(self.root / 'cache'),
                         CODEX_HOME=str(self.root / 'codex home'), CODEX_SQLITE_HOME='',
                         PATH=tmp.name + os.pathsep + os.environ['PATH'])
        env.start()
        self.addCleanup(env.stop)
        self.source = self.root / 'source notes.tex'
        self.source.write_text('Theorem 1. Two plus two is four.')
        self.cfg = config.load_config(config.DEFAULT_CONFIG)
        self.src = libraries.project(self.cfg)
        (self.src / '.lake/packages').mkdir(parents=True)

    def script(self, name, text):
        exe = self.root / name
        exe.write_text('#!' + sys.executable + '\nimport sys\n'
                       'if "--version" in sys.argv or sys.argv[1:] == ["login", "status"]: print("test-cli"); sys.exit()\n' + text)
        exe.chmod(0o755)

    def test_session_directories_stay_out_of_seeds_and_builds(self):
        live = self.root / 'live'
        for rel in ('.codex/state', '.agents/temp', 'Formal/Basic.lean', 'Task/source/.codex/example'):
            path = live / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('data')
        seed = self.root / 'seed'
        snapshot.rsync(str(live), str(seed))
        check = Verifier(None, str(self.root / 'scratch'), {}, [])
        for dest in (seed, Path(check._copy(str(live)))):
            self.assertFalse((dest / '.codex').exists())
            self.assertFalse((dest / '.agents').exists())
            self.assertTrue((dest / 'Formal/Basic.lean').is_file())
            self.assertTrue((dest / 'Task/source/.codex/example').is_file())

    def test_default_and_source_only_simulation(self):
        with patch.object(cli, 'latest_commit', side_effect=AssertionError('online lookup')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['config']), 0)
            self.assertEqual(json.loads(out.getvalue())['workers'], 'auto')
            self.assertEqual(json.loads(out.getvalue())['memory'], config.DEFAULTS['memory'])
            self.assertEqual(json.loads(out.getvalue())['cpu'], config.DEFAULTS['cpu'])
            self.assertEqual(cli.main(['dry-run', '--source', str(self.source), '--target', 'T', '--target', 'U']), 0)
        self.assertIn('terminal: delivered audits: 1', out.getvalue())
        self.assertEqual(self.cfg['model'], 'gpt-6.3-astra')
        self.assertNotIn('/book', out.getvalue())

    def test_skill_installs_and_runs_from_user_project(self):
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, CODEX_HOME=str(self.root / 'codex home'), CLAUDE_CONFIG_DIR=str(self.root / 'claude'))
        env.pop('LW_ROOT', None)

        def invoke(script, *args, check=True):
            return subprocess.run([sys.executable, str(script), *args], cwd=self.root, env=env, text=True,
                                  capture_output=True, check=check)

        install = root / 'install.py'
        run = self.root / 'codex home/skills/statformalizer/run.py'
        other = self.root / 'claude/skills/statformalizer'
        legacy = run.parent.with_name('statlean')
        unrelated = other.with_name('statlean')
        for link in (legacy, unrelated):
            link.parent.mkdir(parents=True, exist_ok=True)
        legacy.symlink_to(root / 'skills/statlean')
        unrelated.symlink_to(self.root / 'other-checkout/skills/statlean')
        for _ in range(2):
            invoke(install, 'both')
        self.assertFalse(legacy.is_symlink())
        self.assertTrue(unrelated.is_symlink())
        self.assertEqual(run.parent.resolve(), root / 'skills/statformalizer')
        self.assertEqual(other.resolve(), run.parent.resolve())
        self.assertIn('name: statformalizer\n', (run.parent / 'SKILL.md').read_text())
        cfg = json.loads(invoke(run, 'config').stdout)
        self.assertEqual(Path(cfg['runs_root']), self.root / '.statformalizer')
        self.assertIn('terminal: delivered', invoke(run, 'dry-run', '--source', self.source.name, '--target', 'T').stdout)
        invoke(install, 'both', '--uninstall')
        self.assertFalse(run.parent.is_symlink())
        self.assertTrue(unrelated.is_symlink())
        other.mkdir()
        legacy.symlink_to(root / 'skills/statlean')
        self.assertNotEqual(invoke(install, 'both', check=False).returncode, 0)
        self.assertFalse(run.parent.is_symlink())
        self.assertTrue(legacy.is_symlink())
        invoke(install, 'both', '--uninstall')
        self.assertFalse(legacy.is_symlink())
        self.assertTrue(other.is_dir())

    def test_inputs_and_guards(self):
        task = Path(snapshot.prepare_task(self.root / 'input', self.source, ['x', 'z']))
        self.assertEqual((task / 'source/book.txt').read_text(), self.source.read_text())
        self.assertIn('T2', (task / 'PROBLEM.md').read_text())
        self.assertIn('Task/source/book.txt', (task / 'PROBLEM.md').read_text())
        with self.assertRaisesRegex(ValueError, 'target'):
            snapshot.prepare_task(self.root / 'bad', self.source, [' '])

    def test_first_run_setup_failure_leaves_run_name_available(self):
        args = ['run', '--source', str(self.source), '--target', 'T', '--id', 'first']
        with patch.object(environment, 'check_tools', return_value=[]), \
                patch.object(environment, 'initialize', side_effect=OSError('interrupted')) as init, \
                contextlib.redirect_stderr(io.StringIO()):
            for _ in range(2):
                with self.assertRaises(SystemExit):
                    cli.main(args)
                self.assertFalse((self.root / '.statformalizer/first').exists())
            self.assertEqual(init.call_count, 2)

    def test_installed_project_still_requires_a_working_login(self):
        built = self.src / '.lake/build/lib/lean/Formal.olean'
        built.parent.mkdir(parents=True)
        built.touch()
        with patch.object(environment, 'check_tools', return_value=['login']), self.assertRaisesRegex(ValueError, 'login'):
            environment.ensure_project(self.cfg)

    def test_codex_login_can_succeed_in_a_read_only_session(self):
        with patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_SQLITE_HOME=''), \
                patch.object(environment.shutil, 'which', return_value='/bin/tool'), \
                patch.object(environment.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                patch.object(os, 'access', return_value=False), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(environment.check_tools(self.cfg), ['writable Codex state directory'])
            os.environ['CODEX_SQLITE_HOME'] = str(self.root / 'new' / 'db')
            self.assertEqual(environment.check_tools(self.cfg), ['writable Codex state directory'])
            self.assertEqual(environment.check_tools(dict(self.cfg, backend='claude')), [])

    def test_doctor_reports_unfinished_build(self):
        (self.src / 'lake-manifest.json').write_text('{}')
        with patch.object(environment.shutil, 'which', return_value='/bin/tool'), \
                patch.object(environment.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(environment.doctor(self.cfg), 1)
        self.assertIn('build incomplete', out.getvalue())
        self.assertIn('workflow.cli init', out.getvalue())

    def test_doctor_checks_stoogle_for_installed_project(self):
        (self.src / 'lake-manifest.json').write_text('{}')
        built = self.src / '.lake/build/lib/lean/Formal.olean'
        built.parent.mkdir(parents=True)
        built.touch()
        info = dict(statlean=self.cfg['statlean'], **self.cfg['mathlib_only'])
        self.cfg['search']['stoogle_device'] = 'cpu'
        with patch.object(environment, 'check_tools', return_value=[]), \
                patch.object(libraries, 'inspect_environment', return_value=info), \
                patch.object(environment.search, 'find_stoogle', return_value=(object(), 'matched index')) as search, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(environment.doctor(self.cfg), 0)
            search.assert_called_once_with(info, True, self.cfg['stoogle_fallback'], device='cpu')
            self.assertIn('Stoogle: matched index', out.getvalue())
            self.cfg['search']['stoogle'] = 'required'
            search.side_effect = ValueError('Stoogle required: no matching index')
            self.assertEqual(environment.doctor(self.cfg), 1)
            self.assertIn('no matching index', out.getvalue())

    def test_init_pins_versions_and_can_retry(self):
        cfg = self.cfg
        tmp = self.root / 'fresh'
        cfg['cache_root'] = str(tmp)
        src = libraries.project(cfg)
        tc, rev = 'leanprover/lean4:v4.40.0', 'd' * 40
        info = dict(statlean=cfg['statlean'], mathlib=rev, lean_toolchain=tc)
        with patch.dict(os.environ, {'SSL_CERT_DIR': ''}), patch.object(environment.sys, 'platform', 'linux'), \
                patch.object(environment.ssl, 'get_default_verify_paths') as paths, \
                patch('workflow.lean.libraries.official_pins', return_value=(tc, rev)) as pins, \
                patch.object(environment.subprocess, 'run', side_effect=[OSError('interrupted'), None, None]) as run, \
                patch.object(cli, 'load_config', return_value=cfg), \
                patch.object(cli, 'inspect_environment', return_value=info) as inspect, \
                contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop('CURL_CA_BUNDLE', None)
            paths.return_value.cafile = '/certs/system.pem'
            with self.assertRaisesRegex(OSError, 'interrupted'):
                environment.initialize(cfg)
            self.assertEqual(run.call_args.kwargs['env']['CURL_CA_BUNDLE'], '/certs/system.pem')
            os.environ['CURL_CA_BUNDLE'] = '/certs/custom.pem'
            self.assertEqual(cli.main(['init']), 0)
            inspect.assert_called_once_with(cfg)
            self.assertEqual(run.call_args.kwargs['env']['CURL_CA_BUNDLE'], '/certs/custom.pem')
            self.assertEqual((src / 'lean-toolchain').read_text().strip(), tc)
            self.assertIn(rev, (src / 'lakefile.toml').read_text())
            self.assertEqual(run.call_args_list[-2].args[0], ['lake', 'exe', 'cache', 'get'])
            self.assertEqual(run.call_args_list[-2].kwargs['env']['MATHLIB_NO_CACHE_ON_UPDATE'], '1')
            self.assertEqual(run.call_args_list[-1].args[0], ['lake', 'build'])
            pins.assert_called_once()

    def test_standalone_uses_its_own_pins(self):
        pins = dict(lean_toolchain='leanprover/lean4:v4.39.0', mathlib='c' * 40)
        cfg = config.resolve(dict(statlean=None, mathlib_only=pins))
        with patch('workflow.lean.libraries.official_pins', side_effect=AssertionError), \
                patch.object(environment.subprocess, 'run'), \
                contextlib.redirect_stdout(io.StringIO()):
            environment.initialize(cfg)
        src = libraries.project(cfg)
        self.assertEqual((src / 'lean-toolchain').read_text().strip(), pins['lean_toolchain'])
        self.assertIn(pins['mathlib'], (src / 'lakefile.toml').read_text())
        self.assertNotIn('StatLean', (src / 'lakefile.toml').read_text())

    def test_auditor_requires_completed_cli_and_unchanged_input(self):
        for name, extra, expected in [('ok', '', 'completed'), ('crash', 'sys.exit(1)', 'failed'),
                                      ('tamper', 'Path("Formal.lean").write_text("changed")', 'failed'),
                                      ('missing', 'sys.exit(0)', 'failed')]:
            with self.subTest(name=name):
                self.script('codex', 'from pathlib import Path\nPath(".audit/report.json").write_text("{}")\n'
                            + extra + '\nprint(\'{"type":"turn.completed","usage":{"input_tokens":4}}\')\n')
                seed = self.root / name
                (seed / '.audit').mkdir(parents=True)
                (seed / 'Formal.lean').write_text('original')
                spec = SessionSpec(name, 'auditor', 'test', str(seed), 10)
                be = LocalBackend('codex', self.root / 'sessions', self.src)
                s = be.start(spec)
                s.proc.wait(timeout=10)
                self.assertFalse(s.alive())
                self.assertEqual(s.result().state, expected)
                self.assertEqual((seed / 'Formal.lean').read_text(), 'original')
                self.assertNotIn('danger-full-access', command('codex', spec))

    def test_codex_session_preserves_named_permission_profile(self):
        spec = SessionSpec('formalizer-1', 'formalizer', '', str(self.src), None)
        with patch.dict(os.environ, CODEX_PERMISSION_PROFILE='cluster'):
            args = command('codex', spec)
            self.assertIn('default_permissions="cluster"', args)
            self.assertNotIn('--sandbox', args)
        for profile in ('', ':danger-full-access', 'invalid/option'):
            with patch.dict(os.environ, CODEX_PERMISSION_PROFILE=profile):
                self.assertIn('workspace-write', command('codex', spec))

    def test_lean_lsp_detection_and_opt_out(self):
        self.assertTrue(self.cfg['lean_lsp'])
        with self.assertRaises(SystemExit):
            config.resolve({'lean_lsp': 'off'})
        with patch.dict(os.environ, PATH=str(self.root), LEAN_LSP_MCP_BIN=''):
            self.assertFalse(lean_mcp.launcher(self.cfg))
            self.script('uvx', 'raise AssertionError("preview must not start MCP")')
            self.assertEqual(lean_mcp.launcher(dict(self.cfg, lean_lsp_version='1.2.3')),
                             (str(self.root / 'uvx'), '--from', 'lean-lsp-mcp==1.2.3', 'lean-lsp-mcp'))
            self.script('lean-lsp-mcp', '')
            self.assertEqual(lean_mcp.launcher(self.cfg), (str(self.root / 'lean-lsp-mcp'),))
            self.assertFalse(lean_mcp.launcher(dict(self.cfg, lean_lsp=False)))
            os.environ['LEAN_LSP_MCP_BIN'] = str(self.root / 'missing')
            self.assertFalse(lean_mcp.launcher(self.cfg))

    def test_lean_lsp_session_arguments(self):
        for role in ('formalizer', 'worker', 'auditor'):
            work = self.root / role
            spec = SessionSpec(role, role, 'test', str(self.src), 5, lean_lsp=('/bin/lean-lsp-mcp',))
            services = resources.SessionServices(work)
            codex = command('codex', spec, work, services)
            claude = command('claude', spec, work, services)
            if role == 'auditor':
                self.assertNotIn('--mcp-config', claude)
                self.assertNotIn('statlean_lsp', ' '.join(codex))
                continue
            server = json.loads(claude[claude.index('--mcp-config') + 1])['mcpServers']['statlean_lsp']
            self.assertEqual(server['env'][resources.SESSION_KEY], services.token)
            self.assertEqual(server['env']['LEAN_PROJECT_PATH'], str(work.resolve()))
            self.assertIn('lean_loogle', server['env']['LEAN_MCP_DISABLED_TOOLS'])
            cfg = next(v for v in codex if v.startswith('mcp_servers.statlean_lsp='))
            self.assertIn(services.token, cfg)
            self.assertIn(str(work.resolve()), cfg)
            allowed = claude[claude.index('--allowedTools') + 1]
            for name in lean_mcp.TOOLS:
                self.assertIn('mcp__statlean_lsp__' + name, allowed)
                self.assertIn(name, cfg)
            self.assertNotIn('lean_run_code', allowed)

    def test_lean_lsp_dry_run(self):
        with patch.dict(os.environ, LEAN_LSP_MCP_BIN=sys.executable):
            for flags, enabled in [([], True), (['--no-lean-lsp'], False)]:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(['dry-run', '--source', str(self.source), '--target', 'T',
                                               '--verbose', *flags]), 0)
                self.assertEqual('lean_diagnostic_messages' in out.getvalue(), enabled)
                self.assertIn('./wf lean', out.getvalue())

    def test_proof_threads(self):
        for given, expected in [('1', '1'), ('8', '2')]:
            with patch.dict(os.environ, LEAN_NUM_THREADS=given):
                self.assertEqual(session_env('codex')['LEAN_NUM_THREADS'], expected)
                self.assertEqual(environment.lean_env()['LEAN_NUM_THREADS'], given)
        for cpus, expected in [(2, 1), (8, 2), (32, 4)]:
            with patch.object(resources, 'allocation', return_value=resources.Allocation(cpus, 32000)):
                self.assertEqual(LocalLake(self.src, self.root).threads, expected)
        with patch.dict(os.environ, LEAN_NUM_THREADS='3'):
            self.assertEqual(environment.proof_env(4)['LEAN_NUM_THREADS'], '3')

    def test_session_isolates_provider_settings(self):
        with patch.dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN='one', OPENAI_API_KEY='two', LEAN_PATH='/parent'):
            self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', session_env('codex'))
            self.assertNotIn('OPENAI_API_KEY', session_env('claude'))
            self.assertNotIn('LEAN_PATH', session_env('codex'))
            self.assertEqual(session_env('claude')['CLAUDE_CODE_OAUTH_TOKEN'], 'one')

    def test_claude_session_and_timeout(self):
        self.script('claude', 'print(\'{"type":"result","subtype":"success","usage":{"output_tokens":3}}\')')
        spec = SessionSpec('one', 'formalizer', 'test', str(self.src / '.lake/packages'), 5, model='', effort='')
        self.assertNotIn('--model', command('claude', spec))
        self.assertNotIn('bypassPermissions', command('claude', spec))
        be = LocalBackend('claude', self.root / 'sessions', self.src)
        s = be.start(spec)
        s.proc.wait(timeout=10)
        self.assertFalse(s.alive())
        self.assertEqual(s.result().state, 'completed')
        self.assertEqual(s.usage()['tokens']['output'], 3)
        self.script('claude', 'import time\ntime.sleep(60)')
        spec.name, spec.timeout_s = 'two', 0
        s = be.start(spec)
        s.alive()
        s.proc.wait(timeout=5)
        self.assertEqual(s.result().state, 'timeout')

    def test_session_releases_mcp_once(self):
        be_dir = self.root / 'sessions'
        for mode in ('completed', 'timeout', 'cancel', 'kill'):
            script = """print('{"type":"result","subtype":"success"}')""" if mode == 'completed' else 'import time\ntime.sleep(60)'
            self.script('claude', script)
            spec = SessionSpec(mode, 'worker', 'test', str(self.src / '.lake/packages'),
                               0 if mode == 'timeout' else 30, lean_lsp=('/bin/lean-lsp-mcp',))
            s = LocalBackend('claude', be_dir, self.src).start(spec)
            with patch.object(s.services, 'close', return_value={'remaining': []}) as close:
                if mode == 'kill':
                    s.kill_hard()
                elif mode == 'cancel':
                    s.cancel()
                elif mode == 'timeout':
                    s.alive()
                s.proc.wait(timeout=5)
                self.assertFalse(s.alive())
                self.assertEqual(s.usage()['service_cleanup'], {'remaining': []})
                self.assertEqual(s.result().state, 'cancelled' if mode in ('kill', 'cancel') else mode)
                close.assert_called_once_with()

    def test_cancel_host_check(self):
        work = self.root / 'verification'
        work.mkdir()
        for name in ('lakefile.toml', 'lean-toolchain', 'lake-manifest.json'):
            (self.src / name).touch()
            (work / name).touch()
        lake = LocalLake(self.src, self.root)
        marker = work / 'running'
        lake.cancelled = marker.exists
        command = [sys.executable, '-c', "import pathlib,time; pathlib.Path('running').touch(); time.sleep(30)"]
        rc, _ = lake.run(work, command, 6)
        self.assertEqual(rc, 130)

    def build_template(self):
        src = self.src
        (src / 'Formal').mkdir()
        (src / 'Formal/Basic.lean').write_text('import Init\n')
        (src / 'Formal.lean').write_text('import Formal.Basic\n')
        (src / 'lean-toolchain').write_text(self.cfg['mathlib_only']['lean_toolchain'] + '\n')
        (src / 'lakefile.toml').write_text('name = "formal"\ndefaultTargets = ["Formal"]\n[[lean_lib]]\nname = "Formal"\n')
        subprocess.run(['lake', 'build'], cwd=src, env=environment.lean_env(), check=True)

    @unittest.skipUnless(os.getenv('TEST_LOCAL_LEAN') == '1', 'requires the configured Lean toolchain')
    def test_counterexamples(self):
        self.build_template()
        from workflow.lean.verify import Verifier, PINNED, template_files
        from workflow.common import sha256_file
        from workflow.workspace.snapshot import outcomes
        (self.src / 'Formal.lean').write_text('''theorem Formal.a : 2 = 3 := by sorry
/-- Two and three are distinct. -/
theorem Formal.a_counterexample : ¬ (2 = 3) := by decide
theorem Formal.b : 1 = 3 := by sorry
theorem Formal.b_counterexample : ¬ (2 = 3) := by decide
theorem Formal.c : 2 = 4 := by sorry
theorem Formal.c_counterexample : ¬ (2 = 4) := by sorry
theorem Formal.d : 2 = 2 := by rfl
theorem Formal.e : ∃ a : Nat, (∀ n : Nat, n ≤ a) ∧ (∀ n : Nat, a ≤ n) := by sorry
theorem Formal.f.{x,y} : ∀ (_ : Type x) (_ : Type y), False := by sorry
theorem Formal.f_counterexample.{u,v} : ¬ (∀ (_ : Type v) (_ : Type u), False) :=
  fun h => h PUnit PUnit
theorem Formal.g.{x} : ∀ (_ : Type x), False := by sorry
theorem Formal.g_counterexample : ¬ (∀ (_ : Type), False) := fun h => h Unit
''')
        mapping = {key: ['Formal.' + key] for key in 'abcdefg'}
        (self.src / 'Task').mkdir()
        (self.src / 'Task/mapping.json').write_text(json.dumps(mapping))
        task = {'targets': [{'id': key} for key in mapping]}
        v = Verifier(LocalLake(self.src, str(Path(cli.AGENT, 'checks'))), str(self.root / 'scratch'),
                     {n: sha256_file(self.src / n) for n in PINNED}, task['targets'], template_files(self.src))
        check = v.check(str(self.src), 'statements')
        self.assertTrue(check['passed'], check['problems'])
        rows = outcomes(task, 'partial', check)
        self.assertEqual([r['status'] for r in rows],
                         ['counterexample_verified', 'incomplete', 'incomplete', 'proved', 'incomplete',
                          'counterexample_verified', 'incomplete'])
        self.assertEqual(rows[0]['counterexamples'], ['Formal.a_counterexample'])
        neg = check['facts']['Formal.a']['counterexample']
        self.assertEqual(neg['doc'].strip(), 'Two and three are distinct.')
        self.assertIn('theorem Formal.a_counterexample', neg['source'])
        self.assertIn('¬', neg['type'])
        fact = check['facts']['Formal.e']
        a, first, second = fact['variables']
        self.assertEqual([(v['name'], v['quantifier'], v['scope']) for v in fact['variables']],
                         [('a', '∃', []), ('n', '∀', [1]), ('n', '∀', [1])])
        flat = ''.join(fact['conclusion'].split())
        self.assertEqual(first['offsets'] + second['offsets'], [i for i, c in enumerate(flat) if c == 'n'])
        self.assertEqual(len(a['offsets']), 3)

    @unittest.skipUnless(os.getenv('TEST_LOCAL_LEAN') == '1', 'requires the configured Lean toolchain')
    def test_delivery_rebuilds_from_the_locked_dependency(self):
        repo = self.root / 'library'
        repo.mkdir()
        tc = self.cfg['mathlib_only']['lean_toolchain']
        (repo / 'lean-toolchain').write_text(tc + '\n')
        (repo / 'lakefile.toml').write_text('name = "mathlib"\n[[lean_lib]]\nname = "Mathlib"\n')
        source = 'def External.cutoff : Nat := 99\n'
        (repo / 'Mathlib.lean').write_text(source)
        git = ['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@localhost']
        for args in [('init', '-q'), ('add', '.'), ('commit', '-qm', 'Define cutoff')]:
            subprocess.run(git + list(args), check=True)
        rev = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()
        settings = dict(statlean=None, mathlib_only=dict(lean_toolchain=tc, mathlib=rev))
        cfgfile = self.root / 'config.json'
        cfgfile.write_text(json.dumps(settings))
        src = libraries.project(config.resolve(settings))
        libraries.write_project(src, tc, rev)
        lakefile = src / 'lakefile.toml'
        lakefile.write_text(lakefile.read_text().replace('https://github.com/leanprover-community/mathlib4',
                                                        repo.as_uri()))
        env = patch.dict(os.environ, GIT_ALLOW_PROTOCOL='file')
        env.start()
        self.addCleanup(env.stop)
        subprocess.run(['lake', 'build'], cwd=src, env=environment.lean_env(), check=True)
        cached = src / '.lake/packages/mathlib/Mathlib.lean'
        cached.write_text(source.replace('99', '1'))
        args = ['run', '--source', str(self.source), '--id', 'locked', '--config', str(cfgfile),
                '--target', 'Theorem 1', '--accept', '--workers', '0', '--no-lean-lsp', '--no-stoogle',
                '--no-loogle', '--no-leanexplore', '--wall-s', '180']
        self.script('codex', SESSION.replace('theorem Formal.good', r'import Mathlib\ntheorem Formal.good')
                    .replace('2 + 2 = 4 := by rfl', 'External.cutoff < 100 := by decide')
                    .replace('Two plus two is four.', 'The cutoff is less than one hundred.'))
        self.source.write_text('Theorem 1. The cutoff is less than one hundred.')
        with self.assertRaisesRegex(SystemExit, 'local changes'):
            cli.main(args)
        cached.write_text(source)
        self.assertEqual(cli.main(args), 0)
        self.assertEqual(cli.main(['export', 'locked', '--include-evidence']), 0)
        dest = self.root / 'formalizations/locked'
        subprocess.run(['lake', 'build'], cwd=dest / 'lean', env=environment.lean_env(), check=True)
        self.assertEqual((dest / 'lean/.lake/packages/mathlib/Mathlib.lean').read_text(), source)
        self.assertEqual(cli.main(['verify', str(dest)]), 0)
        cached.write_text(source.replace('99', '1'))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(['verify', str(dest)])

    @unittest.skipUnless(os.getenv('TEST_LOCAL_LEAN') == '1', 'requires the configured Lean toolchain')
    def test_real_lean_episode(self):
        self.build_template()
        src = self.src
        self.script('codex', SESSION)
        args = ['run', '--source', str(self.source), '--target', 'Theorem 1', '--id', 'native', '--accept',
                '--wall-s', '600']
        libs = dict(lean_toolchain=self.cfg['mathlib_only']['lean_toolchain'], statlean=self.cfg['statlean'], mathlib=None)
        with patch.dict(os.environ, LEAN_LSP_MCP_BIN=sys.executable), \
                patch('workflow.cli.inspect_environment', return_value=libs), \
                patch('workflow.review.acceptance.inspect_environment', return_value=libs):
            self.assertEqual(cli.main(args), 0)
        root = self.root / '.statformalizer/native'
        self.assertFalse((root / 'final').exists())
        self.assertEqual(list(root.rglob('book.txt')), [root / 'input/source/book.txt'])
        self.assertFalse((self.root / 'formalizations').exists())
        self.assertFalse(list((root.parent / 'cache/verify').iterdir()))
        self.assertEqual((root.parent / '.gitignore').read_text(), '*\n')
        result = read_json(root / 'result.json')
        accepted = read_json(root / 'acceptance.json')['summary']
        self.assertTrue(accepted['mechanical_pass'])
        self.assertTrue((root / 'REPORT.html').is_file())
        self.assertTrue((root / 'stable/blueprint/src/content.tex').is_file())
        self.assertTrue((root / 'stable/blueprint/src/context.tex').is_file())
        self.assertFalse((root / 'stable/blueprint/src/draft.tex').exists())
        self.assertFalse((root / 'stable/NOTES.md').exists())
        self.assertEqual([s['role'] for s in result['sessions']], ['formalizer', 'auditor'])
        self.assertEqual(result['sessions'][0]['service_cleanup']['remaining'], [])
        self.assertNotIn('service_cleanup', result['sessions'][1])
        self.assertEqual(result['runtime'], 'local')
        self.assertEqual(result['resources']['workers'], 'auto')
        self.assertEqual(result['resources']['peak_workers'], 0)
        self.assertEqual(result['audit_verdicts'], ['PASS'])
        self.assertEqual(cli.main(['export', 'native', '--include-evidence']), 0)
        portable = self.root / 'formalizations/native'
        self.assertEqual((portable / 'blueprint/src/context.tex').read_text(), 'Arithmetic.')
        subprocess.run(['lake', 'build'], cwd=portable / 'lean', env=environment.lean_env(), check=True)
        self.assertEqual(cli.main(['export', 'native', '--include-evidence']), 0)
        with patch('workflow.review.acceptance.inspect_environment', return_value=libs):
            self.assertEqual(cli.main(['verify', str(portable)]), 0)
        self.assertFalse((portable / 'acceptance.json').exists())
        # A replacement statement can compile successfully and still violate the freeze.
        candidate = root / 'stable/Formal/Result.lean'
        with patch('workflow.review.acceptance.inspect_environment', return_value=libs):
            candidate.write_text('theorem Formal.good : 2 + 2 = 4 := by decide\n')
            self.assertEqual(cli.main(['verify', 'native']), 0)
            current = read_json(root / 'result.json')
            self.assertNotEqual(current['checkpoint'], result['checkpoint'])
            self.assertEqual(read_json(root / 'resume.json')['checkpoint'], current['checkpoint'])
            self.assertNotEqual(current['project_hash'], result['project_hash'])
            starter = root / 'stable/Formal/Basic.lean'
            self.assertEqual(starter.read_bytes(), (src / 'Formal/Basic.lean').read_bytes())
            starter.write_text('theorem unused : True := trivial\n')
            self.assertEqual(cli.main(['verify', 'native']), 1)
            orphan = read_json(root / 'acceptance.json')['summary']
            self.assertFalse(orphan['mechanical_pass'])
            self.assertTrue(any('not reached' in p for p in orphan['problems']))
            starter.write_bytes((src / 'Formal/Basic.lean').read_bytes())
            candidate.write_text('theorem Formal.good : 1 + 1 = 2 := by rfl\n')
            self.assertEqual(cli.main(['verify', str(root)]), 1)
            self.assertFalse((root / 'REPORT.html').exists())
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.main(['export', 'native', '--output', str(self.root / 'retry')])
            self.assertFalse((self.root / 'retry/native').exists())
            changed = read_json(root / 'acceptance.json')['summary']
            self.assertFalse(changed['mechanical_pass'])
            self.assertTrue(any('differ from the approved version' in p for p in changed['problems']))

            candidate.write_text('theorem Formal.good : 2 + 2 = 4 := by sorry\n')
            self.assertEqual(cli.main(['verify', 'native']), 1)
            unfinished = read_json(root / 'acceptance.json')['summary']
            self.assertFalse(unfinished['mechanical_pass'])
            self.assertTrue(any('sorry' in p for p in unfinished['problems']))


SESSION = r'''
import json, subprocess
from pathlib import Path
prompt = sys.stdin.read()
def save(name, obj):
    Path(name).parent.mkdir(exist_ok=True)
    Path(name).write_text(json.dumps(obj))
if 'independent Auditor' in prompt:
    assert Path('Task/source/book.txt').is_file()
    assert 'Task/source/book.txt' in prompt and 'Task/source/book.pdf' in prompt
    save('.audit/report.json', {'verdict': 'PASS', 'findings': [], 'reviewed_targets': ['T1'],
        'items': [{'name': 'Formal.good', 'verdict': 'ok', 'classification': 'Source',
                   'book_ref': 'Theorem 1', 'book_text': 'Two plus two is four.'}]})
else:
    Path('Formal.lean').write_text('import Formal.Result\n')
    Path('Formal/Result.lean').write_text('theorem Formal.good : 2 + 2 = 4 := by rfl\n')
    save('Task/mapping.json', {'T1':['Formal.good']})
    Path('blueprint/src').mkdir(parents=True, exist_ok=True)
    Path('blueprint/src/context.tex').write_text('Arithmetic.')
    Path('blueprint/src/content.tex').write_text(
        '\\input {context}\n'
        r'\begin{theorem}\label{good}\lean{Formal.good}Two plus two is four.\end{theorem}'
        r'\begin{proof}Compute the sum.\end{proof}')
    Path('blueprint/src/draft.tex').write_text('unfinished')
    Path('NOTES.md').write_text('session notes')
    save('blueprint/fidelity.json', {'T1': {'book': 'Theorem 1', 'hypotheses': [], 'clauses': [
        {'decl': 'Formal.good', 'clause': 'Two plus two is four.', 'classification': 'Source', 'evidence':'Nat addition'}]}})
    for cmd in ['audit', 'finish']:
        subprocess.run(['./wf', cmd], check=True, capture_output=True)
        while True:
            log = subprocess.check_output(['./wf','wait','--timeout','10'], text=True)
            if cmd + '_result' in log:
                assert 'rejected' not in log and 'failed' not in log, log
                if cmd == 'audit':
                    output = subprocess.check_output(['./wf', 'status'], text=True)
                    checked = json.JSONDecoder().raw_decode(output)[0]['inspection']
                    assert not checked['stale'] and checked['targets_with_clean_axioms'] == 1, output
                    assert checked['open_declarations'] == 0, output
                break
print('{"type":"turn.completed","usage":{"input_tokens":7}}')
'''
