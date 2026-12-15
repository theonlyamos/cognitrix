"""Sending the app's files and big answers quickly (cognitrix/api/delivery.py)."""
import gzip

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from cognitrix.api import delivery
from cognitrix.api.fast_json import json_response

BIG = {'agents': [{'name': f'Agent {i}', 'tools': ['Search'] * 40} for i in range(60)]}


@pytest.fixture
def app(tmp_path):
    (tmp_path / 'assets').mkdir()
    (tmp_path / 'assets' / 'index-abc123.js').write_text('console.log("hello");\n' * 400, encoding='utf-8')
    (tmp_path / 'assets' / 'photo-abc123.png').write_bytes(b'\x89PNG' + bytes(4000))
    app = FastAPI()
    app.mount('/assets', StaticFiles(directory=tmp_path / 'assets'), name='assets')

    @app.get('/big')
    async def big():
        return json_response(BIG)

    @app.get('/small')
    async def small():
        return {'ok': True}

    @app.get('/stream')
    async def stream():
        async def parts():
            for i in range(50):
                yield f'line {i} of a reply being written\n' * 5
        return StreamingResponse(parts(), media_type='text/plain')

    @app.post('/big')
    async def post_big():
        return PlainTextResponse('x' * 5000)

    app.add_middleware(delivery.FastDelivery)
    return app


def _client(app, host):
    return TestClient(app, client=(host, 50000))


def test_a_browser_elsewhere_gets_text_compressed(app):
    there = _client(app, '203.0.113.7')
    answer = there.get('/big', headers={'Accept-Encoding': 'gzip'})
    assert answer.headers['content-encoding'] == 'gzip' and 'Accept-Encoding' in answer.headers['vary']
    assert answer.json() == BIG, 'the browser reads the same answer'
    assert int(answer.headers['content-length']) < len(answer.content) / 3

    script = there.get('/assets/index-abc123.js', headers={'Accept-Encoding': 'gzip'})
    assert script.headers['content-encoding'] == 'gzip' and script.text.startswith('console.log')
    again = there.get('/assets/index-abc123.js', headers={'Accept-Encoding': 'gzip'})
    assert again.content == script.content and any(key[0] == '/assets/index-abc123.js' for key in delivery._kept)


def test_what_is_left_as_it_is(app):
    there = _client(app, '203.0.113.7')
    assert 'content-encoding' not in there.get('/small', headers={'Accept-Encoding': 'gzip'}).headers, 'too small'
    assert 'content-encoding' not in there.get('/big', headers={'Accept-Encoding': 'identity'}).headers
    assert 'content-encoding' not in there.get('/assets/photo-abc123.png', headers={'Accept-Encoding': 'gzip'}).headers
    assert 'content-encoding' not in there.post('/big', headers={'Accept-Encoding': 'gzip'}).headers
    stream = there.get('/stream', headers={'Accept-Encoding': 'gzip'})
    assert 'content-encoding' not in stream.headers and stream.text.count('line 49') == 5, 'streams pass through'
    part = there.get('/assets/index-abc123.js', headers={'Accept-Encoding': 'gzip', 'Range': 'bytes=0-99'})
    assert part.status_code == 206 and 'content-encoding' not in part.headers and len(part.content) == 100

    here = _client(app, '127.0.0.1')
    assert 'content-encoding' not in here.get('/big', headers={'Accept-Encoding': 'gzip'}).headers, 'same computer'
    proxied = here.get('/big', headers={'Accept-Encoding': 'gzip', 'X-Forwarded-For': '203.0.113.7'})
    assert proxied.headers['content-encoding'] == 'gzip', 'a proxy on this computer passing a request on'


def test_fingerprinted_files_are_kept_by_the_browser(app):
    for host in ('127.0.0.1', '203.0.113.7'):
        client = _client(app, host)
        assert client.get('/assets/index-abc123.js').headers['cache-control'] == 'public, max-age=31536000, immutable'
        assert 'cache-control' not in client.get('/assets/missing.js').headers
        assert 'cache-control' not in client.get('/small').headers


def test_json_response_matches_the_usual_answer():
    from datetime import datetime
    from enum import Enum

    from fastapi.encoders import jsonable_encoder

    class Kind(str, Enum):
        A = 'a'

    data = {'when': datetime(2026, 1, 2, 3, 4, 5), 'kind': Kind.A, 'text': 'héllo', 'n': [1, 2.5, None, True]}
    assert json_response(data).body.decode('utf-8') == (
        '{"when":"2026-01-02T03:04:05","kind":"a","text":"héllo","n":[1,2.5,null,true]}'
    )
    import json
    assert json.loads(json_response({1: 'x'}).body) == {'1': 'x'}, 'as the usual answer writes a number key'
    assert json.loads(json_response({Kind.A: 'enum key'}).body) == jsonable_encoder({Kind.A: 'enum key'})
    assert gzip.decompress(gzip.compress(b'x')) == b'x'
