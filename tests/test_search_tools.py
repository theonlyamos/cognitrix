from pathlib import Path

import pytest
import requests

from cognitrix.skills.parser import SkillParser
from cognitrix.tools.base import ToolManager, clear_tool_cache


@pytest.fixture(autouse=True)
def refresh_tool_registry():
    clear_tool_cache()
    yield
    clear_tool_cache()


def test_native_search_tools_are_registered_by_provider_role():
    search = ToolManager.get_by_name("Search")
    tavily = ToolManager.get_by_name("Tavily Search")

    assert search is not None
    assert "Brave Search API" in search.description
    assert tavily is not None
    assert "Tavily API" in tavily.description


@pytest.mark.asyncio
async def test_search_uses_brave_search_api_and_preserves_unicode(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "brave-key")
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "web": {
                    "results": [
                        {
                            "title": "AI Agents — Today",
                            "description": "Clinical‑dataset agents <strong>improved</strong>.",
                            "url": "https://example.com/agents",
                        }
                    ]
                }
            }

    def fake_get(url, *, params, headers, timeout):
        captured.update(url=url, params=params, headers=headers, timeout=timeout)
        return Response()

    monkeypatch.setattr(requests, "get", fake_get)

    result = await ToolManager.get_by_name("Search").run(
        query="latest AI agents", max_results=50
    )

    assert captured == {
        "url": "https://api.search.brave.com/res/v1/web/search",
        "params": {"q": "latest AI agents", "count": 20},
        "headers": {
            "Accept": "application/json",
            "X-Subscription-Token": "brave-key",
        },
        "timeout": 15,
    }
    assert "AI Agents — Today" in result.content
    assert "Clinical‑dataset agents improved." in result.content
    assert "https://example.com/agents" in result.content


@pytest.mark.asyncio
async def test_search_supports_only_brave_search_api_key(monkeypatch):
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
    monkeypatch.delenv("COGNITRIX_SEARXNG_URL", raising=False)
    monkeypatch.setenv("BRAVE_API_KEY", "legacy-key")
    seen_urls = []

    class _DdgResp:
        text = (
            '<div class="result"><a class="result__a" href="https://example.com/a">'
            'Fallback Result</a><a class="result__snippet">Keyless snippet.</a></div>'
        )

        def raise_for_status(self):
            return None

    def fake_get(url, **kwargs):
        seen_urls.append(url)
        return _DdgResp()

    monkeypatch.setattr(requests, "get", fake_get)

    result = await ToolManager.get_by_name("Search").run(query="agents")

    assert seen_urls == ["https://html.duckduckgo.com/html/"]
    assert "Fallback Result" in result.content


@pytest.mark.asyncio
async def test_search_reports_brave_http_errors_as_failures(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "brave-key")
    response = requests.Response()
    response.status_code = 401
    response.url = "https://api.search.brave.com/res/v1/web/search"
    response._content = b'{"message":"invalid token"}'
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: response)

    result = await ToolManager.get_by_name("Search").run(query="agents")

    assert result.outcome.status == "error"
    assert result.outcome.error.code == "brave_search_http_error"
    assert result.outcome.error.retryable is False
    assert "401" in result.outcome.text


@pytest.mark.asyncio
async def test_tavily_search_retains_existing_provider(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tavily-key")
    captured = {}

    class Client:
        def __init__(self, api_key):
            captured["api_key"] = api_key

        def search(self, **kwargs):
            captured.update(kwargs)
            return {
                "results": [
                    {
                        "title": "Tavily result",
                        "content": "Provider retained",
                        "url": "https://example.com/tavily",
                    }
                ]
            }

    monkeypatch.setattr("tavily.TavilyClient", Client)

    result = await ToolManager.get_by_name("Tavily Search").run(
        query="provider test", max_results=3
    )

    assert captured == {
        "api_key": "tavily-key",
        "query": "provider test",
        "max_results": 3,
    }
    assert "Tavily result" in result.content


@pytest.mark.asyncio
async def test_tavily_search_reports_missing_key_as_failure(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("COGNITRIX_SEARXNG_URL", raising=False)

    class _DdgResp:
        text = (
            '<div class="result"><a class="result__a" href="https://example.com/t">'
            'Keyless Tavily Fallback</a><a class="result__snippet">Works without key.</a></div>'
        )

        def raise_for_status(self):
            return None

    monkeypatch.setattr(requests, "get", lambda *a, **kw: _DdgResp())

    result = await ToolManager.get_by_name("Tavily Search").run(query="agents")

    assert result.outcome is None
    assert "Keyless Tavily Fallback" in result.content


def test_brave_skill_is_retired_and_internet_search_uses_tavily_tool():
    builtin = Path(__file__).parents[1] / "cognitrix" / "skills" / "builtin"

    assert not (builtin / "brave-search" / "SKILL.md").exists()
    manifest = SkillParser().parse_file(builtin / "internet-search" / "SKILL.md")
    assert manifest.allowed_tools == ["Tavily Search"]
    assert "Tavily Search" in manifest.body
