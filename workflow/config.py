"""Resolve backend defaults, a JSON template and command-line overrides."""
from __future__ import annotations

import copy
import math
import os
from pathlib import Path
import re

from . import AGENT
from .common import read_json
from .lean import libraries
from .review import report
from .sessions import resources

DEFAULT_CONFIG = os.path.join(AGENT, 'configs', 'default.json')
BACKENDS = ('codex', 'claude')
DEFAULTS = read_json(DEFAULT_CONFIG, unique=True)
DEFAULTS['scheduling'] = read_json(os.path.join(AGENT, 'configs', 'scheduling.json'), unique=True)

_VAR = re.compile(r'\$(?:\{(\w+)\}|(\w+))')


def local_cache() -> str:
    base = os.environ.get('XDG_CACHE_HOME') or '~/.cache'
    path = os.environ.get('STATLEAN_CACHE') or os.path.join(base, 'statlean-agent')
    return os.path.abspath(os.path.expanduser(path))


def expand(value, project=None):
    """$NAME and ${NAME} in every string of a config, through dicts and lists; an unset variable is an error."""
    if isinstance(value, str):
        def sub(m):
            name = m.group(1) or m.group(2)
            if name == 'LW_ROOT':
                return str(project) if project is not None else os.environ.get('LW_ROOT') or os.getcwd()
            if name not in os.environ:
                raise SystemExit(f'config names ${name}, which is not set')
            return os.environ[name]
        return _VAR.sub(sub, value)
    if isinstance(value, dict):
        return {k: expand(v, project) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v, project) for v in value]
    return value


def project_for_runs(runs: Path) -> Path | None:
    """Locate the project for a run path passed from another directory."""
    pattern = Path(DEFAULTS['runs_root'])
    if len(pattern.parts) < 2 or pattern.parts[0] != '${LW_ROOT}':
        return None
    for name in reversed(pattern.parts[1:]):
        if name != runs.name or name == '..':
            return None
        runs = runs.parent
    return runs


def resume_settings(cfg: dict) -> dict:
    """Carry session settings across runs without reusing paths or a previous deadline."""
    keys = ('backend', 'model', 'effort', 'auditor_effort', 'worker_effort', 'workers', 'memory', 'cpu',
            'scheduling', 'wait_timeout', 'lean_lsp', 'lean_lsp_version', 'report_format', 'stoogle_fallback')
    settings = {k: cfg[k] for k in keys if k in cfg}
    search = cfg.get('search', cfg)
    if not isinstance(search, dict):
        raise ValueError('Invalid saved search settings')
    settings['search'] = {k: search[k] for k in DEFAULTS['search'] if k in search}
    limits = cfg.get('limits', {})
    if not isinstance(limits, dict):
        raise ValueError('Invalid saved limits')
    settings['limits'] = {k: v for k, v in limits.items() if k != 'wall_s'}
    return settings


