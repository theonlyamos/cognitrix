"""Sending the app's files and big answers quickly (cognitrix/api/delivery.py)."""
import gzip

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from cognitrix.api import delivery
from cognitrix.api.fast_json import json_response

BIG = {'agents': [{'name': f'Agent {i}', 'tools': ['Search'] * 40} for i in range(60)]}


@pytest.fixture(autouse=True)
def _fresh_kept(monkeypatch):
    """Each test starts with no compressed copies kept."""
    monkeypatch.setattr(delivery, '_kept', type(delivery._kept)())
    monkeypatch.setattr(delivery, '_kept_bytes', 0)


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

    @app.get('/private')
    async def private():
        return PlainTextResponse('secret ' * 500, headers={'Cache-Control': 'No-Store'})

    @app.get('/as-is')
    async def as_is():
        return PlainTextResponse('keep me ' * 500, headers={'Cache-Control': 'public, no-transform'})

    @app.get('/a/{name}/')
    async def hosted_page(name: str):
        return HTMLResponse('<p>hosted</p>' * 500)

    @app.get('/a/{name}/data.json')
    async def hosted_data(name: str):
        return json_response(BIG)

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


def _raw(headers, body=b'', status=200):
    """A bare app answering every request with these headers and body, wrapped in FastDelivery."""
    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': status, 'headers': list(headers)})
        await send({'type': 'http.response.body', 'body': body})
    return delivery.FastDelivery(app)


async def _call(app, path='/x', headers=(), method='GET', client=('203.0.113.7', 5000), extensions=None):
    sent = []

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(message):
        sent.append(message)

    scope = {'type': 'http', 'method': method, 'path': path, 'headers': list(headers), 'client': client}
    if extensions is not None:
        scope['extensions'] = extensions
    await app(scope, receive, send)
    return sent


def _all(message, name):
    return [v for k, v in message['headers'] if k.lower() == name]


TEXT = b'{"x": "' + b'hello ' * 1000 + b'"}'
JSON_HEADERS = [(b'content-type', b'application/json'), (b'content-length', str(len(TEXT)).encode())]
GZIP = [(b'accept-encoding', b'gzip')]


def test_keeping_a_copy_twice_counts_its_bytes_once():
    delivery._keep(('/assets/a.js', b'"1"'), b'x' * 100)
    delivery._keep(('/assets/a.js', b'"1"'), b'y' * 100)
    assert delivery._kept_bytes == 100 and len(delivery._kept) == 1


def test_kept_copies_go_least_recently_used_first(monkeypatch):
    monkeypatch.setattr(delivery, '_KEPT_MAX_BYTES', 400)
    for name in ('a', 'b', 'c'):
        delivery._keep((name, b''), b'x' * 100)
    assert delivery._kept_copy(('a', b'')) is not None, 'a is asked for again'
    delivery._keep(('d', b''), b'x' * 100)
    delivery._keep(('e', b''), b'x' * 100)
    assert [key[0] for key in delivery._kept] == ['c', 'a', 'd', 'e']
    assert delivery._kept_bytes == 400


async def test_what_does_not_shrink_is_not_kept():
    import os

    noise = os.urandom(4000)
    app = _raw([(b'content-type', b'text/plain'), (b'content-length', b'4000'), (b'etag', b'"n"')], noise)
    sent = await _call(app, '/assets/noise.txt', GZIP)
    assert sent[1]['body'] == noise and not _all(sent[0], b'content-encoding')
    assert delivery._kept == {} and delivery._kept_bytes == 0


async def test_a_compressed_answer_has_a_weak_etag():
    headers = [*JSON_HEADERS, (b'etag', b'"strong"')]
    sent = await _call(_raw(headers, TEXT), '/assets/data.json', GZIP)
    assert _all(sent[0], b'content-encoding') == [b'gzip'] and _all(sent[0], b'etag') == [b'W/"strong"']
    assert ('/assets/data.json', b'"strong"') in delivery._kept, 'kept by the real etag'
    again = await _call(_raw(headers, TEXT), '/assets/data.json', GZIP)
    assert _all(again[0], b'etag') == [b'W/"strong"'] and again[1]['body'] == sent[1]['body']
    weak = await _call(_raw([*JSON_HEADERS, (b'etag', b'W/"w"')], TEXT), '/x', GZIP)
    assert _all(weak[0], b'etag') == [b'W/"w"']
    plain = await _call(_raw(headers, TEXT), '/assets/data.json', client=('127.0.0.1', 5000))
    assert _all(plain[0], b'etag') == [b'"strong"'], 'sent as it is, the tag stays strong'


