"""Copy the built web UI into the Python package before `python -m build`.

pip/uv installs serve the UI from cognitrix/webui (see
cognitrix.config._frontend_build_dir). That folder is gitignored and filled
here from frontend/dist, which `pnpm run build` makes:

    cd frontend && pnpm install --frozen-lockfile && pnpm run build && cd ..
    python scripts/bundle_webui.py
    python -m build
    python scripts/bundle_webui.py --check-dist dist

Next to the UI it writes THIRD_PARTY_NOTICES.txt (the copied fonts' licenses,
and those of every npm package the build bundled, listed by vite.config.ts,
with copyright notices found inside bundled files) and BUILD_STAMP.json (a hash of the UI files), so a
stale copy is caught: --check compares cognitrix/webui with frontend/dist, and
--check-dist compares the built wheel and sdist with frontend/dist.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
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
NOTICES_TITLE = 'Third-party notices for the Cognitrix web UI'
STAMP = 'BUILD_STAMP.json'
# Spot checks that the notices cover the fonts, the npm packages and notices
# kept inside individual files (noVNC's DES code).
REQUIRED_NOTICES = ('SIL OPEN FONT LICENSE', 'lucide-react', 'axios', 'Jef Poskanzer')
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


LICENSE_TEMPLATES = {
    'MIT': 'MIT License\n\nCopyright (c) {holder}\n\n' + MIT_TEXT,
    'MIT-0': 'MIT No Attribution\n\nCopyright (c) {holder}\n\n' + MIT_TEXT.replace(
        'The above copyright notice and this permission notice shall be included in all\n'
        'copies or substantial portions of the Software.\n\n', ''),
    'ISC': (
        'ISC License\n\nCopyright (c) {holder}\n\n'
        'Permission to use, copy, modify, and/or distribute this software for any\n'
        'purpose with or without fee is hereby granted, provided that the above\n'
        'copyright notice and this permission notice appear in all copies.\n\n'
        'THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES\n'
        'WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF\n'
        'MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR\n'
        'ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES\n'
        'WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN\n'
        'ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF\n'
        'OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.\n'),
    '0BSD': (
        'BSD Zero Clause License\n\nCopyright (c) {holder}\n\n'
        'Permission to use, copy, modify, and/or distribute this software for any\n'
        'purpose with or without fee is hereby granted.\n\n'
        'THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES\n'
        'WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF\n'
        'MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR\n'
        'ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES\n'
        'WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN\n'
        'ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF\n'
        'OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.\n'),
}
_BSD_DISCLAIMER = (
    'THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"\n'
    'AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE\n'
    'IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE\n'
    'DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE\n'
    'FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL\n'
    'DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR\n'
    'SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER\n'
    'CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,\n'
    'OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE\n'
    'OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.\n')
_BSD_2 = (
    'Copyright (c) {holder}\n\n'
    'Redistribution and use in source and binary forms, with or without\n'
    'modification, are permitted provided that the following conditions are met:\n\n'
    '1. Redistributions of source code must retain the above copyright notice, this\n'
    '   list of conditions and the following disclaimer.\n\n'
    '2. Redistributions in binary form must reproduce the above copyright notice,\n'
    '   this list of conditions and the following disclaimer in the documentation\n'
    '   and/or other materials provided with the distribution.\n')
LICENSE_TEMPLATES['BSD-2-Clause'] = 'BSD 2-Clause License\n\n' + _BSD_2 + '\n' + _BSD_DISCLAIMER
LICENSE_TEMPLATES['BSD-3-Clause'] = (
    'BSD 3-Clause License\n\n' + _BSD_2
    + '\n3. Neither the name of the copyright holder nor the names of its\n'
    '   contributors may be used to endorse or promote products derived from\n'
    '   this software without specific prior written permission.\n\n' + _BSD_DISCLAIMER)

BUNDLED_MODULES = FRONTEND / 'node_modules' / '.cognitrix' / 'bundled-modules.json'
_COMMENT = re.compile(r'/\*.*?\*/', re.S)


def _person(author) -> str:
    if isinstance(author, dict):
        return author.get('name', '')
    return str(author or '')


def _license_name(meta: dict) -> str:
    value = meta.get('license') or meta.get('licenses') or ''
    if isinstance(value, list):
        value = ' OR '.join(str(v.get('type', v) if isinstance(v, dict) else v) for v in value)
    if isinstance(value, dict):
        value = value.get('type', '')
    return str(value).strip() or 'UNKNOWN'


def _package_root(file: Path) -> Path | None:
    """The nearest folder above a bundled file whose package.json has a name."""
    for folder in file.parents:
        if folder.name == 'node_modules':
            return None
        meta = folder / 'package.json'
        if meta.is_file():
            try:
                if json.loads(meta.read_text(encoding='utf-8')).get('name'):
                    return folder
            except ValueError:
                continue
    return None


def _file_notices(files: list[Path], known: str) -> list[str]:
    """Copyright comments inside bundled files that the package's license files don't carry."""
    found: list[str] = []
    for file in files:
        try:
            text = file.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        for comment in _COMMENT.findall(text):
            if 'copyright' not in comment.lower():
                continue
            lines = [re.sub(r'^\s*\*? ?', '', line).rstrip() for line in comment[2:-2].splitlines()]
            body = '\n'.join(lines).strip()
            first = next((line for line in lines if 'copyright' in line.lower()), '').strip()
            if body and first not in known and body not in found:
                found.append(f'{file.name}:\n{body}')
    return found


def npm_notices() -> str:
    """License texts of every npm package the last `pnpm run build` bundled.

    The build lists the node_modules files it bundled (vite.config.ts
    bundledModules), so packages imported from devDependencies count too, and
    copyright notices inside individual bundled files are kept.
    """
    try:
        files = [Path(p) for p in json.loads(BUNDLED_MODULES.read_text(encoding='utf-8'))]
    except (OSError, ValueError) as error:
        raise NoticesUnavailable(f'{BUNDLED_MODULES} is missing; run `pnpm run build` in frontend/ ({error})') from None
    packages: dict[Path, list[Path]] = {}
    for file in files:
        root = _package_root(file)
        if root is not None:
            packages.setdefault(root, []).append(file)
    entries = []
    for root, bundled in packages.items():
        meta = json.loads((root / 'package.json').read_text(encoding='utf-8'))
        entries.append((meta['name'], str(meta.get('version', '')), root, meta, bundled))
    parts = []
    seen = set()
    for name, version, root, meta, bundled in sorted(entries, key=lambda e: (e[0], e[1])):
        if (name, version) in seen:
            continue
        seen.add((name, version))
        license_name = _license_name(meta)
        head = f'{name} {version}\nLicense: {license_name}'
        if meta.get('homepage'):
            head += f"\nHomepage: {meta['homepage']}"
        texts = [
            f.read_text(encoding='utf-8', errors='replace').strip()
            for f in sorted(root.iterdir())
            if f.is_file() and f.name.upper().startswith(LICENSE_PREFIXES)
        ]
        if not texts:
            holder = _person(meta.get('author')) or f'{name} authors'
            template = LICENSE_TEMPLATES.get(license_name.strip('()').split(' OR ')[0].strip())
            if template:
                texts = [template.format(holder=holder).strip()]
            else:
                print(f'warning: {name} {version} ({license_name}) ships no license file; '
                      'only its name and license are listed', file=sys.stderr)
                texts = [f'The package ships no license file. See its homepage or npm page for the {license_name} terms.']
        extra = _file_notices(bundled, '\n'.join(texts))
        if extra:
            texts.append('Notices in individual bundled files:\n\n' + '\n\n'.join(extra))
        parts.append(head + '\n\n' + '\n\n'.join(texts))
    return ('\n\n' + '-' * 70 + '\n').join(parts)


class NoticesUnavailable(RuntimeError):
    pass


def notices() -> str:
    return (
        NOTICES_TITLE + '\n'
        '============================================\n\n'
        + ASSET_NOTICES.read_text(encoding='utf-8').strip()
        + '\n\n\nnpm packages\n============\n\n'
        + npm_notices()
        + '\n'
    )


def write_extras(folder: Path, files: dict[str, bytes], *, reuse: bool = False) -> bool:
    """Write THIRD_PARTY_NOTICES.txt and BUILD_STAMP.json into a built UI.

    reuse: when this machine can't list what the build bundled (a UI built
    elsewhere), keep notices already written for these exact files instead of
    failing. Returns False when there are no notices.
    """
    stamp = {'sha256': digest(files), 'files': len(files)}
    try:
        text = notices()
    except NoticesUnavailable as error:
        if not reuse:
            raise
        try:
            kept = json.loads((folder / STAMP).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            kept = {}
        if (folder / NOTICES).is_file() and kept.get('sha256') == stamp['sha256']:
            print(f'Reusing the {NOTICES} written for this build', file=sys.stderr)
            return True
        print(f'warning: no {NOTICES}: {error}', file=sys.stderr)
        return False
    (folder / NOTICES).write_text(text, encoding='utf-8')
    (folder / STAMP).write_text(json.dumps(stamp, indent=2) + '\n', encoding='utf-8')
    return True


def bundle(source: Path = SOURCE, target: Path = TARGET) -> int:
    if not (source / 'index.html').is_file():
        print(f'{source} has no index.html; build the frontend first', file=sys.stderr)
        return 1
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    files = ui_files(target)
    try:
        write_extras(target, files)
    except NoticesUnavailable as error:
        print(error, file=sys.stderr)
        return 1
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
        stamp = json.loads((target / STAMP).read_text(encoding='utf-8'))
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
    wheels, sdists = sorted(dist.glob('*.whl')), sorted(dist.glob('*.tar.gz'))
    if not wheels:
        problems.append(f'No wheel in {dist}')
    if not sdists:
        problems.append(f'No sdist in {dist}')
    archives = wheels + sdists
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
        text = ui.get(NOTICES, b'')
        if not text.startswith(NOTICES_TITLE.encode()):
            problems.append(f'{archive.name} has no {NOTICES}')
        elif missing := [m for m in REQUIRED_NOTICES if m.encode() not in text]:
            problems.append(f'{archive.name}: {NOTICES} lacks {", ".join(missing)}')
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
        write_extras(args.notices_into, ui_files(args.notices_into), reuse=True)
        return 0
    if args.check or args.check_dist:
        problems = check() if args.check else check_dist(args.check_dist)
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0
    return bundle()


if __name__ == '__main__':
    sys.exit(main())
