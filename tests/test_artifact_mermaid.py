"""Mermaid diagram rendering in markdown artifact pages and agent guidance."""
from urllib.parse import urlparse

import pytest


def test_markdown_render_conditionally_loads_mermaid():
    from cognitrix.artifact_pages import frame

    assert '@11.17.2/' in frame.MERMAID_URL

    plain = frame.render('# Hello\n\nJust text and `mermaid` inline.', 'markdown', 'Plain')
    assert frame.MERMAID_URL not in plain
    assert (
        f'<script src="{frame.MARKED_URL}" integrity="{frame.MARKED_INTEGRITY}" crossorigin="anonymous"></script>'
        in plain
    )

    backtick = frame.render('# Flow\n\n```mermaid\ngraph TD\n  A --> B\n```', 'markdown', 'Flow')
    assert (
        f'<script src="{frame.MERMAID_URL}" integrity="{frame.MERMAID_INTEGRITY}" crossorigin="anonymous"></script>'
        in backtick
    )

    tilde = frame.render('  ~~~ mermaid\nsequenceDiagram\n  Alice->>Bob: Hi\n~~~', 'markdown', 'Seq')
    assert (
        f'<script src="{frame.MERMAID_URL}" integrity="{frame.MERMAID_INTEGRITY}" crossorigin="anonymous"></script>'
        in tilde
    )

    assert frame._has_mermaid('```mermaid\ngraph LR\nA-->B\n```')
    assert frame._has_mermaid('~~~mermaid\ngraph LR\nA-->B\n~~~')
    assert frame._has_mermaid('```Mermaid\ngraph LR\nA-->B\n```')
    assert frame._has_mermaid('> ```mermaid\n> graph LR\n> A-->B\n> ```')
    assert frame._has_mermaid('- ```mermaid\n  graph LR\n  A-->B\n  ```')
    assert frame._has_mermaid('1. ```mermaid\n   graph LR\n   A-->B\n   ```')
    assert frame._has_mermaid('> - ```mermaid\n>   graph LR\n>   A-->B\n>   ```')
    assert frame._has_mermaid('- - ```mermaid\n    graph LR\n    A-->B\n    ```')
    assert frame._has_mermaid('- > ```mermaid\n  > graph LR\n  > A-->B\n  > ```')
    assert frame._has_mermaid('1. > - ```mermaid\n   >   graph LR\n   >   A-->B\n   >   ```')
    assert frame._has_mermaid('> - > ~~~Mermaid\n>   > graph LR\n>   > A-->B\n>   > ~~~')

    for nested in (
        '- - ```mermaid\n    graph LR\n    A-->B\n    ```',
        '- > ```mermaid\n  > graph LR\n  > A-->B\n  > ```',
        '1. > - ```mermaid\n   >   graph LR\n   >   A-->B\n   >   ```',
        '> - > ~~~Mermaid\n>   > graph LR\n>   > A-->B\n>   > ~~~',
    ):
        rendered = frame.render(nested, 'markdown', 'Nested')
        assert (
            f'<script src="{frame.MERMAID_URL}" integrity="{frame.MERMAID_INTEGRITY}" crossorigin="anonymous"></script>'
            in rendered
        )

    # False positive / negative edge cases
    assert not frame._has_mermaid('```\nmermaid\n```')
    assert not frame._has_mermaid('```\r\nmermaid is great')
    assert not frame._has_mermaid('```mermaidx\ngraph LR\n```')
    assert not frame._has_mermaid('```mermaid-notes\ngraph LR\n```')
    assert not frame._has_mermaid('- - ```mermaid-notes\n    graph LR\n    ```')
    assert not frame._has_mermaid('> ```mermaidx\n> graph LR\n> ```')
    assert not frame._has_mermaid('Use `mermaid` syntax here.')

    for rejected in (
        '- - ```mermaid-notes\n    graph LR\n    ```',
        '> ```mermaidx\n> graph LR\n> ```',
    ):
        assert frame.MERMAID_URL not in frame.render(rejected, 'markdown', 'Rejected')


