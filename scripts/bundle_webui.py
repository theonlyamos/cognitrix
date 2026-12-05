"""Copy the built web UI into the Python package before `python -m build`.

pip/uv installs serve the UI from cognitrix/webui (see
cognitrix.config._frontend_build_dir). That folder is gitignored and filled
here from frontend/dist, which `pnpm run build` makes:

    cd frontend && pnpm install --frozen-lockfile && pnpm run build && cd ..
    python scripts/bundle_webui.py
    python -m build
    python scripts/bundle_webui.py --check-dist dist

Next to the UI it writes THIRD_PARTY_NOTICES.txt (the copied fonts' and the
npm packages' licenses) and BUILD_STAMP.json (a hash of the UI files), so a
stale copy is caught: --check compares cognitrix/webui with frontend/dist, and
--check-dist compares the built wheel and sdist with frontend/dist.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / 'frontend'
SOURCE = FRONTEND / 'dist'
TARGET = ROOT / 'cognitrix' / 'webui'
ASSET_NOTICES = FRONTEND / 'THIRD_PARTY_ASSETS.txt'
NOTICES = 'THIRD_PARTY_NOTICES.txt'
STAMP = 'BUILD_STAMP.json'
GENERATED = {NOTICES, STAMP}
LICENSE_PREFIXES = ('LICENSE', 'LICENCE', 'COPYING', 'NOTICE')

MIT_TEXT = """Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


def ui_files(folder: Path) -> dict[str, bytes]:
    """The UI's files by relative path, leaving out what this script writes."""
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob('*'))
        if p.is_file() and p.relative_to(folder).as_posix() not in GENERATED
    }


def digest(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b'\0' + hashlib.sha256(files[name]).digest())
    return h.hexdigest()


def _person(author) -> str:
    if isinstance(author, dict):
        return author.get('name', '')
    return str(author or '')


def npm_notices() -> str:
    """License texts of the npm packages the UI depends on in production."""
    out = subprocess.run(
        ['pnpm', 'licenses', 'list', '--prod', '--json'], cwd=FRONTEND,
        capture_output=True, text=True, check=True, shell=sys.platform == 'win32',
    ).stdout
    packages = []
    for license_name, entries in json.loads(out).items():
        for entry in entries:
            for version, path in zip(entry['versions'], entry['paths'], strict=False):
                packages.append((entry['name'], version, license_name, entry, Path(path)))
    parts = []
    for name, version, license_name, entry, path in sorted(packages, key=lambda p: (p[0], p[1])):
        head = f'{name} {version}\nLicense: {license_name}'
        if entry.get('homepage'):
            head += f"\nHomepage: {entry['homepage']}"
        texts = [
            f.read_text(encoding='utf-8', errors='replace').strip()
            for f in sorted(path.iterdir())
            if f.is_file() and f.name.upper().startswith(LICENSE_PREFIXES)
        ] if path.is_dir() else []
        if not texts and license_name == 'MIT':
            texts = [f'MIT License\n\nCopyright (c) {_person(entry.get("author")) or name + " authors"}\n\n{MIT_TEXT}'.strip()]
        if not texts:
            raise SystemExit(f'No license text found for {name} {version} ({license_name}) in {path}')
        parts.append(head + '\n\n' + '\n\n'.join(texts))
    return ('\n\n' + '-' * 70 + '\n').join(parts)


def notices() -> str:
    return (
        'Third-party notices for the Cognitrix web UI\n'
        '============================================\n\n'
        + ASSET_NOTICES.read_text(encoding='utf-8').strip()
        + '\n\n\nnpm packages\n============\n\n'
        + npm_notices()
        + '\n'
    )


def write_extras(folder: Path, files: dict[str, bytes]) -> None:
    """Write THIRD_PARTY_NOTICES.txt and BUILD_STAMP.json into a built UI."""
    (folder / NOTICES).write_text(notices(), encoding='utf-8')
    (folder / STAMP).write_text(json.dumps({'sha256': digest(files), 'files': len(files)}, indent=2) + '\n')


def bundle(source: Path = SOURCE, target: Path = TARGET) -> int:
    if not (source / 'index.html').is_file():
        print(f'{source} has no index.html; build the frontend first', file=sys.stderr)
        return 1
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    files = ui_files(target)
    write_extras(target, files)
    size = sum(len(b) for b in files.values())
    print(f'Copied {len(files)} files ({size / 1_048_576:.1f} MB) to {target}, with {NOTICES} and {STAMP}')
    return 0


def check(target: Path = TARGET, source: Path = SOURCE) -> list[str]:
    """Problems with cognitrix/webui: missing, stale or without notices."""
    if not (target / 'index.html').is_file():
        return [f'{target} has no index.html: run scripts/bundle_webui.py']
    problems = []
    files = ui_files(target)
    try:
        stamp = json.loads((target / STAMP).read_text())
    except (OSError, ValueError):
        stamp = {}
    if stamp.get('sha256') != digest(files):
        problems.append(f'{target} does not match its {STAMP}: run scripts/bundle_webui.py again')
    if (source / 'index.html').is_file() and digest(ui_files(source)) != digest(files):
        problems.append(f'{target} is older than {source}: run scripts/bundle_webui.py again')
    if not (target / NOTICES).is_file():
        problems.append(f'{target} has no {NOTICES}')
    return problems


def _archive_ui(names_and_bytes: dict[str, bytes], marker: str) -> dict[str, bytes]:
    out = {}
    for name, data in names_and_bytes.items():
        if marker in name:
            out[name.split(marker, 1)[1]] = data
    return out


def check_dist(dist: Path, source: Path = SOURCE) -> list[str]:
    """Problems with the built wheel and sdist: UI missing, stale or without notices."""
    expected = digest(ui_files(source))
    problems = []
    archives = sorted(dist.glob('*.whl')) + sorted(dist.glob('*.tar.gz'))
    if not archives:
        return [f'No wheel or sdist in {dist}']
    for archive in archives:
        if archive.suffix == '.whl':
            with zipfile.ZipFile(archive) as z:
                members = {n: z.read(n) for n in z.namelist() if not n.endswith('/')}
        else:
            with tarfile.open(archive) as t:
                members = {m.name: t.extractfile(m).read() for m in t.getmembers() if m.isfile()}
        ui = _archive_ui(members, 'cognitrix/webui/')
        found = {k: v for k, v in ui.items() if k not in GENERATED}
        if 'index.html' not in found:
            problems.append(f'{archive.name} has no web UI')
            continue
        if digest(found) != expected:
            problems.append(f'{archive.name} carries a web UI that differs from {source}')
        if NOTICES not in ui:
            problems.append(f'{archive.name} has no {NOTICES}')
        else:
            print(f'{archive.name}: {len(found)} UI files match {source}, notices included')
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--clean', action='store_true', help='Remove cognitrix/webui')
    group.add_argument('--check', action='store_true', help='Check cognitrix/webui matches frontend/dist')
    group.add_argument('--check-dist', metavar='DIR', type=Path, help='Check the wheel and sdist in DIR')
    group.add_argument('--notices-into', metavar='DIR', type=Path,
                       help='Only write the notices and stamp into a built UI folder (the desktop build)')
    args = parser.parse_args()
    if args.clean:
        shutil.rmtree(TARGET, ignore_errors=True)
        return 0
    if args.notices_into:
        write_extras(args.notices_into, ui_files(args.notices_into))
        return 0
    if args.check or args.check_dist:
        problems = check() if args.check else check_dist(args.check_dist)
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0
    return bundle()


if __name__ == '__main__':
    sys.exit(main())
