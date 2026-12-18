"""Pin, prepare and verify the Lake project and its dependencies."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from urllib.request import urlopen

from ..common import read_json

PINNED = ('lakefile.toml', 'lean-toolchain', 'lake-manifest.json')
STATLEAN_URL = 'https://github.com/StatLean/Stat-Lean.git'


def latest_commit() -> str:
    """Resolve the official default branch once, before starting any sessions."""
    try:
        result = subprocess.run(['git', 'ls-remote', '--exit-code', STATLEAN_URL, 'HEAD'],
                                env=dict(os.environ, GIT_TERMINAL_PROMPT='0'),
                                text=True, capture_output=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError('Cannot reach StatLean on GitHub. For offline use, specify an installed '
                         'commit with --statlean COMMIT or pass --no-statlean.') from e
    match = re.fullmatch(r'([0-9a-f]{40})\s+HEAD', result.stdout.strip())
    if not match:
        raise ValueError('GitHub did not return a single StatLean HEAD commit')
    return match[1]


def valid_toolchain(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[\w.-]+/[\w.-]+:[\w.+-]+', value))


def toolchain_name(src: Path) -> str:
    tc = (src / 'lean-toolchain').read_text().strip()
    if not valid_toolchain(tc):
        raise ValueError(f'Invalid Lean toolchain in {src}/lean-toolchain')
    return tc


def locked_packages(data, manifest):
    """Index a Lake lockfile by its unique Git package names."""
    packages = data.get('packages') if isinstance(data, dict) else None
    if not isinstance(packages, list) or any(not isinstance(p, dict) for p in packages):
        raise ValueError(f'Invalid package list in {manifest}')
    locked = {}
    for row in packages:
        name, rev = row.get('name'), row.get('rev')
        if (not isinstance(name, str) or not re.fullmatch(r'[\w.-]+', name) or name in ('.', '..')
                or row.get('type', 'git') != 'git'):
            raise ValueError(f'Invalid Git package in {manifest}')
        if name in locked or not isinstance(rev, str) or not re.fullmatch('[0-9a-f]{40}', rev):
            raise ValueError(f'{manifest} must pin exactly one {name} commit')
        locked[name] = row
    return locked


def project_files(toolchain, mathlib, statlean=None):
    """Initial files for the Formal library."""
    deps = [('mathlib', 'https://github.com/leanprover-community/mathlib4', mathlib)]
    if statlean:
        deps.insert(0, ('StatLean', STATLEAN_URL, statlean))
    lakefile = 'name = "formal"\ndefaultTargets = ["Formal"]\n'
    for name, url, rev in deps:
        lakefile += f'\n[[require]]\nname = "{name}"\ngit = "{url}"\nrev = "{rev}"\n'
    return {
        'lean-toolchain': toolchain + '\n',
        'lakefile.toml': lakefile + '\n[[lean_lib]]\nname = "Formal"\n',
        'Formal.lean': 'import Formal.Basic\n',
        'Formal/Basic.lean': 'import Mathlib\n' + ('import StatLean\n' if statlean else ''),
    }


def write_project(src, toolchain, mathlib, statlean=None):
    (src / 'Formal').mkdir(parents=True)
    for path, text in project_files(toolchain, mathlib, statlean).items():
        (src / path).write_text(text)


def official_pins(sha):
    def read(path):
        url = f'https://raw.githubusercontent.com/StatLean/Stat-Lean/{sha}/{path}'
        limit = 1024 if path == 'lean-toolchain' else 1024 * 1024
        with urlopen(url, timeout=15) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f'{path} exceeds {limit} bytes at {sha}')
        return data.decode('utf-8')

    tc = read('lean-toolchain').strip()
    if not valid_toolchain(tc):
        raise ValueError(f'Invalid Lean toolchain at {sha}: {tc!r}')
    manifest = json.loads(read('lake-manifest.json'))
    packages = locked_packages(manifest, f'StatLean {sha}')
    return tc, mathlib_revision(packages)


def _packages(src):
    manifest = Path(src, 'lake-manifest.json')
    return locked_packages(read_json(manifest, unique=True), manifest)


def mathlib_revision(packages):
    if 'mathlib' not in packages:
        raise ValueError('The Lake manifest must pin mathlib.')
    return packages['mathlib']['rev']


def _git(package, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    result = subprocess.run(['git', '-C', str(package), *args], env=env,
                            text=True, errors='replace', capture_output=True)
    if result.returncode:
        raise ValueError(f'Cannot inspect {package}: {result.stderr.strip()}')
    return result.stdout


def _check_package(package: Path, rev: str) -> None:
    if not (package / '.git').exists():
        raise ValueError(f'Missing Git checkout for {package}')
    if _git(package, 'rev-parse', '--verify', 'HEAD').strip() != rev:
        raise ValueError(f'{package.name} checkout does not match the Lake manifest ({rev})')
    changes = _git(package, 'status', '--porcelain=v1', '-z', '--untracked-files=no',
                   '--ignore-submodules=none')
    # Include ignored source files. Lake's own generated files live in .lake.
    extra = _git(package, 'ls-files', '--others', '-z', '--', '*.lean', '*.olean',
                 'lakefile.toml', 'lean-toolchain', 'lake-manifest.json', ':(exclude).lake')
    if changes or extra:
        first = (changes or extra).split('\0', 1)[0]
        raise ValueError(f'{package.name} has local changes ({first}). Use a clean dependency checkout.')
    module = {'mathlib': 'Mathlib', 'StatLean': 'StatLean'}.get(package.name)
    if module and not (package / '.lake/build/lib/lean' / (module + '.olean')).is_file():
        raise ValueError(f'{package.name} has no compiled {module}.olean')


def check_packages(src: Path) -> dict:
    """Check every package in the Lake lockfile, including transitive dependencies."""
    packages = _packages(src)
    for name, row in packages.items():
        _check_package(Path(src, '.lake/packages', name), row['rev'])
    return packages


def checkout_packages(src: Path, dest: Path) -> None:
    """Give acceptance its own source trees at the locked revisions. Reuse Lake build artifacts."""
    dest.mkdir(parents=True)
    for name, row in _packages(src).items():
        package, target = src / '.lake/packages' / name, dest / name
        _git(dest, 'clone', '--quiet', '--shared', '--no-checkout', str(package), name)
        _git(target, 'checkout', '--quiet', '--detach', row['rev'])
        _git(target, 'remote', 'set-url', 'origin', row['url'])
        build = package / '.lake/build'
        if build.is_dir():
            (target / '.lake').mkdir(exist_ok=True)
            (target / '.lake/build').symlink_to(build.resolve(), target_is_directory=True)


def project(cfg):
    return Path(cfg['cache_root'], 'lean-envs', cfg['lean_env'], 'src').resolve()


def inspect_environment(cfg: dict) -> dict:
    """Use the installed project and StatLean's own lockfile as the version authority."""
    src = project(cfg)
    requested = cfg.get('statlean')
    if not (src / 'lake-manifest.json').is_file():
        raise ValueError('Run python3 -m workflow.cli init to prepare the local project')
    tc = toolchain_name(src)
    packages = check_packages(src)
    mathlib, statlean = mathlib_revision(packages), packages.get('StatLean', {}).get('rev')
    if requested and (not statlean or not statlean.startswith(requested)):
        raise ValueError(f'Requested StatLean {requested}, found {statlean or "no StatLean"} in {src}')
    if bool(requested) != bool(statlean):
        raise ValueError('The local environment does not match the requested libraries')
    if not statlean and cfg['mathlib_only'] != dict(lean_toolchain=tc, mathlib=mathlib):
        raise ValueError('The local Lean and Mathlib versions differ from mathlib_only.')
    if not (src / '.lake/build/lib/lean/Formal.olean').is_file():
        raise ValueError(f'Incomplete local build in {src}')
    if statlean:
        dep = src / '.lake/packages/StatLean'
        required_tc, required_mathlib = toolchain_name(dep), mathlib_revision(_packages(dep))
        if required_tc != tc:
            raise ValueError(f'StatLean requires {required_tc}, found {tc}')
        if required_mathlib != mathlib:
            raise ValueError(f'StatLean requires Mathlib {required_mathlib}, found {mathlib}')
    return dict(lean_toolchain=tc, mathlib=mathlib, statlean=statlean)