def test_markdown_escapes_script_close_inside_mermaid():
    from cognitrix.artifact_pages import frame

    doc = frame.render('```mermaid\nflowchart TD\nA["</script><script>alert(1)</script>"]\n```', 'markdown', 'XSS')
    assert '</script><script>alert(1)</script>' not in doc
    assert '<\\/script>' in doc


def test_csp_permits_mermaid_cdn_host():
    from cognitrix.artifact_pages import frame

    parsed = urlparse(frame.MERMAID_URL)
    host = f'{parsed.scheme}://{parsed.netloc}'
    assert host == 'https://cdn.jsdelivr.net'
    csp = frame.content_security_policy()
    script_src = next(part for part in csp.split(';') if part.strip().startswith('script-src'))
    assert host in script_src


def test_runtime_and_markdown_configure_theme_resize_and_strict_mermaid():
    from cognitrix.artifact_pages import frame

    assert 'cognitrix:theme' in frame.RUNTIME
    assert 'cognitrix:resize' in frame.RUNTIME
    assert 'dataset.cognitrixTheme' in frame.RUNTIME
    # Theme validation, pin redraw on resize, and SVG <style>/<script> exclusion in picker
    assert "m.theme === 'light' || m.theme === 'dark'" in frame.RUNTIME
    assert 'lastPins' in frame.RUNTIME
    assert 'if (lastPins.length) drawPins(lastPins);' in frame.RUNTIME
    assert "tag === 'style' || tag === 'script'" in frame.RUNTIME
    assert "'Mermaid diagram'" in frame.RUNTIME

    html_doc = frame.render('```mermaid\ngraph TD\nA-->B\n```', 'markdown', 'Diagram')
    assert 'securityLevel:"strict"' in html_doc
    assert 'suppressErrorRendering:true' in html_doc
    assert 'data-mermaid-source' in html_doc
    assert '.md-mermaid' in html_doc
    assert '.md-mermaid-fallback' in html_doc
    assert '[data-cognitrix-theme="dark"]' in html_doc
    assert '[data-cognitrix-theme="light"]' in html_doc
    # Case-insensitive language-mermaid token check, sequential queue, orphan cleanup, theme handshake wait
    assert '/^language-mermaid$/i.test(c)' in html_doc
    assert 'renderChain=renderChain.then' in html_doc
    assert 'boxes.reduce' in html_doc
    assert 'cleanupOrphans(id,box)' in html_doc
    assert '!out||!out.svg' in html_doc
    assert 'window.parent===window' in html_doc
    assert '150' in html_doc


def test_guidance_mentions_mermaid_in_markdown_artifacts():
    from cognitrix.artifact_pages.guidance import GUIDANCE

    lower = GUIDANCE.lower()
    assert 'mermaid' in lower
    assert 'markdown' in lower
    assert 'whiteboard' in lower


async def test_artifact_frame_route_serves_mermaid_markdown_page(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from odbms import DBMS

    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import frame, store
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.models import User

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'mermaid_route.db'))
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)

    await User(name='Amos', email='amos-mermaid@example.com', password='x' * 20).save()
    amos = await User.find_one({'email': 'amos-mermaid@example.com'})
    page, _ = await store.publish(
        user_key=str(amos.id),
        title='Flow',
        content='# Chart\n\n> ```mermaid\n> graph TD\n> A-->B\n> ```',
        fmt='markdown',
    )
    token = frame.frame_token(str(page.id), page.version, str(amos.id))

    mini_app = FastAPI()
    mini_app.include_router(routes.artifact_frame_api, prefix='/api/v1')
    client = TestClient(mini_app)

    res = client.get(f'/api/v1/artifact-frame/{token}')
    assert res.status_code == 200
    assert 'sandbox allow-scripts' in res.headers['content-security-policy']
    assert f'<script src="{frame.MERMAID_URL}" integrity="{frame.MERMAID_INTEGRITY}" crossorigin="anonymous"></script>' in res.text
    assert f'<script src="{frame.MARKED_URL}" integrity="{frame.MARKED_INTEGRITY}" crossorigin="anonymous"></script>' in res.text
