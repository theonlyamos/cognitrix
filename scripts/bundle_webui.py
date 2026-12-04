"""Copy the built web UI into the Python package before `python -m build`.

pip/uv installs serve the UI from cognitrix/webui (see
cognitrix.config._frontend_build_dir). That folder is gitignored and filled
here from frontend/dist, which `pnpm run build` makes.

    cd frontend && pnpm install --frozen-lockfile && pnpm run build && cd ..
    python scripts/bundle_webui.py
    python -m build
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'frontend' / 'dist'
TARGET = ROOT / 'cognitrix' / 'webui'


def bundle(source: Path = SOURCE, target: Path = TARGET) -> int:
    if not (source / 'index.html').is_file():
        print(f'{source} has no index.html; build the frontend first', file=sys.stderr)
        return 1
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    files = [p for p in target.rglob('*') if p.is_file()]
    size = sum(p.stat().st_size for p in files)
    print(f'Copied {len(files)} files ({size / 1_048_576:.1f} MB) to {target}')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--clean', action='store_true', help='Remove cognitrix/webui instead')
    args = parser.parse_args()
    if args.clean:
        shutil.rmtree(TARGET, ignore_errors=True)
        return 0
    return bundle()


if __name__ == '__main__':
    sys.exit(main())
