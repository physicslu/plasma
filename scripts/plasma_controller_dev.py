#!/usr/bin/env python3
"""Prepare a data-only dependency cache or install a Controller candidate offline."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile

# The trusted operator CLI uses its own interpreter (normally Python 3.10).
# Resolve dependencies for the explicitly selected candidate Python instead.
if sys.version_info < (3, 12):
    os.execv("/opt/plasma/python/3.12.13/bin/python3",
             ["/opt/plasma/python/3.12.13/bin/python3", *sys.argv])
import tomllib

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = Path('software/python/pyproject.toml')
LOCK = Path('software/web/package-lock.json')
PACKAGE = Path('software/web/package.json')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inputs(root):
    return {str(p): digest(root / p) for p in (PYPROJECT, LOCK, PACKAGE)}


def abi():
    return {'python': sys.version.split()[0], 'soabi': sysconfig.get_config_var('SOABI'),
            'platform': sysconfig.get_platform(),
            'node': subprocess.check_output(['node', '--version'], text=True).strip(),
            'npm': subprocess.check_output(['npm', '--version'], text=True).strip()}


def run(args, **kwargs):
    print('+', ' '.join(map(str, args)), flush=True)
    subprocess.run(list(map(str, args)), check=True, **kwargs)


def prepare(root, cache, seed_npm=None):
    """Run only on the reviewed nonroot host: treat project files as data."""
    data = tomllib.loads((root / PYPROJECT).read_text())
    requirements = (data['build-system']['requires'] + data['project']['dependencies'] +
                    data['project']['optional-dependencies']['dev'])
    cache.mkdir(parents=True, exist_ok=True)
    wheels = cache / 'wheels'
    wheels.mkdir(exist_ok=True)
    if seed_npm and not (cache / 'npm/_cacache').exists():
        (cache / 'npm').mkdir(exist_ok=True)
        shutil.copytree(seed_npm / '_cacache', cache / 'npm/_cacache')
    (cache / 'manifest.json').unlink(missing_ok=True)
    # Download wheels only; never build or import candidate or dependency code.
    with tempfile.TemporaryDirectory() as tmp:
        env = {'PATH': os.environ['PATH'], 'HOME': tmp, 'PIP_CONFIG_FILE': os.devnull,
               'PIP_DISABLE_PIP_VERSION_CHECK': '1'}
        run([sys.executable, '-m', 'pip', 'download', '--only-binary=:all:',
             '--dest', wheels, *requirements], env=env)
        web = Path(tmp) / 'web'
        web.mkdir()
        for p in (PACKAGE, LOCK):
            shutil.copyfile(root / p, web / p.name)
        run(['npm', 'ci', '--ignore-scripts', '--no-audit', '--no-fund',
             '--cache', cache / 'npm', '--registry=https://registry.npmjs.org/'], cwd=web, env=env)
    manifest = {'inputs': inputs(root), 'abi': abi(),
                'wheels': {p.name: digest(p) for p in sorted(wheels.glob('*.whl'))}}
    (cache / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')


def setup(root, cache):
    manifest = json.loads((cache / 'manifest.json').read_text())
    if manifest['inputs'] != inputs(root) or manifest['abi'] != abi():
        raise ValueError('cache input digest or Python ABI mismatch; prepare matching cache')
    wheels = cache / 'wheels'
    if {p.name for p in wheels.glob('*.whl')} != set(manifest['wheels']):
        raise ValueError('wheel inventory mismatch')
    for name, expected in manifest['wheels'].items():
        if Path(name).name != name or digest(wheels / name) != expected:
            raise ValueError('wheel integrity mismatch: ' + name)
    venv = root / 'software/python/.venv'
    if venv.exists() or venv.is_symlink():
        raise ValueError('candidate venv already exists; remove it before clean setup')
    run([sys.executable, '-m', 'venv', venv])
    python = venv / 'bin/python'
    env = dict(os.environ, PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX='1',
               PIP_DISABLE_PIP_VERSION_CHECK='1')
    build = tomllib.loads((root / PYPROJECT).read_text())['build-system']['requires']
    run([python, '-m', 'pip', 'install', '--no-index', '--find-links', wheels, *build], env=env)
    run([python, '-m', 'pip', 'install', '--no-index', '--find-links', wheels,
         '--no-build-isolation', str(root / 'software/python') + '[dev]'], env=env)
    run([python, '-m', 'pip', 'check'], env=env)
    # npm may update cache metadata: work on a private candidate-local copy.
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        npm_cache = Path(tmp) / 'npm'
        shutil.copytree(cache / 'npm', npm_cache)
        run(['npm', 'ci', '--offline', '--no-audit', '--no-fund', '--cache', npm_cache],
            cwd=root / 'software/web')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'setup'))
    parser.add_argument('--cache', required=True, type=Path)
    parser.add_argument('--seed-npm-cache', type=Path, help='optional existing npm cache for prepare')
    args = parser.parse_args()
    try:
        if args.action == 'prepare':
            prepare(ROOT, args.cache.expanduser().resolve(), args.seed_npm_cache)
        else:
            if args.seed_npm_cache:
                raise ValueError('--seed-npm-cache is only valid for prepare')
            setup(ROOT, args.cache.expanduser().resolve())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print('controller development setup failed:', exc, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
