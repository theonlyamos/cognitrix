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
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BASE = 'http://127.0.0.1:8000'


NOTICES_TITLE = b'Third-party notices for the Cognitrix web UI'


def fetch(path: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(BASE + path, timeout=10) as r:  # noqa: S310
            return r.status, r.headers.get('content-type', ''), r.read()
    except urllib.error.HTTPError as e:
        return e.code, '', b''


def port_in_use() -> bool:
    with socket.socket() as s:
        return s.connect_ex(('127.0.0.1', 8000)) == 0


def main() -> int:
    exe = sys.argv[1] if len(sys.argv) > 1 else 'cognitrix'
    if port_in_use():
        print('Port 8000 is already in use; stop whatever is listening there first', file=sys.stderr)
        return 1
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
                status, _, index = fetch('/')
                break
            except OSError:
                time.sleep(1)
        problems = []
        if status != 200 or b'<!doctype html>' not in index.lower():
            problems.append(f'/ returned {status}')
        else:
            asset = re.search(rb'/assets/[^"\']+\.js', index)
            if not asset:
                problems.append('index.html names no /assets/ script')
            else:
                code, kind, body = fetch(asset.group().decode())
                print(f'{asset.group().decode()} {code} {kind} {len(body)} bytes')
                if code != 200 or 'javascript' not in kind or body.lstrip().lower().startswith(b'<!doctype'):
                    problems.append(f'{asset.group().decode()} did not return the script ({code} {kind})')
            code, _, body = fetch('/settings')
            print(f'/settings {code} {len(body)} bytes')
            if code != 200 or body != index:
                problems.append(f'/settings did not return the app page ({code})')
            code, _, body = fetch('/THIRD_PARTY_NOTICES.txt')
            print(f'/THIRD_PARTY_NOTICES.txt {code} {len(body)} bytes')
            if code != 200 or not body.startswith(NOTICES_TITLE):
                problems.append(f'/THIRD_PARTY_NOTICES.txt did not return the notices ({code})')
        if proc.poll() is not None:
            # Whatever answered, it wasn't the server this check started.
            problems.append(f'cognitrix --ui web exited with {proc.returncode}')
        elif 'Open http://localhost:8000' not in log.read_text(errors='replace'):
            problems.append('cognitrix --ui web did not say where to finish setting up')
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
