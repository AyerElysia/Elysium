"""DeepSeek 网页搜索与读取工具。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit

import httpx

from src.app.plugin_system.base import BaseTool

from ..core.config import LifeEngineConfig
from ._utils import _get_workspace
from .results import truncate_text as _truncate_text

_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
_DEFAULT_KEY_ENV = "DEEPSEEK_WEB_API_KEY"
_SEARCH_ENDPOINT = "/v1/tools/search"
_FETCH_ENDPOINT = "/v1/tools/fetch"
_DEFAULT_SEARCH_TIMEOUT_SECONDS = 30
_DEFAULT_EXTRACT_TIMEOUT_SECONDS = 60
_DEFAULT_SEARCH_MAX_RESULTS = 5
_DEFAULT_FETCH_MAX_CHARS = 12000
_MAX_RESULTS = 20
_MAX_FETCH_CHARS = 50000
_MAX_RAW_CONTENT_CHARS = 4000
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_FETCH_CONCURRENCY = 4
_QUERY_MAX_CHARS = 128
_URL_MAX_CHARS = 8192
_TIME_RANGE_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_FETCH_STATUSES = {403: "网页读取被安全策略拒绝", 404: "未提取到可用网页内容"}


class _DeepSeekResponseError(RuntimeError):
    """The provider returned a response outside its documented schema."""


def _get_life_config(plugin: Any) -> LifeEngineConfig | None:
    cfg = getattr(plugin, "config", None)
    return cfg if isinstance(cfg, LifeEngineConfig) else None


def _read_key_file(configured_path: str) -> str:
    try:
        path = Path(configured_path).expanduser()
        if path.is_file():
            with path.open(encoding="utf-8") as stream:
                value = stream.read(8193)
                return value.strip() if len(value) <= 8192 else ""
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return ""
    return ""


async def _resolve_deepseek_api_key(plugin: Any) -> str:
    cfg = _get_life_config(plugin)
    env_name = getattr(cfg.web, "deepseek_api_key_env", "") if cfg else ""
    key_path = getattr(cfg.web, "deepseek_api_key_file", "") if cfg else ""
    key = os.environ.get(env_name or _DEFAULT_KEY_ENV, "").strip()
    if not key and key_path:
        key = await asyncio.to_thread(_read_key_file, key_path)
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise RuntimeError(
            "DeepSeek API Key 不可用，请检查 [web].deepseek_api_key_env 或 "
            "[web].deepseek_api_key_file。"
        )
    return key


def _resolve_search_timeout(plugin: Any) -> int:
    cfg = _get_life_config(plugin)
    return cfg.web.search_timeout_seconds if cfg else _DEFAULT_SEARCH_TIMEOUT_SECONDS


def _resolve_extract_timeout(plugin: Any) -> int:
    cfg = _get_life_config(plugin)
    return cfg.web.extract_timeout_seconds if cfg else _DEFAULT_EXTRACT_TIMEOUT_SECONDS


def _resolve_default_search_max_results(plugin: Any) -> int:
    cfg = _get_life_config(plugin)
    return cfg.web.default_search_max_results if cfg else _DEFAULT_SEARCH_MAX_RESULTS


def _resolve_default_fetch_max_chars(plugin: Any) -> int:
    cfg = _get_life_config(plugin)
    return cfg.web.default_fetch_max_chars if cfg else _DEFAULT_FETCH_MAX_CHARS


def _resolve_local_path(plugin: Any, raw_path: str) -> tuple[bool, Path | str]:
    """解析本地文件路径，限制在 workspace 内。"""
    workspace = _get_workspace(plugin)
    candidate = raw_path
    if candidate.startswith("file://"):
        parsed = urlsplit(candidate)
        candidate = parsed.netloc + parsed.path
    if not candidate:
        return False, "路径不能为空"

    try:
        target = (workspace / candidate).resolve()
        target.relative_to(workspace)
    except ValueError:
        return False, "本地路径无效或超出工作空间范围"
    except (OSError, RuntimeError):
        return False, "本地路径解析失败"
    return True, target


def _read_local_page(path: Path, max_chars: int) -> str:
    if not path.is_file():
        raise OSError("not a regular file")
    with path.open(encoding="utf-8") as stream:
        return stream.read(max_chars + 1)


def _normalize_domain(hostname: str) -> str:
    host = hostname.strip().rstrip(".").lower()
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    labels = ascii_host.split(".")
    if (
        len(ascii_host) > 253
        or len(labels) < 2
        or labels[-1].isdigit()
        or not all(_DOMAIN_LABEL.fullmatch(label) for label in labels)
    ):
        return ""
    return ascii_host


def _is_blocked_host(hostname: str) -> bool:
    host = hostname.strip().rstrip(".").lower()
    if "%" in host or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return not _normalize_domain(host)
    return not ip.is_global or ip.is_multicast


def _validate_public_url(url: str) -> tuple[bool, str]:
    if len(url) > _URL_MAX_CHARS or any(
        char.isspace() or ord(char) < 32 for char in url
    ):
        return False, "URL 格式无效或超过长度上限"
    if "\\" in url or "\x7f" in url:
        return False, "URL 格式无效"
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False, "URL 格式无效"
    if parsed.scheme not in ("http", "https"):
        return False, "仅支持 http/https URL"
    if not hostname or port == 0:
        return False, "URL 主机名或端口无效"
    if parsed.username is not None or parsed.password is not None:
        return False, "URL 不得包含用户名或密码"
    if _is_blocked_host(hostname):
        return False, "出于安全原因，禁止访问本地或内网地址"
    return True, ""


def _provider_error(status: int) -> RuntimeError:
    detail = {
        400: "请求参数无效",
        401: "API Key 无效",
        402: "账户余额不足",
        408: "读取请求超时",
        413: "请求过大",
        429: "请求频率超限",
        504: "上游请求超时",
        **_FETCH_STATUSES,
    }.get(status, "请求失败")
    return RuntimeError(f"DeepSeek {detail}（HTTP {status}）")


async def _deepseek_post_json(
    plugin: Any,
    endpoint: str,
    payload: dict[str, Any],
    timeout_seconds: int,
) -> dict[str, Any]:
    """请求官方 HTTPS 端点，限制响应大小并仅返回脱敏错误。"""
    key = await _resolve_deepseek_api_key(plugin)
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    try:
        async with (
            asyncio.timeout(timeout_seconds),
            httpx.AsyncClient(
                timeout=timeout_seconds,
                trust_env=False,
                follow_redirects=False,
            ) as client,
            client.stream(
                "POST",
                _DEEPSEEK_BASE_URL + endpoint,
                json=payload,
                headers=headers,
            ) as response,
        ):
            if response.status_code != 200:
                raise _provider_error(response.status_code)
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise RuntimeError("DeepSeek 响应超过大小上限")
                body.extend(chunk)
    except httpx.TimeoutException:
        raise TimeoutError from None
    except httpx.RequestError:
        raise RuntimeError("DeepSeek 网络请求失败") from None

    try:
        data = json.loads(body)
    except (UnicodeError, ValueError):
        raise RuntimeError("DeepSeek 返回的 JSON 无效") from None
    if not isinstance(data, dict):
        raise _DeepSeekResponseError("DeepSeek 响应格式异常")
    return data


def _request_failure(exc: Exception, operation: str) -> str:
    if isinstance(exc, TimeoutError):
        return f"{operation}请求超时"
    if isinstance(exc, OSError):
        return f"{operation}网络错误"
    return str(exc)


def _build_search_query(
    query: str,
    time_range: str | None,
    *,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
) -> str:
    q = str(query or "").strip()
    if not q:
        raise ValueError("query 不能为空")
    if time_range and time_range not in _TIME_RANGE_DAYS:
        raise ValueError("time_range 必须是 day/week/month/year 或不传")
    if include_domains and exclude_domains:
        raise ValueError("include_domains 和 exclude_domains 不能同时设置")
    domains = [
        _normalize_domain(domain)
        for domain in (include_domains or exclude_domains or [])
    ]
    if "" in domains:
        raise ValueError("域名过滤仅接受有效的域名")
    operators = []
    if include_domains:
        operators.append(" OR ".join(f"site:{domain}" for domain in domains))
    if exclude_domains:
        operators.extend(f"-site:{domain}" for domain in domains)
    if time_range:
        after = datetime.now(UTC).date() - timedelta(days=_TIME_RANGE_DAYS[time_range])
        operators.append(f"after:{after.isoformat()}")
    provider_query = " ".join([q, *operators])
    if len(provider_query) > _QUERY_MAX_CHARS:
        raise ValueError("搜索查询及筛选条件合计不得超过 128 字符")
    return provider_query


def _limited_text(value: Any, limit: int) -> str:
    return _truncate_text(value, limit)[0] if isinstance(value, str) else ""


async def _search_pages(
    plugin: Any,
    query: str,
    *,
    count: int,
    advanced: bool,
    need_content: bool = False,
) -> list[dict[str, Any]]:
    response = await _deepseek_post_json(
        plugin,
        _SEARCH_ENDPOINT,
        {"query": query, "count": count, "need_content": need_content},
        _resolve_search_timeout(plugin),
    )
    raw_results = response.get("results")
    if not isinstance(raw_results, list):
        raise _DeepSeekResponseError("DeepSeek 搜索响应缺少结果列表")

    results: list[dict[str, Any]] = []
    for item in raw_results[:count]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not _validate_public_url(url)[0]:
            continue
        short = _limited_text(item.get("snippet"), 800)
        long = _limited_text(item.get("summary"), 1200)
        result = {
            "title": _limited_text(item.get("title"), 512),
            "url": url,
            "snippet": (long or short) if advanced else (short or long),
        }
        score = item.get("rerank_score")
        if type(score) in (int, float) and 0 <= score <= 3 and math.isfinite(score):
            result["score"] = round(float(score), 4)
        published = _limited_text(item.get("date"), 64).strip()
        if published:
            result["published"] = published
        if need_content and isinstance(item.get("content"), str):
            result["raw_content"] = _limited_text(
                item["content"], _MAX_RAW_CONTENT_CHARS
            )
        results.append(result)
    return results


def _fetch_result(url: str, title: str, content: str, max_chars: int) -> dict[str, Any]:
    text, truncated = _truncate_text(content, max_chars)
    return {
        "url": url,
        "title": title,
        "content": text,
        "content_length": len(text),
        "truncated": truncated,
    }


async def _fetch_page(plugin: Any, url: str, max_chars: int) -> dict[str, Any]:
    response = await _deepseek_post_json(
        plugin,
        _FETCH_ENDPOINT,
        {"url": url},
        _resolve_extract_timeout(plugin),
    )
    content = response.get("content")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("未提取到可用网页内容")
    return _fetch_result(
        url, _limited_text(response.get("title"), 512), content, max_chars
    )


async def _fetch_pages(
    plugin: Any,
    urls: list[str],
    max_chars: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    semaphore = asyncio.Semaphore(_MAX_FETCH_CONCURRENCY)

    async def fetch(url: str) -> dict[str, Any]:
        async with semaphore:
            try:
                return await _fetch_page(plugin, url, max_chars)
            except (RuntimeError, TimeoutError, OSError) as exc:
                return {"url": url, "error": _request_failure(exc, "网页提取")}

    results = await asyncio.gather(*(fetch(url) for url in urls))
    return (
        [page for page in results if "error" not in page],
        [failure for failure in results if "error" in failure],
    )


class LifeEngineWebSearchTool(BaseTool):
    """使用 DeepSeek Search API 搜索公开网页。"""

    tool_name: str = "nucleus_web_search"
    tool_description: str = (
        "搜索公开互联网并返回网页标题、链接和摘要。支持时间范围和域名筛选。"
        "已有明确 URL 时，可用 nucleus_browser_fetch 读取网页正文。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        query: Annotated[str, "搜索查询，含筛选条件最多 128 个字符"],
        search_depth: Annotated[
            Literal["basic", "advanced"], "basic 返回短摘要，advanced 返回长摘要"
        ] = "basic",
        topic: Annotated[
            Literal["general", "news", "finance"],
            "兼容字段。用 query 明确新闻或财经语境",
        ] = "general",
        max_results: Annotated[int, "返回数量（1-20）"] = 0,
        include_answer: Annotated[bool, "兼容字段。搜索返回来源与摘要"] = False,
        time_range: Annotated[
            Literal["day", "week", "month", "year"] | None, "按发布时间筛选"
        ] = None,
        include_domains: Annotated[list[str] | None, "仅包含这些域名"] = None,
        exclude_domains: Annotated[list[str] | None, "排除这些域名"] = None,
        include_raw_content: Annotated[bool, "附加网页正文片段（有长度上限）"] = False,
    ) -> tuple[bool, dict[str, Any]]:
        if search_depth not in ("basic", "advanced"):
            return False, {"error": "search_depth 必须是 basic 或 advanced"}
        if topic not in ("general", "news", "finance"):
            return False, {"error": "topic 必须是 general/news/finance"}
        try:
            provider_query = _build_search_query(
                query,
                time_range,
                include_domains=include_domains,
                exclude_domains=exclude_domains,
            )
            count = (
                _resolve_default_search_max_results(self.plugin)
                if max_results <= 0
                else min(_MAX_RESULTS, max_results)
            )
            results = await _search_pages(
                self.plugin,
                provider_query,
                count=count,
                advanced=search_depth == "advanced",
                need_content=include_raw_content,
            )
        except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
            return False, {"error": _request_failure(exc, "搜索")}

        output: dict[str, Any] = {
            "action": "web_search",
            "provider": "deepseek",
            "query": query.strip(),
            "search_depth": search_depth,
            "topic": topic,
            "total_results": len(results),
            "results": results,
        }
        unsupported = [
            name
            for name, used in (
                ("topic", topic != "general"),
                ("include_answer", include_answer),
            )
            if used
        ]
        if unsupported:
            output["unsupported_options"] = unsupported
        return True, output


class LifeEngineBrowserFetchTool(BaseTool):
    """读取公开网页的 Markdown 或工作区内的 UTF-8 文件。"""

    tool_name: str = "nucleus_browser_fetch"
    tool_description: str = (
        "打开公开网页并返回 Markdown 正文。提供目标 URL，可用 max_chars 控制正文长度。"
        "也可读取工作区内的 UTF-8 文件。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        url: Annotated[str, "公开 HTTP/HTTPS 网页或工作区文件路径"],
        extract_depth: Annotated[
            Literal["basic", "advanced"], "兼容字段，网页读取使用固定提取方式"
        ] = "basic",
        query: Annotated[str, "兼容字段，返回正文供调用者查询"] = "",
        chunks_per_source: Annotated[int, "兼容字段，正文使用 max_chars 限制"] = 0,
        include_images: Annotated[
            bool, "兼容字段，图片链接可能出现在 Markdown 正文"
        ] = False,
        max_chars: Annotated[int, "正文最大返回字符数（上限 50000）"] = 0,
    ) -> tuple[bool, dict[str, Any]]:
        target_url = str(url or "").strip()
        if not target_url:
            return False, {"error": "url 不能为空"}
        if extract_depth not in ("basic", "advanced"):
            return False, {"error": "extract_depth 必须是 basic 或 advanced"}
        if not 0 <= chunks_per_source <= 5:
            return False, {"error": "chunks_per_source 必须在 0 到 5 之间"}
        if chunks_per_source and not query.strip():
            return False, {"error": "设置 chunks_per_source 时必须提供 query"}
        limit = (
            _resolve_default_fetch_max_chars(self.plugin)
            if max_chars <= 0
            else min(_MAX_FETCH_CHARS, max_chars)
        )
        try:
            scheme = urlsplit(target_url).scheme
        except ValueError:
            return False, {"error": "URL 格式无效"}

        provider = "deepseek"
        if scheme in ("http", "https") or ("://" in target_url and scheme != "file"):
            ok, error = _validate_public_url(target_url)
            if not ok:
                return False, {"error": error}
            try:
                page = await _fetch_page(self.plugin, target_url, limit)
            except (RuntimeError, TimeoutError, OSError) as exc:
                return False, {"error": _request_failure(exc, "网页提取")}
            result_url = target_url
        else:
            provider = "local_file"
            ok, path = _resolve_local_path(self.plugin, target_url)
            if not ok:
                return False, {"error": str(path)}
            assert isinstance(path, Path)
            try:
                content = await asyncio.to_thread(_read_local_page, path, limit)
            except UnicodeDecodeError:
                return False, {"error": "文件编码错误，需要 UTF-8 文本"}
            except OSError:
                return False, {"error": "读取本地文件失败"}
            page = _fetch_result(target_url, path.name, content, limit)
            result_url = str(path)

        result = {
            "action": "browser_fetch",
            "provider": provider,
            "extract_depth": extract_depth,
            "result_url": result_url,
            **page,
        }
        unsupported = [
            name
            for name, used in (
                ("extract_depth", extract_depth != "basic"),
                ("query", bool(query.strip())),
                ("chunks_per_source", bool(chunks_per_source)),
                ("include_images", include_images),
            )
            if used
        ]
        if unsupported:
            result["unsupported_options"] = unsupported
        return True, result


class LifeEngineBatchFetchTool(BaseTool):
    """并发读取公开网页，每次最多十个 URL。"""

    tool_name: str = "nucleus_batch_fetch"
    tool_description: str = (
        "批量读取公开网页的 Markdown 正文，每次最多 10 个网页。"
        "可单独指定每个网页返回正文的最长字符数。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        urls: Annotated[list[str], "要提取的网页 URL 列表（最多 10 个）"],
        extract_depth: Annotated[
            Literal["basic", "advanced"], "兼容字段，网页读取使用固定提取方式"
        ] = "basic",
        query: Annotated[str, "兼容字段，返回正文供调用者查询"] = "",
        max_chars_per_url: Annotated[
            int, "每个 URL 正文最大返回字符数（500-20000）"
        ] = 0,
    ) -> tuple[bool, dict[str, Any]]:
        url_list = [
            str(url or "").strip() for url in (urls or []) if str(url or "").strip()
        ]
        if not url_list:
            return False, {"error": "urls 不能为空"}
        if len(url_list) > 10:
            return False, {"error": f"单次最多 10 个 URL，收到 {len(url_list)} 个"}
        if extract_depth not in ("basic", "advanced"):
            return False, {"error": "extract_depth 必须是 basic 或 advanced"}

        valid_urls: dict[str, None] = {}
        errors: list[str] = []
        for index, url in enumerate(url_list, start=1):
            ok, error = _validate_public_url(url)
            if ok:
                valid_urls[url] = None
            else:
                errors.append(f"第 {index} 个 URL：{error}")
        if not valid_urls:
            return False, {"error": "无有效 URL", "details": errors}

        limit = (
            min(20000, max(500, max_chars_per_url)) if max_chars_per_url > 0 else 8000
        )
        pages, failures = await _fetch_pages(self.plugin, list(valid_urls), limit)
        output: dict[str, Any] = {
            "action": "batch_fetch",
            "provider": "deepseek",
            "requested": len(valid_urls),
            "succeeded": len(pages),
            "pages": pages,
            "failed_results": failures,
            "url_errors": errors,
        }
        unsupported = [
            name
            for name, used in (
                ("extract_depth", extract_depth != "basic"),
                ("query", bool(query.strip())),
            )
            if used
        ]
        if unsupported:
            output["unsupported_options"] = unsupported
        if not pages:
            output["error"] = "未提取到可用网页内容"
        return bool(pages), output


class LifeEngineDeepResearchTool(BaseTool):
    """搜索多个子查询，读取相关网页并返回研究材料。"""

    tool_name: str = "nucleus_deep_research"
    tool_description: str = (
        "并行搜索多个子查询，去重后读取相关网页。"
        "返回各查询结果、网页正文和失败信息供调用者综合。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        queries: Annotated[list[str], "搜索子查询列表（最多 6 个）"],
        search_depth: Annotated[
            Literal["basic", "advanced"], "basic 返回短摘要，advanced 返回长摘要"
        ] = "advanced",
        max_results_per_query: Annotated[int, "每个查询返回的搜索结果数（1-10）"] = 5,
        extract_top_n: Annotated[int, "选择前 N 个网页读取正文（0 表示不读取）"] = 3,
        max_chars_per_page: Annotated[
            int, "每个网页正文的最大返回字符数（1000-20000）"
        ] = 6000,
        time_range: Annotated[
            Literal["day", "week", "month", "year"] | None, "按发布时间筛选"
        ] = None,
    ) -> tuple[bool, dict[str, Any]]:
        query_list = [
            str(q or "").strip() for q in (queries or []) if str(q or "").strip()
        ]
        if not query_list:
            return False, {"error": "queries 不能为空"}
        if len(query_list) > 6:
            return False, {"error": f"最多 6 个子查询，收到 {len(query_list)} 个"}
        if search_depth not in ("basic", "advanced"):
            return False, {"error": "search_depth 必须是 basic 或 advanced"}

        count = max(1, min(10, max_results_per_query))
        top = max(0, min(10, extract_top_n))
        limit = (
            max(1000, min(20000, max_chars_per_page))
            if max_chars_per_page > 0
            else 6000
        )

        async def search(query: str) -> tuple[list[dict[str, Any]], str]:
            try:
                provider_query = _build_search_query(query, time_range)
                results = await _search_pages(
                    self.plugin,
                    provider_query,
                    count=count,
                    advanced=search_depth == "advanced",
                )
            except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
                return [], _request_failure(exc, "搜索")
            return results, ""

        responses = await asyncio.gather(*(search(query) for query in query_list))
        results_by_url: dict[str, dict[str, Any]] = {}
        summaries: list[dict[str, Any]] = []
        for query, (results, error) in zip(query_list, responses, strict=True):
            if error:
                summaries.append({"query": query, "error": error})
                continue
            summaries.append({"query": query, "result_count": len(results)})
            for result in results:
                url = result["url"]
                existing = results_by_url.get(url)
                if existing is None or result.get("score", 0) > existing.get(
                    "score", 0
                ):
                    results_by_url[url] = {**result, "source_query": query}
        ranked = sorted(
            results_by_url.values(), key=lambda item: item.get("score", 0), reverse=True
        )
        pages, failures = await _fetch_pages(
            self.plugin, [item["url"] for item in ranked[:top]], limit
        )
        output = {
            "action": "deep_research",
            "provider": "deepseek",
            "queries": query_list,
            "search_summaries": summaries,
            "total_unique_results": len(ranked),
            "search_results": ranked[:_MAX_RESULTS],
            "extracted_pages": pages,
            "extracted_count": len(pages),
            "failed_results": failures,
        }
        succeeded = any(not error for _, error in responses)
        if not succeeded:
            output["error"] = "全部搜索请求失败"
        return succeeded, output


class NucleusWebTool(BaseTool):
    """程序内转发 search/fetch/batch/research。

    不向 LLM 注册。``execute`` 使用 ``**kwargs``，公共 schema 生成器会丢掉
    可变参数，模型因此只能看到 ``action``，无法传入 ``url`` / ``query``。
    聊天、心跳和子代理必须调用 ``WEB_TOOLS`` 里的专用工具。
    """

    tool_name: str = "nucleus_web"
    tool_description: str = (
        "网络信息获取统一接口。\n\n"
        "action=search：搜索互联网（返回结果列表）\n"
        "action=fetch：提取单个网页正文\n"
        "action=batch：批量提取多个网页正文（最多 10 个 URL）\n"
        "action=research：深度研究（多查询搜索 + 提取 + 结构化材料包）\n\n"
        "典型流程：search → 看到感兴趣的结果 → fetch/batch 读取正文。\n"
        "复杂调研直接用 research（自动搜索 + 提取 + 去重）。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        action: Annotated[str, "操作：search/fetch/batch/research"] = "search",
        **kwargs: object,
    ) -> tuple[bool, Any]:
        action_value = str(action or "search").strip().lower()
        if action_value in ("search", "query", "find"):
            tool = LifeEngineWebSearchTool(plugin=self.plugin)
            return await tool.execute(**kwargs)  # type: ignore[arg-type]
        elif action_value in ("fetch", "read", "extract"):
            tool = LifeEngineBrowserFetchTool(plugin=self.plugin)
            return await tool.execute(**kwargs)  # type: ignore[arg-type]
        elif action_value in ("batch", "multi", "batch_fetch"):
            tool = LifeEngineBatchFetchTool(plugin=self.plugin)
            return await tool.execute(**kwargs)  # type: ignore[arg-type]
        elif action_value in ("research", "deep", "deep_research"):
            tool = LifeEngineDeepResearchTool(plugin=self.plugin)
            return await tool.execute(**kwargs)  # type: ignore[arg-type]
        return False, {
            "error": f"未知操作: {action_value}，可用: search/fetch/batch/research"
        }


WEB_TOOLS = [
    LifeEngineWebSearchTool,
    LifeEngineBrowserFetchTool,
]
