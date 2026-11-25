"""Verify the registered web tools against mocked DeepSeek HTTP responses."""

from __future__ import annotations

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
    LifeEngineBrowserFetchTool,
    LifeEngineWebSearchTool,
    NucleusWebTool,
)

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
    first, _ = await search.execute(query="environment test")
    monkeypatch.delenv(_FIXTURE_ENV)
    path.write_text(f"  {_FIXTURE_TOKEN}\n", encoding="utf-8")
    second, _ = await search.execute(query="credential file test")

    assert first is second is True
    assert len(requests) == 2


async def test_missing_key_does_not_make_an_http_request(plugin, http_backend, monkeypatch) -> None:
    monkeypatch.delenv(_FIXTURE_ENV)
    requests = http_backend(lambda _: pytest.fail("missing key reached HTTP"))
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(query="public query")
    assert ok is False
    assert "DeepSeek" in data["error"]
    assert requests == []


async def test_provider_reports_legacy_options_it_cannot_apply(plugin, http_backend) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            assert json.loads(request.content) == {"query": "public query", "count": 5, "need_content": False}
            return httpx.Response(200, json={"results": []})
        assert json.loads(request.content) == {"url": "https://example.com"}
        return httpx.Response(200, json={"title": "Example", "content": "正文"})

    http_backend(respond)
    search_ok, search = await LifeEngineWebSearchTool(plugin=plugin).execute(
        query="public query",
        include_answer=True,
        topic="news",
    )
    fetch_ok, fetch = await LifeEngineBrowserFetchTool(plugin=plugin).execute(
        url="https://example.com",
        extract_depth="advanced",
        query="meaning",
        chunks_per_source=3,
        include_images=True,
    )
    assert search_ok is fetch_ok is True
    assert set(search["unsupported_options"]) == {"include_answer", "topic"}
    assert set(fetch["unsupported_options"]) == {
        "extract_depth", "query", "chunks_per_source", "include_images",
    }


async def test_deepseek_search_request_and_normalized_results(plugin, http_backend) -> None:
    result_url = "https://example.com/article"
    raw_page = "# 正文\n" + ("原始段落。" * 4000)
    published = "2026-11-24T08:00:00Z"

    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [{
                    "title": "新闻标题",
                    "url": result_url,
                    "snippet": "简短说明",
                    "summary": "这里是较完整的搜索摘要。",
                    "rerank_score": 2.4523,
                    "date": published,
                    "content": raw_page,
                    "site_name": "Example",
                    "site_icon": None,
                    "authority": 3,
                }],
            },
        )

    requests = http_backend(respond)
    plugin.config.web.search_timeout_seconds = 17
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(
        query="  今日技术新闻  ", max_results=3, include_raw_content=True,
    )

    request, = requests
    assert request.method == "POST"
    assert str(request.url) == f"{_API}/search"
    assert request.extensions["timeout"]["read"] == 17
    assert json.loads(request.content) == {
        "query": "今日技术新闻", "count": 3, "need_content": True,
    }
    assert ok is True
    assert data["action"] == "web_search"
    assert data["provider"] == "deepseek"
    assert data["total_results"] == 1
    result, = data["results"]
    assert result["url"] == result_url
    assert result["title"] == "新闻标题"
    assert result["published"] == published
    assert result["score"] == pytest.approx(2.4523)
    assert result["snippet"] == "简短说明"
    assert result["raw_content"] == raw_page[:3997] + "..."


async def test_deepseek_search_empty_results_and_filter_operators(plugin, http_backend) -> None:
    requests = http_backend(lambda _: httpx.Response(200, json={"results": []}))
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(
        query='模型 "开源发布"',
        include_domains=["example.com", "example.org"],
        time_range="week",
    )

    request, = requests
    payload = json.loads(request.content)
    assert payload["query"].startswith('模型 "开源发布"')
    assert "site:example.com" in payload["query"]
    assert "site:example.org" in payload["query"]
    assert " OR " in payload["query"]
    assert "after:" in payload["query"]
    assert "include_domains" not in payload and "time_range" not in payload
    assert payload.get("need_content", False) is False
    assert ok is True
    assert data["results"] == []
    assert data["total_results"] == 0


@pytest.mark.parametrize(
    ("query", "options"),
    [
        ("", {}),
        ("  ", {}),
        ("字" * 129, {}),
        ("搜索", {"include_domains": ["example.com"], "exclude_domains": ["example.org"]}),
    ],
)
async def test_invalid_search_is_rejected_before_http(plugin, http_backend, query, options) -> None:
    requests = http_backend(lambda _: pytest.fail("invalid search reached HTTP"))
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(query=query, **options)
    assert ok is False
    assert data["error"]
    assert requests == []


