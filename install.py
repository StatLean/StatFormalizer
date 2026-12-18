"""Link the StatFormalizer skill in this folder to Codex CLI or Claude Code."""
import argparse
import os
from pathlib import Path
import shutil

SKILL = Path(__file__).resolve().parent / 'skills/statformalizer'
LEGACY_SKILL = SKILL.with_name('statlean')
HOMES = {'codex': ('CODEX_HOME', '.codex'), 'claude': ('CLAUDE_CONFIG_DIR', '.claude')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('provider', choices=[*HOMES, 'both'], nargs='?',
                        help='defaults to all supported agents found on PATH (codex, claude)')
    parser.add_argument('--uninstall', action='store_true', help='remove links to this checkout')
    args = parser.parse_args()
    providers = [p for p in HOMES if args.provider in (p, 'both') or
                 (not args.provider and (args.uninstall or shutil.which(p)))]
    if not providers:
        parser.error('Specify codex or claude, or install one of the CLIs.')
    links = []
    removals = []
    for provider in providers:
        key, default = HOMES[provider]
        home = Path(os.environ.get(key) or Path.home() / default).expanduser()
        link = home / 'skills' / SKILL.name
        # The previous installer wrote absolute links. After a checkout upgrade
        # these can be dangling, so compare the stored target directly.
        legacy = link.with_name(LEGACY_SKILL.name)
        if legacy.is_symlink() and os.readlink(legacy) == str(LEGACY_SKILL):
            removals.append((legacy, str(LEGACY_SKILL)))
        if link.is_symlink() and link.resolve() == SKILL:
            if args.uninstall:
                removals.append((link, os.readlink(link)))
        elif not args.uninstall:
            if link.is_symlink() or link.exists():
                parser.error(f'{link} already exists. Choose another skill directory or move it first.')
            links.append(link)
    for link in links:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(SKILL, target_is_directory=True)
        print(f'Linked {link} -> {SKILL}')
    for link, target in removals:
        if link.is_symlink() and os.readlink(link) == target:
            link.unlink()
            print(f'Removed {link}')
    if not links and not removals:
        print('No links to change.')


if __name__ == '__main__':
    main()
