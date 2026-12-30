"""Configure, check and run Lean formalization tasks."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import tempfile
import subprocess
import sys

from . import AGENT, config
from .common import WORKFLOW_DETAILS, atomic_json, read_json, sha256_file
from .lean import environment, lean_mcp
from .lean.libraries import inspect_environment, latest_commit, project
from .lean.sandbox import LocalLake
from .lean.search import find_stoogle
from .lean.verify import PINNED, Verifier, template_files
from .review import fidelity, report
from .runner import Episode, Limits
from .sessions.fake import FakeBackend
from .sessions.local import LocalBackend
from .workspace import history, publication, snapshot


def add_config_args(p: argparse.ArgumentParser) -> None:
    """The template and the settings a command line may override."""
    p.add_argument('--config', help='JSON configuration file')
    p.add_argument('--backend', choices=config.BACKENDS, help='codex or claude')
    p.add_argument('--statlean', metavar='REV', help='latest or a commit of at least 8 hex digits')
    p.add_argument('--no-statlean', dest='statlean', action='store_const', const='off', help='use Mathlib alone')
    p.add_argument('--stoogle', choices=('auto', 'required', 'off'), help='local StatLean search')
    p.add_argument('--no-stoogle', dest='stoogle', action='store_const', const='off', help='disable Stoogle')
    p.add_argument('--loogle', action=argparse.BooleanOptionalAction, help='online Loogle search (default on)')
    p.add_argument('--leanexplore', action=argparse.BooleanOptionalAction, help='online LeanExplore search (default on)')
    p.add_argument('--lean-lsp', action=argparse.BooleanOptionalAction, help='use Lean LSP MCP when available (default on)')
    p.add_argument('--model', help="model to use with the selected backend")
    p.add_argument('--effort', help='reasoning effort of the Formalizer and Workers')
    p.add_argument('--auditor-effort', help='reasoning effort of the auditor')
    p.add_argument('--workers', metavar='N', type=lambda v: v if v == 'auto' else int(v),
                   help='parallel Worker ceiling (default auto, 0 for the Formalizer alone)')
    p.add_argument('--memory', metavar='BUDGET', help='run memory budget (auto, 60%% or 32GiB)')
    p.add_argument('--cpu', metavar='SHARE', help='CPU share for Worker scheduling (auto or e.g. 50%%)')
    p.add_argument('--report-format', choices=report.FORMATS, help='reader format (default: html)')
    p.add_argument('--report-template', metavar='FILE', help='custom HTML reader template')
    p.add_argument('--wall-s', type=int, help='run time limit in seconds (default unlimited)')


def overrides(a) -> dict:
    return {'statlean': a.statlean, 'stoogle': a.stoogle, 'loogle': a.loogle, 'leanexplore': a.leanexplore,
            'backend': a.backend, 'model': a.model, 'effort': a.effort, 'auditor_effort': a.auditor_effort,
            'workers': a.workers, 'memory': a.memory, 'cpu': a.cpu, 'wall_s': a.wall_s, 'lean_lsp': a.lean_lsp,
            'report_format': a.report_format, 'report_template': a.report_template}


def load_config(path: str, over: dict = None) -> dict:
    cfg = config.load_config(path, over)
    if cfg['statlean'] == 'latest':
        sha = latest_commit()
        cfg.update(statlean=sha, lean_env='statlean-' + sha[:8])
    return cfg


def _online(cfg):
    return [name for name in ('loogle', 'leanexplore') if cfg['search'][name]]


def _dependencies(cfg):
    try:
        libraries = inspect_environment(cfg)
        tool, reason = find_stoogle(libraries, cfg['search']['stoogle'], cfg['stoogle_fallback'],
                                    device=cfg['search']['stoogle_device'])
    except (ValueError, OSError) as e:
        raise SystemExit(f'dependencies: {e}') from e
    if tool and tool.commit != libraries['statlean']:
        print(f"Stoogle index {tool.commit[:8]} · checking proofs with StatLean {libraries['statlean'][:8]}", flush=True)
    if libraries['statlean'] and tool is None and cfg['search']['stoogle'] is True:
        print(f'Stoogle unavailable ({reason}). Using local StatLean sources.', file=sys.stderr)
    return dict(libraries=libraries, stoogle=tool, online=_online(cfg), lean_lsp=lean_mcp.launcher(cfg),
                report_format=cfg['report_format'], report_template=cfg['report_template'])


def make_episode(cfg: dict, task_dir: str, episode_id: str) -> Episode:
    root = os.path.join(cfg['runs_root'], episode_id)
    dependencies = _dependencies(cfg)
    Path(root).mkdir(parents=True)
    snapshot.stage(task_dir, Path(root, 'input'))
    task_dir = str(Path(root, 'input'))
    task = snapshot.targets(task_dir)
    env_src = str(project(cfg))
    be = LocalBackend(cfg['backend'], os.path.join(root, 'sessions'), env_src,
                      threads=cfg['scheduling']['threads_per_session'])
    sb = LocalLake(env_src, os.path.join(AGENT, 'checks'))
    pins = {n: sha256_file(os.path.join(env_src, n)) for n in PINNED}
    template = template_files(env_src)
    ver = Verifier(sb, os.path.join(cfg['scratch_root'], episode_id), pins, task['targets'], template)
    # Worker verification has a separate build directory and queue.
    stub = (Verifier(sb, os.path.join(cfg['scratch_root'], episode_id + '-stub'), pins, task['targets'], template)
            if cfg['workers'] else None)
    episode = Episode(episode_id, cfg['workers'], task_dir, env_src, root, be, ver, limits=Limits(**cfg['limits']),
                      stub_verifier=stub, memory=cfg['memory'], cpu=cfg['cpu'], scheduling=cfg['scheduling'],
                      effort=cfg['effort'], auditor_effort=cfg['auditor_effort'],
                      worker_effort=cfg['worker_effort'], model=cfg['model'], wait_timeout=int(cfg['wait_timeout']),
                      **dependencies)
    sb.cancelled = lambda: episode.stop_signal or episode.remaining() <= 0 or episode.terminal is not None
    return episode


def resolve_run(runs, name):
    if publication.valid_name(name) and (Path(runs) / name).is_dir():
        return (Path(runs) / name).resolve()
    return Path(name).resolve()


def fresh_name(runs, label):
    stem = re.sub('[^a-z0-9]+', '-', label.lower())[:64].strip('-')
    if not publication.valid_name(stem):
        stem = 'result'
    name = stem
    index = 1
    while os.path.lexists(Path(runs, name)):
        index += 1
        name = f'{stem}-{index}'
    return name


def run_one(cfg, a) -> int:
    if a.id is None:
        if a.cmd in ('resume', 'revise'):
            label = Path(a.run_dir).name + ('-revised' if a.cmd == 'revise' else '')
        elif a.source:
            label = a.target[0] if len(a.target) == 1 else Path(a.source).stem
        else:
            label = Path(a.task).resolve().name
        a.id = fresh_name(cfg['runs_root'], label)
    if not publication.valid_name(a.id):
        raise ValueError('Choose a name starting with a letter or digit. The name cache is reserved.')
    root = Path(cfg['runs_root'], a.id)
    if os.path.lexists(root):
        raise ValueError(f'Run already exists: {root}')
    root.parent.mkdir(parents=True, exist_ok=True)
    if config.project_for_runs(root.parent) is not None:
        try:
            with (root.parent / '.gitignore').open('x') as ignore:
                ignore.write('*\n')
        except FileExistsError:
            pass
    Path(cfg['scratch_root']).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cfg['scratch_root'], prefix='run-') as scratch:
        if a.source:
            a.task = snapshot.prepare_task(Path(scratch) / 'input', a.source, a.target, pdf=a.pdf)
        elif not Path(a.task, 'targets.json').is_file():
            raise ValueError(f'Missing targets.json in {a.task}')
        environment.ensure_project(cfg)
        ep = make_episode(dict(cfg, scratch_root=scratch), a.task, a.id)
        ep.accept_cfg = cfg if a.accept else None
        ep.resume_options = dict(config.resume_settings(cfg), accept=a.accept)
        if a.cmd in ('resume', 'revise'):
            ep.resume_from = Path(a.run_dir).resolve()
            if a.cmd == 'revise':
                ep.revise_feedback = a.feedback
            else:
                ep.proof_guidance = a.feedback
        snapshot.preview(ep.task_dir)
        print(f'Run: {ep.root}', flush=True)
        estimate = cfg['scheduling']['cold_start_mib'] + cfg['scheduling']['worker_mib']
        if cfg['statlean'] and ep.admission and ep.admission.budget is not None and ep.admission.budget < estimate:
            print('A full StatLean import may exceed this budget. The Formalizer can still run.', file=sys.stderr)
        r = ep.run()
    print(json.dumps({**{k: r[k] for k in ('episode', 'terminal', 'elapsed_s', 'audits', 'violations')},
                      'mode': r[WORKFLOW_DETAILS]['mode']}), flush=True)
    for row in r.get('targets', []):
        print(row['id'], row['status'], *row.get('counterexamples', []))
    if r.get('acceptance'):
        print(json.dumps(r['acceptance']))
    exported = r[WORKFLOW_DETAILS].get('report_file')
    if exported:
        print('Report:', Path(ep.root) / exported, flush=True)
    elif r['terminal'] in ('delivered', 'partial'):
        print(f'Report export failed. See {ep.root}/events.jsonl.', file=sys.stderr)
        if (Path(ep.root) / report.record_path(r)).is_file():
            import shlex
            print('Render again with ' + shlex.join(['python3', '-m', 'workflow.cli', 'report',
                  str(ep.root), '--format', cfg['report_format']]), file=sys.stderr)
    if r['terminal'] != 'delivered':
        if r['terminal'] in ('partial', 'timeout', 'interrupted', 'incomplete'):
            import shlex
            runner = os.path.join(AGENT, 'skills', 'statformalizer', 'run.py')
            print('Continue in a fresh run with ' + shlex.join(['python3', runner, 'resume', str(ep.root), '--accept']))
        if r.get('review_reason'):
            print(r['review_reason'], file=sys.stderr)
        return 1
    return 0 if exported else 1


def dry_run(cfg, a) -> int:
    """Exercise the real host gates using one mock declaration per target."""
    targets = snapshot.targets(a.task)['targets']
    snapshot.preview(a.task)
    names = {t['id']: f'Formal.dry{i}' for i, t in enumerate(targets)}
    records = {tid: {'book': 'dry run', 'hypotheses': [], 'clauses': [
        {'decl': name, 'clause': 'True', 'classification': 'Source', 'evidence': 'dry run'}]}
        for tid, name in names.items()}

    def formalizer(s):
        s.write('Task/mapping.json', json.dumps({tid: [name] for tid, name in names.items()}))
        s.write(fidelity.PATH, json.dumps(records))
        for command in ('audit', 'finish'):
            s.wf(command)
            while not any(m['kind'] == command + '_result' for m in s.read_inbox()):
                if not s.sleep(0.05):
                    return

    def auditor(s):
        items = [{'name': n, 'verdict': 'ok', 'classification': 'Source', 'book_ref': 'dry run',
                  'book_text': 'True'} for n in names.values()]
        s.write('.audit/report.json', json.dumps({'verdict': 'PASS', 'findings': [], 'items': items,
                                                  'reviewed_targets': list(names)}))

    class DryRunVerifier:
        def check(self, live, stage):
            items = [{'name': n, 'role': 'main', 'module': 'Formal', 'line': 1, 'source': '', 'type': 'True'}
                     for n in names.values()]
            return {'stage': stage, 'passed': True, 'problems': [], 'build': {'first_errors': [], 'sorry_warnings': 0},
                    'build_rc': 0, 'facts': {n: {'binders': []} for n in names.values()},
                    'mapping': read_json(os.path.join(live, 'Task', 'mapping.json')), **fidelity.snapshot(live),
                    'surface': {'hash': 'dry-run', 'items': items}, 'texts': {}}

    with tempfile.TemporaryDirectory(prefix='lw-dry-') as d:
        be = FakeBackend(os.path.join(d, 'sessions'), {'formalizer': formalizer, 'auditor': auditor})
        env_src = os.path.join(d, 'template')
        os.makedirs(env_src)
        for name in PINNED:
            Path(env_src, name).touch()
        dependencies = dict(online=_online(cfg), lean_lsp=lean_mcp.launcher(cfg),
                            report_format=cfg['report_format'], report_template=cfg['report_template'])
        ep = Episode('dry', cfg['workers'], a.task, env_src, os.path.join(d, 'run'), be, DryRunVerifier(),
                     limits=Limits.defaults(wall_s=60, poll_s=0.05, finish_grace_s=2), **dependencies)
        r = ep.run()
        print('Simulation only. No Lean or model calls. Target coverage has not been checked.')
        print('Targets:', len(targets), ', '.join(names))
        print('terminal:', r['terminal'], 'audits:', r['audits'])
        if a.verbose:
            print(be.sessions[0].spec.prompt)
    return 0 if r['terminal'] == 'delivered' and report.is_verified(r) else 1


def verify_saved(cfg, root, result):
    from .review.acceptance import accept_episode
    if result.get('terminal') != 'delivered':
        raise ValueError('verify requires a delivered run.')
    fidelity.require_current(result[WORKFLOW_DETAILS].get('frozen_fingerprint'))
    report.invalidate(root, result)
    reviews = snapshot.approvals(root, result)
    task = root / 'input'
    files = snapshot.working_files(root)
    with tempfile.TemporaryDirectory(dir=root) as project:
        snapshot.reconstruct(task, files, project)
        candidate = dict(result, project_hash=snapshot.full_hash(task, files))
        evidence = accept_episode(cfg, root, task, result=candidate, project_dir=project, reviews=reviews)
    summary = result['acceptance'] = evidence['summary']
    print(json.dumps(summary))
    atomic_json(root / 'result.json', result)
    if not summary['mechanical_pass']:
        return 1
    snapshot.verify_reviews(root, result['approvals'])
    if snapshot.working_files(root) != files:
        raise ValueError('The project changed during verification. Retry with a stable copy.')
    result['project_hash'] = summary['project_hash']
    result['checkpoint'] = history.commit_verified(root, files)
    state = read_json(root / 'resume.json', unique=True)
    state['checkpoint'] = result['checkpoint']
    atomic_json(root / 'resume.json', state)
    report.publish(root, result, evidence['check'], cfg['report_format'], cfg['report_template'], reviews)
    atomic_json(root / 'result.json', result)
    print('Report:', root / result[WORKFLOW_DETAILS]['report_file'])
    return 0


def export_saved(a):
    cfg = config.load_config(a.config or config.DEFAULT_CONFIG, {'report_format': a.report_format})
    runs = Path(cfg['runs_root'])
    output = Path(a.output or cfg['export_root'])
    if a.all:
        roots = []
        for path in sorted(runs.glob('*')):
            if path.is_symlink() or not (path / 'result.json').is_file():
                continue
            result = read_json(path / 'result.json', unique=True)
            if result['terminal'] != 'delivered':
                continue
            if not report.is_verified(result):
                print(f'Skipping {path.name} without a current verified report.', file=sys.stderr)
                continue
            roots.append(path)
        if not roots:
            raise ValueError(f'No verified deliveries in {runs}.')
    else:
        root = resolve_run(runs, a.run_dir)
        project = config.project_for_runs(root.parent)
        if not a.output and not a.config and project is not None:
            output = Path(config.expand(config.DEFAULTS['export_root'], project=project))
        roots = [root]
    for root in roots:
        dest = publication.export(root, output, blueprint=a.include_blueprint, evidence=a.include_evidence,
                                  fmt=cfg['report_format'], template=cfg['report_template'])
        print('Exported:', dest)
    return 0


def show(cfg) -> int:
    print(json.dumps(cfg, indent=1))
    return 0


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    add_config_args(common)
    ap = argparse.ArgumentParser(prog='python3 -m workflow.cli' if sys.argv[0].endswith('cli.py') else None)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('config', parents=[common], help='print the resolved configuration')
    sub.add_parser('doctor', parents=[common], help='check the machine without a model request')
    sub.add_parser('init', parents=[common], help='prepare the Lean project and dependencies')
    for name, help_text in [('dry-run', 'simulate without Lean or model calls'), ('run', 'formalize a task')]:
        p = sub.add_parser(name, parents=[common], help=help_text)
        if name == 'dry-run':
            p.add_argument('--verbose', action='store_true', help='print the simulated Formalizer prompt')
        source = p.add_mutually_exclusive_group(required=True)
        source.add_argument('--task', help='prepared task directory')
        source.add_argument('--source', help='local PDF, text, Markdown or TeX file')
        p.add_argument('--pdf', help='rendered PDF to check against a TeX source')
        p.add_argument('--target', action='append', help='result label or description, repeat for several results')
    resume = sub.add_parser('resume', parents=[common], help='continue a checkpoint in a new run')
    revise = sub.add_parser('revise', parents=[common], help='reopen a checkpoint for a fresh source audit')
    for cmd in (resume, revise):
        cmd.add_argument('run_dir', metavar='NAME_OR_PATH')
    resume.add_argument('--feedback', action='append', help='proof strategy suggestion, repeat as needed')
    revise.add_argument('--feedback', action='append', required=True,
                        help='question about the formalization, repeat once per issue')
    for cmd in (p, resume, revise):
        cmd.add_argument('--id', help='fresh run name (generated if omitted)')
        cmd.add_argument('--accept', action='store_true', help='repeat Lean verification before recording the delivery')
    p = sub.add_parser('export', help='copy verified Lean projects and readers into formalizations/')
    selection = p.add_mutually_exclusive_group(required=True)
    selection.add_argument('run_dir', metavar='NAME_OR_PATH', nargs='?')
    selection.add_argument('--all', action='store_true', help='export all runs with a current verified report')
    p.add_argument('--include-blueprint', action='store_true', help='include the proof plan and correspondence')
    p.add_argument('--include-evidence', action='store_true', help='include the blueprint, source and audit records')
    p.add_argument('--output', metavar='DIR', help='parent directory for exported projects')
    p.add_argument('--report-format', choices=report.FORMATS)
    p.add_argument('--config')
    p = sub.add_parser('verify', help='recheck a saved delivery or an export with evidence')
    p.add_argument('run_dir', metavar='NAME_OR_PATH')
    p.add_argument('--config')
    p.add_argument('--report-format', choices=report.FORMATS)
    p.add_argument('--report-template', metavar='FILE')
    p = sub.add_parser('report', help='render a saved report offline')
    p.add_argument('run_dir', metavar='NAME_OR_PATH')
    p.add_argument('--format', choices=report.FORMATS, default='html')
    p.add_argument('--template', metavar='FILE', help='custom HTML reader template')
    a = ap.parse_args(argv)
    if a.cmd in ('resume', 'revise') and any(not s.strip() for s in a.feedback or ()):
        ap.error('--feedback cannot be empty')
    if a.cmd in ('run', 'dry-run') and bool(a.source) != bool(a.target):
        ap.error('use --source with one or more --target arguments, or --task alone')
    if a.cmd in ('run', 'dry-run') and a.pdf and not a.source:
        ap.error('use --pdf with --source FILE.tex')
    try:
        if a.cmd == 'export':
            return export_saved(a)
        if a.cmd in ('verify', 'resume', 'revise', 'report'):
            runs = config.load_config(getattr(a, 'config', None) or config.DEFAULT_CONFIG)['runs_root']
            root = resolve_run(runs, a.run_dir)
            if a.cmd == 'report':
                print(report.export(root, a.format, a.template))
                return 0
            a.run_dir = str(root)
            portable = a.cmd == 'verify' and (root / 'lean').is_dir() and not (root / 'result.json').exists()
            record = 'resume.json' if a.cmd in ('resume', 'revise') else 'result.json'
            if portable:
                record = 'evidence/verification.json'
                if not (root / record).is_file():
                    raise ValueError('Re-export with --include-evidence or use lake build in lean/.')
            state = read_json(root / record, unique=True)
            saved_libs = state['libraries']
            pin = saved_libs.get('statlean') or 'off'
            versions = dict(statlean=pin)
            if pin == 'off' and saved_libs.get('mathlib'):
                versions['mathlib_only'] = {k: saved_libs[k] for k in ('lean_toolchain', 'mathlib')}
            if a.cmd == 'verify':
                cfg = load_config(a.config or config.DEFAULT_CONFIG, dict(versions,
                                  report_format=a.report_format, report_template=a.report_template))
                if portable:
                    summary = publication.verify(cfg, root, state)
                    print(json.dumps(summary))
                    return 0 if summary['mechanical_pass'] else 1
                return verify_saved(cfg, root, state)
            if a.statlean and a.statlean != pin:
                raise ValueError(f'{a.cmd} uses the original StatLean revision.')
            saved = state.get('options', {})
            a.accept = a.accept or saved.get('accept', False)
            a.statlean, a.task, a.source = pin, str(root / 'input'), None
            if snapshot.source_hash(a.task) != state['source_hash']:
                raise ValueError('Saved task or source changed.')
            options = dict(overrides(a), **versions)
            cfg = load_config(a.config, options) if a.config else config.resolve(config.resume_settings(saved), options)
            cfg['runs_root'] = str(root.parent)
            return run_one(cfg, a)
        cfg = load_config(a.config or config.DEFAULT_CONFIG, overrides(a))
        if a.cmd == 'init':
            environment.initialize(cfg)
            info = inspect_environment(cfg)
            print(f"Ready: {project(cfg)}\nStatLean: {info['statlean'] or 'disabled'}\nMathlib: {info['mathlib']}")
            return 0
        if a.cmd == 'dry-run' and a.source:
            with tempfile.TemporaryDirectory() as d:
                a.task = snapshot.prepare_task(d, a.source, a.target, pdf=a.pdf)
                return dry_run(cfg, a)
        return {'config': lambda: show(cfg), 'doctor': lambda: environment.doctor(cfg), 'dry-run': lambda: dry_run(cfg, a),
                'run': lambda: run_one(cfg, a)}[a.cmd]()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        ap.error(str(exc))


if __name__ == '__main__':
    sys.exit(main())