async def test_fetch_sends_single_url_and_returns_truncated_markdown(plugin, http_backend) -> None:
    url = "https://example.com/article?q=hello"
    markdown = "# Example\n\n" + ("可阅读的 Markdown。\n" * 10)
    requests = http_backend(
        lambda _: httpx.Response(200, json={"title": "Example", "content": markdown}),
    )
    plugin.config.web.extract_timeout_seconds = 29
    ok, data = await LifeEngineBrowserFetchTool(plugin=plugin).execute(url=url, max_chars=21)

    request, = requests
    assert request.method == "POST"
    assert str(request.url) == f"{_API}/fetch"
    assert request.extensions["timeout"]["read"] == 29
    assert json.loads(request.content) == {"url": url}
    assert ok is True
    assert data["action"] == "browser_fetch"
    assert data["provider"] == "deepseek"
    assert data["url"] == data["result_url"] == url
    assert data["title"] == "Example"
    assert data["content"] == markdown[:18] + "..."
    assert data["content_length"] == 21
    assert data["truncated"] is True


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/admin",
        "http://[::1]/",
        "https://name:fixture-password@example.com/",
        "https://example.com/" + ("p" * 8192),
    ],
)
async def test_fetch_rejects_unacceptable_targets_before_http(plugin, http_backend, url) -> None:
    requests = http_backend(lambda _: pytest.fail("invalid fetch reached HTTP"))
    ok, data = await LifeEngineBrowserFetchTool(plugin=plugin).execute(url=url)
    assert ok is False
    assert data["error"]
    assert "fixture-password" not in json.dumps(data)
    assert requests == []


@pytest.mark.parametrize("path", ["file://notes/promise.md", "notes/promise.md"])
async def test_fetch_reads_workspace_files_without_http(
    plugin, http_backend, tmp_path, path, monkeypatch,
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "promise.md").write_text("承诺内容", encoding="utf-8")
    monkeypatch.delenv(_FIXTURE_ENV)
    requests = http_backend(lambda _: pytest.fail("local file read reached HTTP"))

    ok, data = await LifeEngineBrowserFetchTool(plugin=plugin).execute(url=path)

    assert ok is True
    assert data["provider"] == "local_file"
    assert data["action"] == "browser_fetch"
    assert data["content"] == "承诺内容"
    assert data["title"] == "promise.md"
    assert requests == []


async def test_fetch_rejects_paths_outside_workspace(plugin, http_backend) -> None:
    requests = http_backend(lambda _: pytest.fail("local path reached HTTP"))
    ok, data = await LifeEngineBrowserFetchTool(plugin=plugin).execute(url="../outside.md")
    assert ok is False
    assert "超出工作空间范围" in data["error"]
    assert requests == []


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

    ok, data = await LifeEngineBrowserFetchTool(plugin=plugin).execute(url="https://example.com")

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
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(query="连接测试")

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
    ok, data = await LifeEngineBrowserFetchTool(plugin=plugin).execute(url="https://example.com")
    assert ok is False
    assert data["error"]


async def test_provider_redirect_does_not_forward_bearer(plugin, http_backend) -> None:
    requests = http_backend(
        lambda _: httpx.Response(302, headers={"Location": "https://example.org/elsewhere"}),
    )
    ok, data = await LifeEngineWebSearchTool(plugin=plugin).execute(query="redirect test")
    assert ok is False
    assert data["error"]
    assert len(requests) == 1


def test_registered_web_tools_preserve_names_and_llm_schemas() -> None:
    assert {tool.tool_name for tool in WEB_TOOLS} == {
        "nucleus_web_search", "nucleus_browser_fetch",
    }
    for tool in WEB_TOOLS:
        assert set(tool.chatter_allow) == {"life_chatter", "life_engine_internal"}
    fetch = LifeEngineBrowserFetchTool.to_schema()["function"]["parameters"]
    search = LifeEngineWebSearchTool.to_schema()["function"]["parameters"]
    assert fetch["required"] == ["url"]
    assert search["required"] == ["query"]
    assert NucleusWebTool not in WEB_TOOLS


async def test_legacy_dispatcher_calls_deepseek_fetch(plugin, http_backend) -> None:
    requests = http_backend(lambda _: httpx.Response(200, json={"content": "结果正文", "title": ""}))
    ok, data = await NucleusWebTool(plugin=plugin).execute(action="fetch", url="https://example.com")

    assert ok is True
    assert data["action"] == "browser_fetch"
    assert data["provider"] == "deepseek"
    request, = requests
    assert str(request.url) == f"{_API}/fetch"
