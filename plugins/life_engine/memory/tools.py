"""Search and project the subject’s memories with source and recall identity."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated, Any, List, Optional
from uuid import uuid4

from src.app.plugin_system.api import log_api
from src.app.plugin_system.base import BaseTool

from .lineage import MemoryBundle
from .recall_delivery import (
    DeliveredMemorySearchRef,
    MEMORY_SEARCH_RECALL_DELIVERY_KIND,
    MEMORY_SEARCH_RECALL_POLICY,
    PendingMemorySearchRecall,
    get_memory_search_recall_delivery_coordinator,
)
from .service import LifeMemoryService

logger = log_api.get_logger("life_engine.memory_tools")

MEMORY_SEARCH_PROJECTION_VERSION = "memory-search-projection-v2"
MEMORY_SEARCH_CORE_MAX_BYTES = 16 * 1024
MEMORY_SEARCH_EXPRESSION_MAX_BYTES = 64 * 1024
MEMORY_SEARCH_MAX_ITEM_EXCERPT_BYTES = 2 * 1024
MEMORY_SEARCH_MAX_LINK_GROUP_BYTES = 2 * 1024
_EXACT_DOCUMENT_FIELDS = (
    "file_path", "node_id", "document_id", "version_id", "document_revision",
    "binding_revision", "content_sha256", "file_ref",
)


def _exact_document_fields(value: Any) -> dict[str, Any]:
    """Carry declared mechanical references, never reconstruct old path lineage."""
    getter = value.get if isinstance(value, dict) else lambda key: getattr(value, key, None)
    fields = {key: getter(key) for key in _EXACT_DOCUMENT_FIELDS}
    return {
        key: item for key, item in fields.items()
        if item not in (None, "") and (
            fields.get("document_id") or key not in {"document_revision", "binding_revision"}
        )
    }


def _evidence_entity_ref(item: Any) -> str:
    """Stable selected document identity, preserving legacy entity refs as-is."""
    if item.kind == "document_evidence":
        document_id = _exact_document_fields(item.metadata).get("document_id")
        if document_id:
            return f"subject-file:{document_id}"
        return f"document:{item.record_id}"
    return f"{item.kind}:{item.record_id}"


def _bundle_primary_fields(bundle: MemoryBundle) -> dict[str, Any]:
    fields = {"primary_path": bundle.primary_path}
    for name in ("primary_node_id", "primary_document_id", "primary_version_id"):
        value = getattr(bundle, name, "")
        if value:
            fields[name] = value
    if fields.get("primary_document_id") and fields.get("primary_version_id"):
        fields["primary_file_ref"] = (
            f"subject-file:{fields['primary_document_id']}@{fields['primary_version_id']}"
        )
    return fields


def _partition_projection_links(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Page large same-content link sets without dropping any exact reference.

    Content hashes still deduplicate bytes. A content ref may recur on later
    pages with explicitly numbered link groups; only its association metadata
    is partitioned, with order and source semantics unchanged.
    """
    result = []
    for record in records:
        groups: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for link in record["links"]:
            if current and len(_canonical_json_bytes([*current, link])) > MEMORY_SEARCH_MAX_LINK_GROUP_BYTES:
                groups.append(current)
                current = []
            current.append(link)
        groups.append(current)
        for index, group in enumerate(groups):
            split = {**record, "links": group}
            if len(groups) > 1:
                split.update({"link_group_index": index, "link_group_count": len(groups)})
            result.append(split)
    return result


@dataclass(frozen=True, slots=True)
class _SearchRecallIdentity:
    """Runtime-bound identity shared by every page of one logical recall."""

    actor_consciousness_instance_id: str
    stream_scope: str
    source_occurrence_id: str
    recall_chain_id: str
    recorded_at: str