def test_the_weak_tag_still_gets_not_modified_and_a_range_is_never_compressed(app):
    there = _client(app, '203.0.113.7')
    whole = there.get('/assets/index-abc123.js')
    packed = there.get('/assets/index-abc123.js', headers={'Accept-Encoding': 'gzip'})
    again = there.get('/assets/index-abc123.js',
                      headers={'Accept-Encoding': 'gzip', 'If-None-Match': packed.headers['etag']})
    assert again.status_code == 304
    assert again.headers['cache-control'] == 'public, max-age=31536000, immutable', 'a 304 keeps the rule'
    assert 'Accept-Encoding' in again.headers['vary']
    part = there.get('/assets/index-abc123.js', headers={
        'Accept-Encoding': 'gzip', 'Range': 'bytes=0-9', 'If-Range': packed.headers['etag']})
    assert 'content-encoding' not in part.headers and part.content == whole.content[:len(part.content)]


async def test_every_vary_is_merged_and_star_is_left_alone():
    app = _raw([*JSON_HEADERS, (b'vary', b'Origin'), (b'vary', b'Cookie')], TEXT)
    sent = await _call(app, '/x', GZIP)
    assert _all(sent[0], b'vary') == [b'Origin, Cookie, Accept-Encoding']

    app = _raw([*JSON_HEADERS, (b'vary', b'*')], TEXT)
    sent = await _call(app, '/x', GZIP)
    assert _all(sent[0], b'vary') == [b'*'] and _all(sent[0], b'content-encoding') == [b'gzip']

    app = _raw([*JSON_HEADERS, (b'vary', b'Origin'), (b'vary', b'accept-encoding')], TEXT)
    sent = await _call(app, '/x', GZIP)
    assert _all(sent[0], b'vary') == [b'Origin', b'accept-encoding']


async def test_public_text_says_it_varies_even_when_sent_as_it_is():
    headers = [*JSON_HEADERS, (b'cache-control', b'public, max-age=60')]
    here = await _call(_raw(headers, TEXT), '/x', GZIP, client=('127.0.0.1', 5000))
    assert not _all(here[0], b'content-encoding') and _all(here[0], b'vary') == [b'Accept-Encoding']
    plain = await _call(_raw(headers, TEXT), '/x', [(b'accept-encoding', b'identity')])
    assert _all(plain[0], b'vary') == [b'Accept-Encoding']
    picture = await _call(_raw([(b'content-type', b'image/png'), (b'content-length', b'3')], b'png'),
                          '/assets/p.png', GZIP)
    assert not _all(picture[0], b'vary')


async def test_gzip_with_weight_zero_is_refused():
    for value in (b'gzip;q=0', b'gzip; q=0.0, identity', b'br, GZIP ; Q=0'):
        sent = await _call(_raw(JSON_HEADERS, TEXT), '/x', [(b'accept-encoding', value)])
        assert not _all(sent[0], b'content-encoding'), value
    for headers in ([(b'accept-encoding', b'br'), (b'accept-encoding', b'gzip;q=0.5')],
                    [(b'accept-encoding', b'x-gzip')], [(b'accept-encoding', b'deflate, gzip')]):
        sent = await _call(_raw(JSON_HEADERS, TEXT), '/x', headers)
        assert _all(sent[0], b'content-encoding') == [b'gzip'], headers
    assert not delivery._accepts_gzip([(b'accept-encoding', b'gzipped')])


def test_no_store_and_no_transform_are_sent_as_they_are(app):
    there = _client(app, '203.0.113.7')
    private = there.get('/private', headers={'Accept-Encoding': 'gzip'})
    assert 'content-encoding' not in private.headers and private.text.startswith('secret')
    as_is = there.get('/as-is', headers={'Accept-Encoding': 'gzip'})
    assert 'content-encoding' not in as_is.headers and 'vary' not in as_is.headers


