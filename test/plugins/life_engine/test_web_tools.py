"""Verify the registered web tools against mocked DeepSeek HTTP responses."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.tools import web_tools
from plugins.life_engine.tools.web_tools import (
    WEB_TOOLS,
    LifeEngineWebFetchTool,
    LifeEngineWebSearchTool,
)
from src.kernel.llm.model_client.anthropic_client import _to_anthropic_tool
from src.kernel.llm.model_client.openai_client import _to_openai_tool

_FIXTURE_TOKEN = "fixture-deepseek-authorization"
_FIXTURE_ENV = "ELYSIUM_TEST_DEEPSEEK_WEB_API_KEY"
_API = "https://api.deepseek.com/v1/tools"


@dataclass
class _DummyPlugin:
    config: LifeEngineConfig


@pytest.fixture
def plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _DummyPlugin:
    config = LifeEngineConfig()
    config.settings.workspace_path = str(tmp_path)
    config.web.deepseek_api_key_env = _FIXTURE_ENV
    monkeypatch.setenv(_FIXTURE_ENV, _FIXTURE_TOKEN)
    return _DummyPlugin(config=config)


@pytest.fixture
def http_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]]:
    original_client = httpx.AsyncClient

    def install(handler: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
        requests: list[httpx.Request] = []

        def send(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            assert request.headers["Authorization"] == f"Bearer {_FIXTURE_TOKEN}"
            assert request.headers["Content-Type"] == "application/json"
            assert _FIXTURE_TOKEN not in str(request.url)
            assert _FIXTURE_TOKEN.encode() not in request.content
            return handler(request)

        def client(*args, **kwargs) -> httpx.AsyncClient:
            assert kwargs["trust_env"] is False
            assert kwargs.get("follow_redirects", False) is False
            return original_client(*args, **kwargs, transport=httpx.MockTransport(send))

        monkeypatch.setattr(web_tools.httpx, "AsyncClient", client)
        return requests

    return install


async def test_key_file_fallback_and_environment_precedence(
    plugin, http_backend, monkeypatch, tmp_path,
) -> None:
    path = tmp_path / "application.key"
    path.write_text("different-fixture-token\n", encoding="utf-8")
    plugin.config.web.deepseek_api_key_file = str(path)
    requests = http_backend(lambda _: httpx.Response(200, json={"results": []}))
    search = LifeEngineWebSearchTool(plugin=plugin)

    # Environment wins while set; once removed the file is read on the next call.
    first, _ = await search.execute(queries=["environment test"])
    monkeypatch.delenv(_FIXTURE_ENV)
    path.write_text(f"  {_FIXTURE_TOKEN}\n", encoding="utf-8")
    second, _ = await search.execute(queries=["credential file test"])

    assert first is second is True
    assert len(requests) == 2


async def test_missing_key_does_not_make_an_http_request(plugin, http_backend, monkeypatch) -> None:
    monkeypatch.delenv(_FIXTURE_ENV)
    requests = http_backend(lambda _: pytest.fail("missing key reached HTTP"))
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(queries=["public query"])
    assert ok is False
    assert "DeepSeek" in data["error"]
    assert requests == []


async def test_batch_search_merges_in_rank_order_and_caps_unique_sources(plugin, http_backend) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        paths = {"first": ["a", "c"], "second": ["b", "a", "d"]}[payload["query"]]
        assert payload == {"query": payload["query"], "count": 3, "need_content": False}
        return httpx.Response(200, json={"results": [
            {"url": f"https://example.org/{path}", "title": path, "snippet": "short",
             "summary": "摘要：" + ("段落" * 500), "date": "2026-11-28"}
            for path in paths
        ]})

    requests = http_backend(respond)
    plugin.config.web.default_search_max_results = 3
    plugin.config.web.search_timeout_seconds = 17
    ok, result = await LifeEngineWebSearchTool(plugin=plugin).execute(
        queries=["first", "first", "second"],
    )
    assert ok and len(requests) == 2
    assert all(r.method == "POST" and str(r.url) == f"{_API}/search" for r in requests)
    assert all(r.extensions["timeout"]["read"] == 17 for r in requests)
    assert [source["title"] for source in result["sources"]] == ["a", "b", "c"]
    assert all(len(source["summary"]) <= 800 for source in result["sources"])
    assert result["sources"][0]["publishedAt"] == "2026-11-28"
    assert result["truncated"] and result["notice"]


async def test_empty_search_and_query_operators(plugin, http_backend) -> None:
    requests = http_backend(lambda _: httpx.Response(200, json={"results": []}))
    query = "site:example.org after:2026-10-01 公开文档"
    ok, result = await LifeEngineWebSearchTool(plugin=plugin).execute(queries=[query])
    assert ok and result["sources"] == [] and not result["truncated"]
    assert json.loads(requests[0].content)["query"] == query


@pytest.mark.parametrize("queries", ["query", [], ["   "], [4], ["字" * 129], ["a"] * 4])
async def test_invalid_batch_rejected_before_http(plugin, http_backend, queries) -> None:
    plugin.config.web.search_max_queries = 3
    requests = http_backend(lambda _: pytest.fail("invalid search reached HTTP"))
    ok, result = await LifeEngineWebSearchTool(plugin=plugin).execute(queries=queries)
    assert not ok and result["error"] and requests == []


async def test_failed_search_cancels_siblings_before_returning(plugin, monkeypatch) -> None:
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def search(_client, query, _count):
        if query == "fail":
            await entered.wait()
            raise RuntimeError("search failed")
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    monkeypatch.setattr(web_tools, "_search_pages", search)
    ok, result = await LifeEngineWebSearchTool(plugin=plugin).execute(queries=["wait", "fail"])
    assert not ok and result["error"] == "search failed"
    assert cleaned.is_set()


async def test_fetch_returns_bounded_markdown(plugin, http_backend) -> None:
    url = "https://example.com/article?q=hello"
    markdown = "# Example\n\n" + ("正文\n" * 300)
    requests = http_backend(lambda _: httpx.Response(200, json={"content": markdown}))
    plugin.config.web.extract_timeout_seconds = 29
    plugin.config.web.default_fetch_max_chars = 500
    ok, result = await LifeEngineWebFetchTool(plugin=plugin).execute(url=url)

    request, = requests
    assert str(request.url) == f"{_API}/fetch"
    assert request.method == "POST" and request.extensions["timeout"]["read"] == 29
    assert json.loads(request.content) == {"url": url}
    assert ok and result["url"] == url
    assert result["body"] == {"kind": "text", "content": markdown[:497] + "..."}
    assert result["truncated"] and result["notice"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/admin", "http://[::1]/",
    "https://name:fixture-password@example.com/", "https://example.com/" + ("p" * 8192),
    "file://notes/promise.md", "notes/promise.md", "../outside.md", None,
])
async def test_fetch_accepts_only_public_urls(plugin, http_backend, url) -> None:
    requests = http_backend(lambda _: pytest.fail("invalid fetch reached HTTP"))
    ok, data = await LifeEngineWebFetchTool(plugin=plugin).execute(url=url)
    assert not ok and data["error"] and requests == []
    assert "fixture-password" not in json.dumps(data)


@pytest.mark.parametrize("status", [401, 402, 403, 404, 429, 500, 504])
async def test_provider_http_error_hides_raw_body_and_authorization(
    plugin, http_backend, status, caplog,
) -> None:
    canary = "fixture-private-provider-error"
    requests = http_backend(
        lambda _: httpx.Response(
            status,
            json={"error": {"type": "provider_error", "message": f"{canary} {_FIXTURE_TOKEN}"}},
        ),
    )

    ok, data = await LifeEngineWebFetchTool(plugin=plugin).execute(url="https://example.com")

    assert ok is False
    assert str(status) in json.dumps(data, ensure_ascii=False)
    assert canary not in json.dumps(data)
    assert _FIXTURE_TOKEN not in json.dumps(data)
    assert canary not in caplog.text
    assert _FIXTURE_TOKEN not in caplog.text
    assert len(requests) == 1


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
async def test_transport_errors_are_sanitized(plugin, http_backend, error, caplog) -> None:
    canary = "fixture-private-network-error"

    def respond(request: httpx.Request) -> httpx.Response:
        raise error(f"{canary} {_FIXTURE_TOKEN}", request=request)

    requests = http_backend(respond)
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(queries=["连接测试"])

    assert ok is False
    assert data["error"]
    assert canary not in json.dumps(data)
    assert _FIXTURE_TOKEN not in json.dumps(data)
    assert canary not in caplog.text
    assert _FIXTURE_TOKEN not in caplog.text
    assert len(requests) == 1


@pytest.mark.parametrize("response", [[], {}, {"title": "Empty", "content": ""}])
async def test_malformed_or_empty_fetch_is_reported_as_failure(plugin, http_backend, response) -> None:
    http_backend(lambda _: httpx.Response(200, json=response))
    ok, data = await LifeEngineWebFetchTool(plugin=plugin).execute(url="https://example.com")
    assert ok is False
    assert data["error"]


async def test_provider_redirect_does_not_forward_bearer(plugin, http_backend) -> None:
    requests = http_backend(
        lambda _: httpx.Response(302, headers={"Location": "https://example.org/elsewhere"}),
    )
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(queries=["redirect test"])
    assert ok is False
    assert data["error"]
    assert len(requests) == 1


def test_model_contracts_match_dsh_and_use_bare_names() -> None:
    assert {tool.tool_name for tool in WEB_TOOLS} == {"web_search", "web_fetch"}
    for tool, arg, field_type in (
        (LifeEngineWebSearchTool, "queries", "array"),
        (LifeEngineWebFetchTool, "url", "string"),
    ):
        assert set(tool.chatter_allow) == {"life_chatter", "life_engine_internal"}
        openai = _to_openai_tool(tool)["function"]
        anthropic = _to_anthropic_tool(tool)
        assert openai["name"] == anthropic["name"] == tool.tool_name
        for parameters in [openai["parameters"], anthropic["input_schema"]]:
            assert parameters["required"] == [arg] and set(parameters["properties"]) == {arg}
            assert parameters["additionalProperties"] is False
            assert parameters["properties"][arg]["type"] == field_type
            if arg == "queries":
                assert parameters["properties"][arg]["items"]["type"] == "string"
