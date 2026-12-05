"""Start an installed `cognitrix --ui web` the way a new user would and load the UI.

    python scripts/check_installed_webui.py PATH/TO/cognitrix

Runs it with an empty home folder and no provider keys, then requests the
home page, one /assets/ file, an app route and the third-party notices from
http://127.0.0.1:8000. Exits 1 if the server doesn't start or any request fails.
Used by python-publish.yml on the installed wheel.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BASE = 'http://127.0.0.1:8000'


def fetch(path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(BASE + path, timeout=10) as r:  # noqa: S310
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b''


def main() -> int:
    exe = sys.argv[1] if len(sys.argv) > 1 else 'cognitrix'
    home = Path(tempfile.mkdtemp(prefix='cognitrix-home-'))
    # A new user: no data folder, no provider keys in the environment.
    env = {k: v for k, v in os.environ.items()
           if not k.endswith(('_API_KEY', '_TOKEN')) and not k.startswith('COGNITRIX_')}
    env.update(HOME=str(home), USERPROFILE=str(home))
    log = home / 'server.log'
    with open(log, 'wb') as out:
        proc = subprocess.Popen([exe, '--ui', 'web'], cwd=home, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        status, index = 0, b''
        for _ in range(120):
            if proc.poll() is not None:
                break
            try:
                status, index = fetch('/')
                break
            except OSError:
                time.sleep(1)
        problems = []
        if status != 200 or b'<!doctype html>' not in index.lower():
            problems.append(f'/ returned {status}')
        else:
            asset = re.search(rb'/assets/[^"\']+\.js', index)
            paths = [asset.group().decode()] if asset else []
            if not asset:
                problems.append('index.html names no /assets/ script')
            for path in [*paths, '/settings', '/THIRD_PARTY_NOTICES.txt']:
                code, body = fetch(path)
                print(f'{path} {code} {len(body)} bytes')
                if code != 200 or not body:
                    problems.append(f'{path} returned {code}')
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            print(log.read_text(errors='replace')[-4000:], file=sys.stderr)
            return 1
        print('The installed web UI loads with no account and no provider key')
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == '__main__':
    sys.exit(main())