def test_hosted_app_pages_are_not_compressed_but_their_data_is(app):
    there = _client(app, '203.0.113.7')
    page = there.get('/a/demo/', headers={'Accept-Encoding': 'gzip'})
    assert page.status_code == 200 and 'content-encoding' not in page.headers
    data = there.get('/a/demo/data.json', headers={'Accept-Encoding': 'gzip'})
    assert data.headers['content-encoding'] == 'gzip'


async def test_a_page_under_assets_is_never_kept_for_a_year():
    page = b'<html>app</html>' * 200
    sent = await _call(_raw([(b'content-type', b'text/html; charset=utf-8'),
                             (b'content-length', str(len(page)).encode())], page), '/assets/missing.js', GZIP)
    assert not _all(sent[0], b'cache-control')
    sent = await _call(_raw([(b'etag', b'"i"')], status=304), '/assets/', client=('127.0.0.1', 5000))
    assert not _all(sent[0], b'cache-control'), 'a folder index page'


def test_head_and_not_modified_get_the_cache_rule(app):
    client = _client(app, '127.0.0.1')
    head = client.head('/assets/index-abc123.js')
    assert head.headers['cache-control'] == 'public, max-age=31536000, immutable' and head.content == b''
    there = _client(app, '203.0.113.7')
    head = there.head('/assets/index-abc123.js', headers={'Accept-Encoding': 'gzip'})
    assert 'content-encoding' not in head.headers and head.headers['cache-control'].startswith('public')
    etag = client.get('/assets/index-abc123.js').headers['etag']
    same = client.get('/assets/index-abc123.js', headers={'If-None-Match': etag})
    assert same.status_code == 304 and same.headers['cache-control'] == 'public, max-age=31536000, immutable'


def test_loopback_addresses_count_as_the_same_computer():
    near = ('127.0.0.1', '127.8.9.10', '::1', '::ffff:127.0.0.1', 'localhost')
    for host in near:
        assert not delivery._far_away({'client': (host, 1)}, []), host
    for host in ('203.0.113.7', '::ffff:203.0.113.7', '10.0.0.2', 'testclient'):
        assert delivery._far_away({'client': (host, 1)}, []), host


async def test_pictures_keep_being_sent_by_path():
    sent_path = []

    async def app(scope, receive, send):
        sent_path.append('http.response.pathsend' in scope.get('extensions', {}))
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'content-type', b'image/png'), (b'content-length', b'3')]})
        await send({'type': 'http.response.body', 'body': b'png'})

    wrapped = delivery.FastDelivery(app)
    extensions = {'http.response.pathsend': {}}
    await _call(wrapped, '/assets/p.png', GZIP, extensions=extensions)
    await _call(wrapped, '/assets/app.js', GZIP, extensions=extensions)
    await _call(wrapped, '/api/v1/thing', GZIP, extensions=extensions)
    assert sent_path == [True, False, False]


async def test_a_file_sent_by_path_while_compressing_is_passed_on():
    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': JSON_HEADERS})
        await send({'type': 'http.response.pathsend', 'path': '/tmp/x.json'})

    sent = await _call(delivery.FastDelivery(app), '/x.json', GZIP)
    assert [m['type'] for m in sent] == ['http.response.start', 'http.response.pathsend']
    assert not _all(sent[0], b'content-encoding')


async def test_a_body_longer_than_the_limit_is_sent_as_it_is(monkeypatch):
    monkeypatch.setattr(delivery, 'MAX_BYTES', 3000)

    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'content-type', b'text/plain'), (b'content-length', b'2000')]})
        for _ in range(4):
            await send({'type': 'http.response.body', 'body': b'a' * 1000, 'more_body': True})
        await send({'type': 'http.response.body', 'body': b''})

    sent = await _call(delivery.FastDelivery(app), '/x', GZIP)
    assert not _all(sent[0], b'content-encoding')
    assert b''.join(m.get('body', b'') for m in sent[1:]) == b'a' * 4000
    assert sent[-1].get('more_body', False) is False