def _resolve_search_recall_identity(
    tool: BaseTool,
    *,
    binding: dict[str, Any],
) -> _SearchRecallIdentity | None:
    """Resolve an active actor and stable source turn for recall evidence.

    Search remains usable in isolated projection tests where the Life Engine
    registry is intentionally absent, but then no recall trace is staged.  In
    the running plugin the registry is present and binds every page to the
    actual active consciousness instance instead of the old ``life_engine``
    placeholder actor.
    """

    try:
        from ..service.registry import get_life_engine_service

        service = get_life_engine_service()
        if service is None:
            return None
        stream_scope = str(tool.get_current_stream_id() or "").strip()
        actor = str(service.resolve_consciousness_instance(stream_scope) or "").strip()
        instance = service.consciousness_registry.get(actor)
        if not actor or instance is None or not instance.is_active:
            return None
        source_occurrence_id = _search_source_occurrence(tool)
        material = json.dumps(
            binding,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        digest = hashlib.sha256(
            (
                actor
                + "\0"
                + stream_scope
                + "\0"
                + source_occurrence_id
                + "\0"
                + material
            ).encode("utf-8")
        ).hexdigest()
        return _SearchRecallIdentity(
            actor_consciousness_instance_id=actor,
            stream_scope=stream_scope,
            source_occurrence_id=source_occurrence_id,
            recall_chain_id=f"memory_search_recall:{digest}",
            recorded_at=_search_source_recorded_at(tool),
        )
    except (AttributeError, PermissionError, RuntimeError, ValueError):
        return None


def _search_source_occurrence(tool: BaseTool) -> str:
    """Return the exact source occurrence already bound to this tool call."""

    bound_occurrence = str(
        getattr(tool, "_life_source_occurrence_id", "") or ""
    ).strip()
    if bound_occurrence:
        return bound_occurrence

    message = getattr(tool, "trigger_message", None)
    extra = getattr(message, "extra", {}) or {}
    turn_scope = extra.get("life_turn_scope") if isinstance(extra, dict) else None
    turn_key = (
        str(turn_scope.get("turn_key") or "").strip()
        if isinstance(turn_scope, dict)
        else ""
    )
    if turn_key:
        return turn_key

    message_id = str(getattr(message, "message_id", "") or "").strip()
    if message_id:
        return message_id

    tool_call_id = str(getattr(tool, "_tool_call_id", "") or "").strip()
    if tool_call_id:
        return tool_call_id
    raise PermissionError("MemorySearchSourceOccurrenceRequired")


def _search_source_recorded_at(tool: BaseTool) -> str:
    """Return only a stable source timestamp; never invent recall history time."""

    value = getattr(tool, "_life_source_occurred_at", None)
    if value in (None, ""):
        value = getattr(getattr(tool, "trigger_message", None), "time", None)
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _utf8_prefix(value: str, max_bytes: int) -> str:
    budget = max(0, int(max_bytes))
    encoded = str(value or "").encode("utf-8")
    if len(encoded) <= budget:
        return str(value or "")
    return encoded[:budget].decode("utf-8", errors="ignore")


def _memory_search_budget(task_name: str) -> int:
    normalized = str(task_name or "").strip().lower()
    if normalized in {"expression", "life_chatter"}:
        return MEMORY_SEARCH_EXPRESSION_MAX_BYTES
    return MEMORY_SEARCH_CORE_MAX_BYTES


def _memory_search_tool_result_bytes(value: Any) -> int:
    """Measure the exact UTF-8 bytes emitted by ``ToolResult.to_text``."""

    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _encode_memory_search_continuation(state: dict[str, Any]) -> str:
    raw = _canonical_json_bytes(state)
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    checksum = hashlib.sha256(raw).hexdigest()[:16]
    return f"{body}.{checksum}"


def _decode_memory_search_continuation(token: str) -> dict[str, Any]:
    try:
        body, checksum = str(token or "").split(".", 1)
        padded = body + "=" * (-len(body) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if hashlib.sha256(raw).hexdigest()[:16] != checksum:
            raise ValueError("checksum mismatch")
        loaded = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("invalid memory search continuation") from exc
    if not isinstance(loaded, dict):
        raise ValueError("invalid memory search continuation payload")
    return loaded


class LifeEngineSearchMemoryTool(BaseTool):
    """语义检索 + 联想工具。"""

    tool_name: str = "nucleus_search_memory"
    tool_description: str = (
        "搜索记忆并触发联想。结合关键词和语义检索，找到相关的记忆。"
        "\n\n"
        "**何时使用：**\n"
        "- ✓ 想回忆「我之前对XX有过什么想法」\n"
        "- ✓ 搜索一个主题的所有相关记忆\n"
        "- ✓ 探索记忆之间的潜在联系\n"
        "\n"
        "**何时不用：**\n"
        "- ✗ 知道确切文件路径或固定版本引用 → 用 read(file_path=...)\n"
        "- ✗ 搜索文件中的具体关键词 → 用 grep\n"
        "\n"
        "**💡 联想结果怎么看：**\n"
        "- source='direct'：直接命中的记忆\n"
        "- source='associated'：通过关联路径联想到的，association_path 显示联想路线\n"
        "- memory_bundles：当前理解 + 历史轨迹 + 修正记录；旧记忆不会被删除，会作为演化证据保留\n"
        "- enable_association=false：关闭额外联想及记忆包的历史关系展开，保留直接检索证据\n"
        "\n"
        "**认识论边界：** search_mode 可自由描述本次回忆意图；相关性排名不等于事实置信度。"
        "第一人称见证表达爱莉如何经历，不自动证明其中的外部事实。\n\n"
        "**注意：** 搜索和联想是只读操作，不会自动增强激活强度或创建/强化关联边。"
    )
    chatter_allow: list[str] = ["life_engine_internal", "life_chatter"]

    def __init__(self, plugin):
        super().__init__(plugin)

    async def _get_service(self) -> LifeMemoryService:
        """获取记忆服务实例。"""
        from ..service import LifeEngineService

        service = LifeEngineService.get_instance()
        memory_service = None if service is None else service.memory_service
        if memory_service is None:
            raise RuntimeError("记忆服务未初始化")
        return memory_service

    def _result_budget(self) -> int:
        return _memory_search_budget(getattr(self, "_runtime_task_name", ""))

    @staticmethod
    def _projection_records(
        evidence_results: list[Any],
        bundles: list[MemoryBundle],
    ) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}

        def add_content(content: Any, link: dict[str, Any]) -> str:
            text = str(content or "")
            encoded = text.encode("utf-8")
            digest = hashlib.sha256(encoded).hexdigest()
            ref = f"memory-content:sha256:{digest}"
            record = records.setdefault(
                ref,
                {
                    "ref": ref,
                    "content": text,
                    "content_sha256": digest,
                    "original_bytes": len(encoded),
                    "links": [],
                },
            )
            link_identity = _sha256_json(link)
            if all(
                _sha256_json(existing) != link_identity
                for existing in record["links"]
            ):
                record["links"].append(link)
            return ref

        for item in evidence_results:
            entity_ref = _evidence_entity_ref(item)
            add_content(
                item.content,
                {
                    "link_type": "evidence",
                    "entity_ref": entity_ref,
                    "record_id": item.record_id,
                    **_exact_document_fields(item.metadata),
                    "kind": item.kind,
                    "rank_score": round(float(item.rank_score), 6),
                    "confidence": item.confidence,
                    "source": item.source,
                    "valid_from": item.valid_from,
                    "valid_to": item.valid_to,
                    "recorded_at": item.recorded_at,
                    "stream_scope": item.stream_scope,
                    "visibility": item.visibility,
                    "status": item.status,
                    "provenance_count": len(item.provenance),
                    "provenance_sha256": _sha256_json(list(item.provenance)),
                    "metadata_bytes": len(_canonical_json_bytes(item.metadata)),
                    "metadata_sha256": _sha256_json(item.metadata),
                },
            )

        for bundle_index, bundle in enumerate(bundles):
            primary = _bundle_primary_fields(bundle)
            bundle_id = (
                "memory-bundle:"
                + _sha256_json({"ordinal": bundle_index, **primary})
            )
            if bundle.current_understanding:
                add_content(
                    bundle.current_understanding,
                    {
                        "link_type": "bundle_current",
                        "bundle_id": bundle_id,
                        **primary,
                    },
                )
            for index, item in enumerate(bundle.evidence):
                relation_reason_ref = ""
                if item.relation_reason:
                    relation_reason_ref = add_content(
                        item.relation_reason,
                        {
                            "link_type": "bundle_relation_reason",
                            "bundle_id": bundle_id,
                            **primary,
                            **_exact_document_fields(item),
                            "ordinal": index,
                            "file_path": item.file_path,
                        },
                    )
                add_content(
                    item.snippet,
                    {
                        "link_type": "bundle_evidence",
                        "bundle_id": bundle_id,
                        **primary,
                        **_exact_document_fields(item),
                        "ordinal": index,
                        "file_path": item.file_path,
                        "title": item.title,
                        "relevance": round(float(item.relevance), 3),
                        "source": item.source,
                        "relation": item.relation,
                        "relation_reason_ref": relation_reason_ref,
                        "exists": bool(item.exists),
                    },
                )
            for index, item in enumerate(bundle.history_trace):
                reason_ref = ""
                if item.reason:
                    reason_ref = add_content(
                        item.reason,
                        {
                            "link_type": "bundle_history_reason",
                            "bundle_id": bundle_id,
                            **primary,
                            **_exact_document_fields(item),
                            "ordinal": index,
                            "file_path": item.file_path,
                        },
                    )
                add_content(
                    item.snippet,
                    {
                        "link_type": "bundle_history",
                        "bundle_id": bundle_id,
                        **primary,
                        **_exact_document_fields(item),
                        "ordinal": index,
                        "direction": item.direction,
                        "relation": item.relation,
                        "file_path": item.file_path,
                        "title": item.title,
                        "reason_ref": reason_ref,
                        "exists": bool(item.exists),
                    },
                )
            for index, item in enumerate(bundle.corrections):
                add_content(
                    item.message,
                    {
                        "link_type": "bundle_correction",
                        "bundle_id": bundle_id,
                        **primary,
                        "ordinal": index,
                        "topic": item.topic,
                        "source": item.source,
                        "created_at": item.created_at,
                    },
                )
            if bundle.uncertainty:
                add_content(
                    bundle.uncertainty,
                    {
                        "link_type": "bundle_uncertainty",
                        "bundle_id": bundle_id,
                        **primary,
                    },
                )
        return _partition_projection_links(list(records.values()))

    @staticmethod
    def _project_record(
        record: dict[str, Any],
        *,
        delivery: str,
        excerpt_bytes: int = 0,
    ) -> dict[str, Any]:
        projected = {
            "ref": record["ref"],
            "content_sha256": record["content_sha256"],
            "original_bytes": int(record["original_bytes"]),
            "delivery": delivery,
            "links": list(record["links"]),
        }
        for key in ("link_group_index", "link_group_count"):
            if key in record:
                projected[key] = record[key]
        if delivery == "full":
            projected["content"] = record["content"]
            projected["delivered_content_bytes"] = int(record["original_bytes"])
        elif delivery == "excerpt":
            excerpt = _utf8_prefix(record["content"], excerpt_bytes)
            projected["content"] = excerpt
            projected["delivered_content_bytes"] = len(excerpt.encode("utf-8"))
        else:
            projected["delivered_content_bytes"] = 0
        return projected

    @staticmethod
    def _projection_indexes(
        items: list[dict[str, Any]],
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        evidence: list[dict[str, Any]] = []
        direct: list[dict[str, Any]] = []
        associated: list[dict[str, Any]] = []
        bundles: dict[str, dict[str, Any]] = {}
        for item in items:
            content_ref = str(item["ref"])
            delivery = str(item["delivery"])
            for link in item["links"]:
                kind = str(link.get("link_type") or "")
                projected_link = {
                    key: value
                    for key, value in link.items()
                    if key != "link_type"
                }
                projected_link.update(
                    {
                        "content_ref": content_ref,
                        "content_delivery": delivery,
                    }
                )
                if kind == "evidence":
                    evidence.append(projected_link)
                    continue
                bundle_id = str(link.get("bundle_id") or "")
                if not bundle_id:
                    continue
                bundle = bundles.setdefault(
                    bundle_id,
                    {
                        "bundle_id": bundle_id,
                        "primary_path": str(link.get("primary_path") or ""),
                        "current_refs": [],
                        "evidence_refs": [],
                        "history_refs": [],
                        "correction_refs": [],
                        "uncertainty_refs": [],
                        "relation_reason_refs": [],
                    },
                )
                if link.get("primary_path") and not bundle["primary_path"]:
                    bundle["primary_path"] = str(link["primary_path"])
                for key in (
                    "primary_node_id", "primary_document_id", "primary_version_id", "primary_file_ref"
                ):
                    if link.get(key):
                        bundle[key] = link[key]
                if kind == "bundle_current":
                    bundle["current_refs"].append(content_ref)
                elif kind == "bundle_evidence":
                    relation = dict(projected_link)
                    bundle["evidence_refs"].append(content_ref)
                    if str(link.get("source") or "") == "associated":
                        associated.append(relation)
                    else:
                        direct.append(relation)
                elif kind == "bundle_history":
                    bundle["history_refs"].append(content_ref)
                elif kind == "bundle_correction":
                    bundle["correction_refs"].append(content_ref)
                elif kind == "bundle_uncertainty":
                    bundle["uncertainty_refs"].append(content_ref)
                elif kind in {"bundle_relation_reason", "bundle_history_reason"}:
                    bundle["relation_reason_refs"].append(content_ref)
        return evidence, direct, associated, list(bundles.values())

    @classmethod
    def _projection_payload(
        cls,
        *,
        query: str,
        mode: str,
        stream_scope: str | None,
        valid_at: str,
        recorded_as_of: str,
        episode: Any,
        trace_available: bool,
        recall_delivery_binding: dict[str, Any] | None,
        items: list[dict[str, Any]],
        total_evidence: int,
        budget: int,
        frontier_sha256: str,
        original_items: int,
        original_bytes: int,
        omitted_items: int,
        truncated: bool,
        continuation: str,
    ) -> dict[str, Any]:
        evidence, direct, associated, bundles = cls._projection_indexes(items)
        return {
            "action": "search_memory",
            "query": query,
            "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
            "direct_results": direct,
            "associated_results": associated,
            "memory_bundles": bundles,
            "search_mode": mode,
            "stream_scope": stream_scope,
            "valid_at": valid_at,
            "recorded_as_of": recorded_as_of,
            "recall_episode": {
                "episode_id": episode.episode_id,
                "policy_version": episode.policy_version,
                "random_seed": episode.random_seed,
                "context_key": episode.context_key,
                "recall_chain_id": str(
                    getattr(episode, "recall_chain_id", "") or ""
                ),
                "consciousness_instance_id": str(
                    getattr(episode, "consciousness_instance_id", "") or ""
                ),
                "source_occurrence_id": str(
                    getattr(episode, "source_occurrence_id", "") or ""
                ),
                "persisted": False,
                "trace_state": (
                    "pending_exact_tool_result_delivery"
                    if trace_available and recall_delivery_binding
                    else "unavailable"
                ),
            },
            "recall_delivery_binding": recall_delivery_binding,
            "evidence_results": evidence,
            "canonical_items": items,
            "total_found": total_evidence,
            "projection_version": MEMORY_SEARCH_PROJECTION_VERSION,
            "frontier_sha256": frontier_sha256,
            "budget_bytes": budget,
            "original_bytes": original_bytes,
            "original_items": original_items,
            "delivered_bytes": 0,
            "delivered_items": len(items),
            "omitted_bytes": 0,
            "omitted_items": omitted_items,
            "truncated": truncated,
            "continuation": continuation,
        }

    @staticmethod
    def _finalize_projection_bytes(
        payload: dict[str, Any],
        *,
        original_bytes: int,
        force_no_omission: bool = False,
    ) -> dict[str, Any]:
        finalized = dict(payload)
        finalized["delivered_bytes"] = 0
        finalized["omitted_bytes"] = 0
        for _ in range(32):
            actual = _memory_search_tool_result_bytes(finalized)
            omitted = 0 if force_no_omission else max(
                0,
                int(original_bytes) - actual,
            )
            if (
                int(finalized["delivered_bytes"]) == actual
                and int(finalized["omitted_bytes"]) == omitted
            ):
                return finalized
            finalized["delivered_bytes"] = actual
            finalized["omitted_bytes"] = omitted
        raise RuntimeError("memory search projection byte accounting did not converge")

    @staticmethod
    def _delivered_entity_refs(items: list[dict[str, Any]]) -> tuple[str, ...]:
        """Return only evidence refs visibly projected on this exact page."""

        evidence, _direct, _associated, _bundles = (
            LifeEngineSearchMemoryTool._projection_indexes(items)
        )
        return tuple(
            dict.fromkeys(
                str(item.get("entity_ref") or "").strip()
                for item in evidence
                if str(item.get("entity_ref") or "").strip()
            )
        )

    @staticmethod
    def _recall_delivery_binding(
        *,
        delivery_id: str,
        recall_chain_id: str,
        episode_id: str,
        page_offset: int,
        delivered_refs: tuple[str, ...],
    ) -> dict[str, Any] | None:
        """Build the compact binding that is itself inside the byte budget."""

        if not delivery_id or not delivered_refs:
            return None
        refs_bytes = json.dumps(
            list(delivered_refs),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return {
            "kind": MEMORY_SEARCH_RECALL_DELIVERY_KIND,
            "delivery_id": delivery_id,
            "recall_chain_id": recall_chain_id,
            "episode_id": episode_id,
            "page_offset": int(page_offset),
            "delivered_ref_count": len(delivered_refs),
            "delivered_refs_sha256": hashlib.sha256(refs_bytes).hexdigest(),
        }

    async def execute(
        self,
        query: Annotated[str, "搜索问题"],
        top_k: Annotated[int, "返回数量"] = 5,
        enable_association: Annotated[
            bool, "是否显式启用额外联想与记忆包历史关系展开；默认 false 保留直接检索证据，增强可达性不代表真值或收益"
        ] = False,
        file_types: Annotated[Optional[List[str]], "限定文件类型"] = None,
        time_range_days: Annotated[int, "时间范围（天），0=不限"] = 0,
        search_mode: Annotated[
            str,
            "自由描述这次回忆想寻找什么；不会被代码归入固定认知类别",
        ] = "",
        stream_scope: Annotated[
            Optional[str],
            "可见的聊天流范围；不提供时不跨流读取私有见证",
        ] = None,
        valid_at: Annotated[
            str,
            "查询现实世界中哪个时点有效的主张；ISO 8601，留空表示不限",
        ] = "",
        recorded_as_of: Annotated[
            str,
            "查询系统在何时已经知道的记录；ISO 8601，留空表示当前",
        ] = "",
        continuation: Annotated[
            str,
            "可选；上一页返回的稳定 continuation。查询或结果前沿变化时会显式失败。",
        ] = "",
    ) -> tuple[bool, dict[str, Any]]:
        """执行记忆搜索。"""
        if not query or not query.strip():
            return False, {"error": "query 不能为空"}

        mode = str(search_mode or "").strip()
        normalized_query = query.strip()
        query_sha256 = hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()
        budget = self._result_budget()
        recall_binding = {
            "query_sha256": query_sha256,
            "search_mode": mode,
            "stream_scope": str(stream_scope or ""),
            "valid_at": str(valid_at or ""),
            "recorded_as_of": str(recorded_as_of or ""),
            "file_types": sorted(str(item) for item in (file_types or [])),
            "time_range_days": int(time_range_days),
            "top_k": int(top_k),
            "enable_association": bool(enable_association),
        }
        recall_identity = _resolve_search_recall_identity(
            self,
            binding=recall_binding,
        )
        continuation_state: dict[str, Any] | None = None
        if continuation:
            try:
                continuation_state = _decode_memory_search_continuation(continuation)
            except ValueError as exc:
                return False, {"error": str(exc)}
            if (
                continuation_state.get("version") != MEMORY_SEARCH_PROJECTION_VERSION
                or continuation_state.get("query_sha256") != query_sha256
                or int(continuation_state.get("budget_bytes") or 0) != budget
            ):
                return False, {"error": "memory search continuation does not match this query/task"}
            continuation_trace_bound = bool(
                continuation_state.get("trace_bound", False)
            )
            if continuation_trace_bound and recall_identity is not None:
                if any(
                    (
                        str(continuation_state.get("recall_chain_id") or "")
                        != recall_identity.recall_chain_id,
                        str(
                            continuation_state.get(
                                "actor_consciousness_instance_id"
                            )
                            or ""
                        )
                        != recall_identity.actor_consciousness_instance_id,
                        str(continuation_state.get("source_occurrence_id") or "")
                        != recall_identity.source_occurrence_id,
                        str(continuation_state.get("trace_stream_scope") or "")
                        != recall_identity.stream_scope,
                    )
                ):
                    return False, {
                        "error": (
                            "memory search continuation does not match the active "
                            "consciousness/source occurrence"
                        )
                    }
            elif not continuation_trace_bound:
                # A page chain that began without a provable actor never starts
                # emitting durable traces halfway through pagination.
                recall_identity = None

        try:
            service = await self._get_service()

            effective_stream = str(
                stream_scope or self.get_current_stream_id() or ""
            )
            trace_stream_scope = (
                recall_identity.stream_scope
                if recall_identity is not None
                else str(
                    (continuation_state or {}).get("trace_stream_scope") or ""
                )
            )
            context_key = "/".join(
                item for item in ("life_engine", trace_stream_scope or effective_stream) if item
            )
            chain_id = (
                str((continuation_state or {}).get("recall_chain_id") or "").strip()
                if continuation_state is not None
                else (
                    recall_identity.recall_chain_id
                    if recall_identity is not None
                    else ""
                )
            )
            if chain_id:
                episode_id = "recall_" + hashlib.sha256(
                    f"episode\0{chain_id}".encode("utf-8")
                ).hexdigest()
                initial_seed = int(
                    hashlib.sha256(chain_id.encode("utf-8")).hexdigest()[:16],
                    16,
                ) & ((1 << 63) - 1)
            else:
                episode_id = str(
                    (continuation_state or {}).get("episode_id") or ""
                ).strip() or f"unpersisted_recall_{uuid4().hex}"
                initial_seed = uuid4().int & ((1 << 63) - 1)
            retrieval_seed = (
                int(continuation_state.get("random_seed") or 0)
                if continuation_state is not None
                else initial_seed
            )
            if chain_id and retrieval_seed != initial_seed:
                return False, {
                    "error": "memory search continuation random seed is invalid"
                }
            if continuation_state is not None and str(
                continuation_state.get("episode_id") or ""
            ) != episode_id:
                return False, {
                    "error": "memory search continuation episode identity is invalid"
                }
            recorded_at = (
                str(continuation_state.get("recorded_at") or "").strip()
                if continuation_state is not None
                else (
                    recall_identity.recorded_at
                    if recall_identity is not None
                    else ""
                )
            )
            trace_available = bool(
                recall_identity is not None
                and chain_id
                and recorded_at
                and bool(
                    (continuation_state or {}).get("trace_bound", True)
                )
            )
            episode = SimpleNamespace(
                episode_id=episode_id,
                policy_version=MEMORY_SEARCH_RECALL_POLICY,
                random_seed=retrieval_seed,
                context_key=context_key,
                recall_chain_id=chain_id,
                consciousness_instance_id=(
                    recall_identity.actor_consciousness_instance_id
                    if trace_available and recall_identity is not None
                    else ""
                ),
                source_occurrence_id=(
                    recall_identity.source_occurrence_id
                    if trace_available and recall_identity is not None
                    else ""
                ),
            )
            expand_associations = getattr(
                service,
                "expand_living_document_associations",
                None,
            )
            document_results = await service.search_memory(
                normalized_query,
                top_k=top_k,
                # The canonical living ledger owns new relation/co-recall
                # expansion.  Legacy weighted edges remain read-only and are
                # used only by older services that do not expose that Port.
                enable_association=(
                    bool(enable_association) and not callable(expand_associations)
                ),
                file_types=file_types,
                time_range_days=time_range_days,
                return_bundles=False,
            )
            if bool(enable_association) and callable(expand_associations):
                document_results = await expand_associations(
                    document_results,
                    context_key=context_key,
                    random_seed=retrieval_seed,
                    limit=max(0, int(top_k)),
                )
            build_bundles = getattr(service, "build_memory_bundles", None)
            bundles = (
                await build_bundles(
                    query=normalized_query,
                    results=document_results,
                    top_k=top_k,
                )
                if bool(enable_association) and callable(build_bundles)
                else []
            )
            evidence_search = service.search_evidence_aware
            evidence_kwargs: dict[str, Any] = {
                "mode": mode,
                "top_k": top_k,
                "stream_scope": stream_scope,
                "enable_association": enable_association,
                "valid_at": valid_at,
                "recorded_as_of": recorded_as_of,
            }
            parameters = inspect.signature(evidence_search).parameters
            if "document_results" in parameters or any(
                item.kind is inspect.Parameter.VAR_KEYWORD
                for item in parameters.values()
            ):
                evidence_kwargs["document_results"] = document_results
            if "association_context_key" in parameters or any(
                item.kind is inspect.Parameter.VAR_KEYWORD
                for item in parameters.values()
            ):
                evidence_kwargs["association_context_key"] = context_key
                evidence_kwargs["association_random_seed"] = retrieval_seed
            evidence_results = await evidence_search(normalized_query, **evidence_kwargs)

            records = self._projection_records(evidence_results, bundles)
            frontier_sha256 = _sha256_json(
                [
                    {
                        "ref": record["ref"],
                        "links_sha256": _sha256_json(record["links"]),
                    }
                    for record in records
                ]
            )
            if continuation_state is not None and (
                continuation_state.get("frontier_sha256") != frontier_sha256
                or int(continuation_state.get("random_seed") or 0) != retrieval_seed
            ):
                return False, {"error": "memory search continuation frontier changed"}
            offset = (
                int(continuation_state.get("offset") or 0)
                if continuation_state is not None
                else 0
            )
            if offset < 0 or offset > len(records):
                return False, {"error": "memory search continuation offset is invalid"}

            trace_capable = all(
                callable(getattr(service, name, None))
                for name in (
                    "begin_memory_recall",
                    "append_memory_recall_events",
                    "append_memory_corecall",
                )
            )
            trace_available = bool(trace_available and trace_capable)
            recall_delivery_id = ""
            if trace_available and recall_identity is not None and evidence_results:
                delivery_material = (
                    chain_id
                    + "\0"
                    + frontier_sha256
                    + "\0"
                    + str(offset)
                )
                delivery_digest = hashlib.sha256(
                    delivery_material.encode("utf-8")
                ).hexdigest()
                recall_delivery_id = f"memory_search_delivery:{delivery_digest}"

            projection_episode = SimpleNamespace(
                episode_id=episode.episode_id,
                policy_version=episode.policy_version,
                random_seed=retrieval_seed,
                context_key=episode.context_key,
                recall_chain_id=chain_id,
                consciousness_instance_id=episode.consciousness_instance_id,
                source_occurrence_id=episode.source_occurrence_id,
            )
            full_items = [
                self._project_record(record, delivery="full")
                for record in records
            ]
            full_delivery_binding = self._recall_delivery_binding(
                delivery_id=recall_delivery_id,
                recall_chain_id=chain_id,
                episode_id=episode_id,
                page_offset=offset,
                delivered_refs=self._delivered_entity_refs(full_items),
            )
            original_bytes = 0
            for _ in range(12):
                original_payload = self._projection_payload(
                    query=normalized_query,
                    mode=mode,
                    stream_scope=stream_scope,
                    valid_at=valid_at,
                    recorded_as_of=recorded_as_of,
                    episode=projection_episode,
                    trace_available=trace_available,
                    recall_delivery_binding=full_delivery_binding,
                    items=full_items,
                    total_evidence=len(evidence_results),
                    budget=budget,
                    frontier_sha256=frontier_sha256,
                    original_items=len(records),
                    original_bytes=original_bytes,
                    omitted_items=0,
                    truncated=False,
                    continuation="",
                )
                original_payload = self._finalize_projection_bytes(
                    original_payload,
                    original_bytes=original_bytes,
                    force_no_omission=True,
                )
                measured = int(original_payload["delivered_bytes"])
                if measured == original_bytes:
                    break
                original_bytes = measured

            selected_items: list[dict[str, Any]] = []
            final_payload: dict[str, Any] | None = None
            for index in range(offset, len(records)):
                record = records[index]
                variants = [self._project_record(record, delivery="full")]
                if int(record["original_bytes"]) > MEMORY_SEARCH_MAX_ITEM_EXCERPT_BYTES:
                    variants.append(
                        self._project_record(
                            record,
                            delivery="excerpt",
                            excerpt_bytes=MEMORY_SEARCH_MAX_ITEM_EXCERPT_BYTES,
                        )
                    )
                variants.append(self._project_record(record, delivery="ref"))
                accepted: tuple[dict[str, Any], dict[str, Any]] | None = None
                for variant in variants:
                    candidate_items = [*selected_items, variant]
                    candidate_offset = index + 1
                    candidate_continuation = ""
                    if candidate_offset < len(records):
                        candidate_continuation = _encode_memory_search_continuation(
                            {
                                "version": MEMORY_SEARCH_PROJECTION_VERSION,
                                "query_sha256": query_sha256,
                                "frontier_sha256": frontier_sha256,
                                "offset": candidate_offset,
                                "random_seed": retrieval_seed,
                                "budget_bytes": budget,
                                "recall_chain_id": chain_id,
                                "episode_id": episode_id,
                                "trace_bound": trace_available,
                                "actor_consciousness_instance_id": (
                                    recall_identity.actor_consciousness_instance_id
                                    if trace_available and recall_identity is not None
                                    else ""
                                ),
                                "source_occurrence_id": (
                                    recall_identity.source_occurrence_id
                                    if trace_available and recall_identity is not None
                                    else ""
                                ),
                                "trace_stream_scope": trace_stream_scope,
                                "recorded_at": recorded_at,
                            }
                        )
                    candidate_delivery_binding = self._recall_delivery_binding(
                        delivery_id=recall_delivery_id,
                        recall_chain_id=chain_id,
                        episode_id=episode_id,
                        page_offset=offset,
                        delivered_refs=self._delivered_entity_refs(candidate_items),
                    )
                    candidate_payload = self._projection_payload(
                        query=normalized_query,
                        mode=mode,
                        stream_scope=stream_scope,
                        valid_at=valid_at,
                        recorded_as_of=recorded_as_of,
                        episode=projection_episode,
                        trace_available=trace_available,
                        recall_delivery_binding=candidate_delivery_binding,
                        items=candidate_items,
                        total_evidence=len(evidence_results),
                        budget=budget,
                        frontier_sha256=frontier_sha256,
                        original_items=len(records),
                        original_bytes=original_bytes,
                        omitted_items=len(records) - candidate_offset,
                        truncated=(
                            candidate_offset < len(records)
                            or any(
                                str(item["delivery"]) != "full"
                                for item in candidate_items
                            )
                        ),
                        continuation=candidate_continuation,
                    )
                    candidate_payload = self._finalize_projection_bytes(
                        candidate_payload,
                        original_bytes=original_bytes,
                    )
                    if int(candidate_payload["delivered_bytes"]) <= budget:
                        accepted = variant, candidate_payload
                        break
                if accepted is None:
                    break
                selected_items.append(accepted[0])
                final_payload = accepted[1]

            if final_payload is None:
                if records and offset < len(records):
                    return False, {"error": "memory search projection budget cannot fit one ref"}
                final_payload = self._projection_payload(
                    query=normalized_query,
                    mode=mode,
                    stream_scope=stream_scope,
                    valid_at=valid_at,
                    recorded_as_of=recorded_as_of,
                    episode=projection_episode,
                    trace_available=False,
                    recall_delivery_binding=None,
                    items=[],
                    total_evidence=len(evidence_results),
                    budget=budget,
                    frontier_sha256=frontier_sha256,
                    original_items=len(records),
                    original_bytes=original_bytes,
                    omitted_items=0,
                    truncated=False,
                    continuation="",
                )
                final_payload = self._finalize_projection_bytes(
                    final_payload,
                    original_bytes=original_bytes,
                )

            delivered_evidence: dict[str, list[dict[str, Any]]] = {}
            for item in final_payload["evidence_results"]:
                delivered_evidence.setdefault(str(item["entity_ref"]), []).append(item)
            if _memory_search_tool_result_bytes(final_payload) > budget:
                return False, {"error": "memory search projection exceeded hard budget"}

            delivery_binding = final_payload.get("recall_delivery_binding")
            if (
                trace_available
                and recall_identity is not None
                and isinstance(delivery_binding, dict)
            ):
                delivered_refs: list[DeliveredMemorySearchRef] = []
                seen_refs: set[str] = set()
                for evidence_item in evidence_results:
                    entity_ref = _evidence_entity_ref(evidence_item)
                    projections = delivered_evidence.get(entity_ref)
                    if not projections or entity_ref in seen_refs:
                        continue
                    projection = projections[0]
                    exact_versions = []
                    for visible in projections:
                        exact = _exact_document_fields(visible)
                        if exact and exact not in exact_versions:
                            exact_versions.append(exact)
                    exact_metadata = exact_versions[0] if len(exact_versions) == 1 else {}
                    if len(exact_versions) > 1:
                        exact_metadata = {"subject_file_versions": exact_versions}
                    seen_refs.add(entity_ref)
                    delivered_refs.append(
                        DeliveredMemorySearchRef(
                            entity_ref=entity_ref,
                            source=str(evidence_item.source or "memory_search"),
                            ordinal=len(delivered_refs),
                            metadata={
                                **exact_metadata,
                                "rank_score": float(evidence_item.rank_score),
                                "rank_is_not_truth": True,
                                "content_delivery": str(
                                    projection.get("content_delivery") or "ref"
                                ),
                                "content_ref": str(
                                    projection.get("content_ref") or ""
                                ),
                            },
                        )
                    )
                if delivered_refs:
                    get_memory_search_recall_delivery_coordinator().register(
                        PendingMemorySearchRecall(
                            delivery_id=str(delivery_binding["delivery_id"]),
                            recall_chain_id=chain_id,
                            episode_id=episode_id,
                            consciousness_instance_id=(
                                recall_identity.actor_consciousness_instance_id
                            ),
                            stream_scope=recall_identity.stream_scope,
                            source_occurrence_id=(
                                recall_identity.source_occurrence_id
                            ),
                            recorded_at=recorded_at,
                            query=normalized_query,
                            retrieval_intent=mode,
                            context_key=context_key,
                            random_seed=retrieval_seed,
                            frontier_sha256=frontier_sha256,
                            page_offset=offset,
                            delivered_refs=tuple(delivered_refs),
                            search_context=dict(recall_binding),
                            recall=service,
                        )
                    )
            return True, final_payload

        except Exception as e:
            logger.error(f"记忆搜索失败: {e}", exc_info=True)
            return False, {"error": f"搜索失败: {e}"}


MEMORY_TOOLS = [LifeEngineSearchMemoryTool]