def _merge(base: dict, top: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in top.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def _backend(options: dict, fallback: str) -> str:
    if 'backend' in options or not options.get('model'):
        return options.get('backend', fallback)
    return 'claude' if str(options['model']).startswith('claude-') else 'codex'


def resolve(raw: dict, over: dict = None) -> dict:
    if not isinstance(raw, dict):
        raise SystemExit('config: expected an object')
    base = DEFAULTS
    unknown = set(raw) - set(base)
    if unknown:
        raise SystemExit(f'config: unknown keys {sorted(unknown)}')
    cfg = _merge(base, raw)
    over = {k: v for k, v in (over or {}).items() if v is not None}
    for key in ('model', 'effort', 'auditor_effort', 'workers', 'memory', 'cpu', 'lean_lsp',
                'report_format', 'report_template', 'statlean', 'mathlib_only'):
        if key in over:
            cfg[key] = over[key]
    session_keys = ('model', 'effort', 'auditor_effort', 'worker_effort')
    if any(not isinstance(cfg[key], str) for key in session_keys):
        raise SystemExit('config: model and effort settings must be strings')
    source = _backend(raw, base['backend'])
    cfg['backend'] = _backend(over, source)
    if cfg['backend'] not in BACKENDS:
        raise SystemExit('config: backend must be codex or claude')
    # Model and effort defaults belong to the configured backend.
    if cfg['backend'] != base['backend']:
        for key in session_keys:
            if key not in raw and key not in over:
                cfg[key] = ''
    if source != cfg['backend'] and 'model' not in over:
        cfg['model'] = base['model'] if cfg['backend'] == base['backend'] else ''
    if over.get('statlean') == 'off':
        cfg['statlean'] = None
    if type(cfg['lean_lsp']) is not bool:
        raise SystemExit('config: lean_lsp takes true or false')
    if cfg['workers'] != 'auto' and (type(cfg['workers']) is not int or cfg['workers'] < 0):
        raise SystemExit('config: workers must be auto or a nonnegative integer')
    policy = cfg['scheduling']
    if not isinstance(policy, dict):
        raise SystemExit('config: expected a scheduling object')
    for name in ('memory', 'cpu'):
        # Older checkpoints stored percentages inside the scheduling policy.
        key = name + '_percent'
        if key in policy:
            percent = policy.pop(key)
            if type(percent) is not int or not 1 <= percent <= 100:
                raise SystemExit(f'config: invalid scheduling.{key}')
            if name not in over and raw.get(name, 'auto') == 'auto':
                cfg[name] = f'{percent}%'
        if cfg[name] == 'auto':
            cfg[name] = base[name]
    try:
        resources.memory_mib(cfg['memory'])
        resources.percent(cfg['cpu'], 'cpu')
    except ValueError as exc:
        raise SystemExit(f'config: {exc}') from exc
    if policy.keys() != base['scheduling'].keys():
        raise SystemExit('config: invalid scheduling settings')
    for key, value in policy.items():
        if type(value) is not int or value < 1 or (key.endswith('_percent') and value > 100):
            raise SystemExit(f'config: invalid scheduling.{key}')
    if policy['resume_cpu_percent'] >= policy['pause_cpu_percent']:
        raise SystemExit('config: resume_cpu_percent must be below pause_cpu_percent')
    if not isinstance(cfg['limits'], dict) or set(cfg['limits']) != set(base['limits']):
        raise SystemExit('config: invalid limits')
    if 'wall_s' in over:
        cfg['limits']['wall_s'] = over['wall_s']
    for key, value in cfg['limits'].items():
        if key in ('wall_s', 'worker_timeout_s', 'auditor_timeout_s') and value is None:
            continue
        if key == 'poll_s':
            valid = type(value) in (int, float) and math.isfinite(value) and value > 0
        else:
            minimum = 0 if key in ('quick_exit_s', 'queue_min', 'finish_grace_s', 'worker_min_remaining_s') else 1
            valid = type(value) is int and value >= minimum
        if not valid:
            raise SystemExit(f'config: invalid limits.{key}')
    if type(cfg['wait_timeout']) is not int or cfg['wait_timeout'] <= 0:
        raise SystemExit('config: wait_timeout must be a positive integer')
    if not isinstance(cfg['lean_lsp_version'], str) or not re.fullmatch(r'\d+\.\d+\.\d+', cfg['lean_lsp_version']):
        raise SystemExit('config: expected a lean_lsp_version like X.Y.Z')
    cfg = expand(cfg)
    cfg['cache_root'] = local_cache()
    if cfg['report_format'] not in report.FORMATS:
        raise SystemExit('config: report_format takes html or md')
    template = cfg['report_template']
    if template is not None and (not isinstance(template, str) or not template.strip()):
        raise SystemExit('config: report_template must be an HTML template path or null')
    if cfg['report_format'] == 'md':
        if 'report_template' in over:
            raise SystemExit('--report-template requires HTML output')
        cfg['report_template'] = None
    elif template:
        try:
            report.template_text(template)
        except (OSError, ValueError) as e:
            raise SystemExit(f'config: report_template: {e}') from e
    standalone = cfg['mathlib_only']
    if (not isinstance(standalone, dict) or standalone.keys() != base['mathlib_only'].keys()
            or not libraries.valid_toolchain(standalone['lean_toolchain'])
            or not isinstance(standalone['mathlib'], str) or not re.fullmatch('[0-9a-f]{40}', standalone['mathlib'])):
        raise SystemExit('config: mathlib_only requires a Lean toolchain and a full Mathlib commit')
    pin = cfg['statlean']
    if pin is None:
        cfg['lean_env'] = 'mathlib-' + standalone['mathlib'][:8]
    elif pin == 'latest':
        cfg['lean_env'] = None  # The host pins HEAD once per run.
    else:
        if not isinstance(pin, str) or not re.fullmatch('[0-9a-f]{8,40}', pin):
            raise SystemExit('config: statlean takes latest, a Git commit (8 to 40 lowercase hex digits) or null')
        cfg['lean_env'] = 'statlean-' + pin[:8]
    fallback = cfg['stoogle_fallback']
    if fallback is not None and (not isinstance(fallback, str) or not re.fullmatch('[0-9a-f]{40}', fallback)):
        raise SystemExit('config: stoogle_fallback takes a full StatLean commit or null')
    if pin != base['statlean'] and 'stoogle_fallback' not in raw:
        cfg['stoogle_fallback'] = None
    search = cfg['search']
    if not isinstance(search, dict) or set(search) != set(base['search']):
        raise SystemExit('config: search takes ' + ', '.join(base['search']))
    for name in search:
        if name in over:
            search[name] = over[name]
    # CLI flags and older saved configurations use the string forms.
    if search['stoogle'] in ('auto', 'off'):
        search['stoogle'] = search['stoogle'] == 'auto'
    elif type(search['stoogle']) is not bool and search['stoogle'] != 'required':
        raise SystemExit('config: search.stoogle takes true, false or "required"')
    if search['stoogle_device'] not in ('auto', 'cpu'):
        raise SystemExit('config: search.stoogle_device takes auto or cpu')
    for name in ('loogle', 'leanexplore'):
        if type(search[name]) is not bool:
            raise SystemExit(f'config: search.{name} takes true or false')
    return cfg


def load_config(path: str, over: dict = None) -> dict:
    return resolve({} if path == DEFAULT_CONFIG else read_json(path, unique=True), over)
