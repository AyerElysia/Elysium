"""Automatic compaction archives exact closed history and protects the live tail."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.life_engine.core import chatter as chatter_core
from plugins.life_engine.core import context_stewardship as stewardship
from plugins.life_engine.core.chatter import LifeChatter
from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service import core as heartbeat_service
from plugins.life_engine.service.heartbeat_rolling import (
    load_heartbeat_rolling,
    save_heartbeat_rolling,
    snapshot_dict,
)
from src.kernel.llm import ROLE, LLMPayload, ReasoningText, Text, ToolCall, ToolResult
from src.kernel.llm.context import LLMContextManager
from src.kernel.llm.policy.base import ModelStep
from test.plugins.life_engine.test_service import (
    _append_session_message,
    _heartbeat_result,
    _heartbeat_raw_position,
    _make_service,
)

_SUMMARY = "保留的真实线索与先前决策。"
_SUMMARY_ENVELOPE = f"<continuity_text>\n{_SUMMARY}\n</continuity_text>"


def _payloads() -> list[LLMPayload]:
    call = ToolCall(
        id="old-tool",
        name="fixture-read",
        args={"filename": "old.txt", "positions": [1, 2]},
    )
    result = ToolResult(
        call_id=call.id,
        name=call.name,
        value={"content": "带有空格的旧原文  \n" + "细节" * 200},
    )
    return [
        LLMPayload(ROLE.SYSTEM, Text("常驻系统提示词")),
        LLMPayload(ROLE.USER, Text("旧真实输入一  \r\n" + "历史" * 1200)),
        LLMPayload(ROLE.ASSISTANT, [ReasoningText("旧推理"), call]),
        LLMPayload(ROLE.TOOL_RESULT, result),
        LLMPayload(ROLE.ASSISTANT, Text("旧回复 " + "历史" * 1200)),
        LLMPayload(ROLE.USER, Text("旧真实输入二 " + "经验" * 1200)),
        LLMPayload(ROLE.ASSISTANT, Text("旧回复二 " + "经验" * 1200)),
        LLMPayload(ROLE.USER, Text("最近真实输入")),
        LLMPayload(ROLE.ASSISTANT, Text("最近真实回复")),
        LLMPayload(ROLE.USER, Text("仍待处理的精确输入  \r\n")),
    ]


class _SummaryResponse:
    def __init__(self, message: str) -> None:
        self.message = message
        self.content = message
        self.call_list = []
        self.final_request_id = "fixture-compactor-request"
        self.final_attempt_id = "fixture-compactor-attempt"

    def __await__(self):
        async def done():
            return self.message

        return done().__await__()


class _SummaryRequest:
    def __init__(self, *args, **kwargs) -> None:
        del args, kwargs
        self.payloads = []
        self.context_manager = LLMContextManager()
        self.requests: list[list[LLMPayload]] = []
        self.error = None
        self.summary = _SUMMARY_ENVELOPE

    def add_payload(self, payload: LLMPayload) -> None:
        self.payloads = self.context_manager.add_payload(self.payloads, payload)

    async def send(self, **_kwargs) -> _SummaryResponse:
        self.requests.append(deepcopy(self.payloads))
        if self.error:
            raise self.error
        return _SummaryResponse(self.summary)


async def _prepare(payloads, tmp_path, runtime, **overrides):
    return await stewardship.prepare_managed_context_compaction(
        payloads,
        **{
            "actor_consciousness_instance_id": "chat_global",
            "runtime_key": runtime,
            "task_name": "fixture-compaction",
            "model_set": [{"model_identifier": "fixture", "max_context": 64_000}],
            "token_model_identifier": "fixture",
            "keep_recent_tokens": sum(
                stewardship.count_payload_tokens(group, model_identifier="fixture")
                for group in (payloads[-3:-1], payloads[-1:])
            ),
            "max_checkpoint_bytes": 16384,
            "workspace_path": str(tmp_path),
            "service": None,
            **overrides,
        },
    )


def _single_old_group_budget(payloads: list[LLMPayload]) -> int:
    plan = stewardship._plan_managed_compaction(
        payloads,
        token_model_identifier="fixture",
        keep_recent_tokens=0,
    )
    assert plan is not None
    system = payloads[0].content[0]
    assert isinstance(system, Text)
    return stewardship.count_payload_tokens(
        [
            LLMPayload(
                ROLE.SYSTEM,
                Text(system.text + "\n\n" + stewardship._AUTHOR_INSTRUCTIONS),
            ),
            LLMPayload(
                ROLE.USER,
                Text(stewardship._render_managed_authoring_input(plan, group_count=1)),
            ),
        ],
        model_identifier="fixture",
    )


async def test_author_budget_releases_only_the_oldest_fitting_group(
    tmp_path, monkeypatch
):
    request = _SummaryRequest()
    monkeypatch.setattr(stewardship, "LLMRequest", lambda *a, **k: request)
    payloads = _payloads()
    budget = _single_old_group_budget(payloads)
    reserved = 512
    model = {
        "model_identifier": "fixture",
        "max_context": budget + reserved,
        "max_tokens": reserved,
    }
    prepared = await _prepare(
        payloads,
        tmp_path,
        stewardship.CHATTER_RUNTIME_KEY,
        keep_recent_tokens=0,
        model_set=[model],
    )
    assert prepared is not None
    assert len(request.requests) == 1
    assert (
        stewardship.count_payload_tokens(
            request.requests[0],
            model_identifier="fixture",
        )
        == budget
    )
    assert len(prepared.released_groups) == 1
    assert prepared.payloads[-5:] == payloads[5:]
    assert "旧真实输入二" not in str(request.requests[0])
    assert "旧真实输入二" in str(prepared.payloads)


async def test_oldest_author_group_over_budget_starts_no_request(tmp_path, monkeypatch):
    request = AsyncMock()
    monkeypatch.setattr(stewardship, "LLMRequest", request)
    payloads = _payloads()
    model = {
        "model_identifier": "fixture",
        "max_context": _single_old_group_budget(payloads) - 1,
    }
    with pytest.raises(stewardship.ContextStewardshipError, match="oldest closed"):
        await _prepare(
            payloads,
            tmp_path,
            stewardship.CHATTER_RUNTIME_KEY,
            keep_recent_tokens=0,
            model_set=[model],
        )
    request.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_compaction_cooldown_identity_ignores_append_only_tail_growth():
    payloads = _payloads()
    options = {"token_model_identifier": "fixture", "keep_recent_tokens": 0}
    original_plan = stewardship._plan_managed_compaction(payloads, **options)
    grown_payloads = [*payloads, LLMPayload(ROLE.USER, Text("又收到一条新消息"))]
    grown_plan = stewardship._plan_managed_compaction(grown_payloads, **options)
    assert original_plan is not None and grown_plan is not None
    assert (
        original_plan.manifest.source_manifest_sha256
        != grown_plan.manifest.source_manifest_sha256
    )
    assert stewardship.managed_compaction_prefix_identity(
        payloads,
        **options,
    ) == stewardship.managed_compaction_prefix_identity(grown_payloads, **options)


@pytest.mark.parametrize(
    "runtime",
    [stewardship.CHATTER_RUNTIME_KEY, stewardship.HEARTBEAT_RUNTIME_KEY],
)
async def test_managed_compaction_archives_exact_prefix_and_retains_live_tail(
    tmp_path: Path,
    monkeypatch,
    runtime,
) -> None:
    request = _SummaryRequest()
    monkeypatch.setattr(stewardship, "LLMRequest", lambda *a, **k: request)
    original = _payloads()
    before = deepcopy(original)
    manifest = stewardship.build_group_manifest(original)

    prepared = await _prepare(original, tmp_path, runtime)

    assert prepared is not None
    assert original == before
    assert prepared.payloads[-3:] == before[-3:]
    assert prepared.payloads[0] == before[0]
    assert len(request.requests) == 1
    assert "仍待处理的精确输入" not in str(request.requests[0])
    assert "最近真实输入" not in str(request.requests[0])
    assert _SUMMARY in str(prepared.payloads)
    assert "旧真实输入一" not in str(prepared.payloads)
    assert [group.group_ref for group in prepared.released_groups] == [
        group.group_ref for group in manifest.groups[:2]
    ]
    namespace, local_subdir = stewardship.archive_target_for_runtime(runtime)
    for record in prepared.released_groups:
        archive = await stewardship.read_context_group_archive(
            record.group_ref,
            namespace=namespace,
            local_subdir=local_subdir,
            workspace_path=str(tmp_path),
            service=None,
        )
        assert archive["record"] == record.record
    first = prepared.released_groups[0].record["payloads"]
    assert first[1]["content"][-1]["call_id"] == "old-tool"
    assert first[2]["content"][0]["call_id"] == "old-tool"
    assert first[2]["content"][0]["value"]["content"].startswith("带有空格的旧原文  \n")
    LLMContextManager().validate_for_send(prepared.payloads)


@pytest.mark.parametrize("ends_with_tool_receipt", [False, True])
async def test_pending_new_user_allows_release_of_oversized_settled_latest_group(
    tmp_path,
    monkeypatch,
    ends_with_tool_receipt,
) -> None:
    request = _SummaryRequest()
    monkeypatch.setattr(stewardship, "LLMRequest", lambda *a, **k: request)
    previous = await _prepare(_payloads(), tmp_path, stewardship.CHATTER_RUNTIME_KEY)
    assert previous is not None

    # Live failure shape: one old checkpoint and one oversized settled USER group.
    end = 4 if ends_with_tool_receipt else 5
    history = [*previous.payloads[:3], *_payloads()[1:end]]
    original = deepcopy(history)
    options = {"token_model_identifier": "fixture", "keep_recent_tokens": 100}
    assert stewardship.managed_compaction_prefix_identity(history, **options) is None
    assert stewardship.managed_compaction_prefix_identity(
        history,
        following_user_turn=True,
        **options,
    )
    assert (
        await _prepare(
            history,
            tmp_path,
            stewardship.CHATTER_RUNTIME_KEY,
            keep_recent_tokens=100,
        )
        is None
    )
    assert len(request.requests) == 1

    updated = await _prepare(
        history,
        tmp_path,
        stewardship.CHATTER_RUNTIME_KEY,
        keep_recent_tokens=100,
        following_user_turn=True,
    )
    assert updated is not None
    assert len(request.requests) == 2
    assert updated.revision == previous.revision + 1
    assert history == original
    assert len(updated.payloads) == 3
    assert len(updated.released_groups) == 2
    assert _SUMMARY in str(request.requests[-1])
    assert "旧真实输入一" in str(request.requests[-1])
    pending = LLMPayload(ROLE.USER, Text("待处理的新输入原文  \r\n"))
    next_request = [*updated.payloads, pending]
    assert next_request[-1] is pending
    LLMContextManager().validate_for_send(next_request)
    await stewardship.verify_subject_checkpoint_archives(
        updated.payloads,
        actor_consciousness_instance_id="chat_global",
        service=None,
        workspace_path=str(tmp_path),
    )
    original_group = updated.released_groups[-1]
    restored = await stewardship.read_context_group_archive(
        original_group.group_ref,
        service=None,
        workspace_path=str(tmp_path),
    )
    old_call = restored["record"]["payloads"][1]["content"][-1]
    old_result = restored["record"]["payloads"][2]["content"][0]
    assert old_call["call_id"] == old_result["call_id"] == "old-tool"


async def test_pending_new_user_cannot_release_a_group_with_missing_tool_receipt(
    tmp_path,
    monkeypatch,
) -> None:
    request = AsyncMock()
    monkeypatch.setattr(stewardship, "LLMRequest", request)
    history = _payloads()[:3]
    before = deepcopy(history)

    assert (
        await _prepare(
            history,
            tmp_path,
            stewardship.CHATTER_RUNTIME_KEY,
            keep_recent_tokens=100,
            following_user_turn=True,
        )
        is None
    )
    assert history == before
    request.assert_not_called()
    assert not list(tmp_path.iterdir())


async def test_failed_summary_never_installs_candidate_live_history(
    tmp_path, monkeypatch
) -> None:
    request = _SummaryRequest()
    request.error = TimeoutError("fixture provider timeout")
    monkeypatch.setattr(stewardship, "LLMRequest", lambda *a, **k: request)
    original = _payloads()
    before = deepcopy(original)

    with pytest.raises(TimeoutError, match="fixture provider timeout"):
        await _prepare(original, tmp_path, stewardship.CHATTER_RUNTIME_KEY)

    assert original == before
    assert len(request.requests) == 1


@pytest.mark.parametrize(
    ("runtime", "override", "expected_timeout"),
    [
        (stewardship.CHATTER_RUNTIME_KEY, 120, 120),
        (stewardship.HEARTBEAT_RUNTIME_KEY, None, 47),
    ],
)
async def test_compaction_author_uses_only_selected_route_with_scoped_timeout(
    tmp_path,
    monkeypatch,
    runtime,
    override,
    expected_timeout,
) -> None:
    models = [
        {"model_identifier": "fixture-primary", "max_context": 64_000, "timeout": 75},
        {"model_identifier": "fixture-selected", "max_context": 96_000, "timeout": 47},
    ]
    original = deepcopy(models)
    selected = ModelStep(model=models[1], meta={"priority": 2})
    delegate = SimpleNamespace(
        first=Mock(return_value=selected),
        next_after_error=Mock(return_value=ModelStep(model=models[0])),
    )
    policy = SimpleNamespace(new_session=Mock(return_value=delegate))
    monkeypatch.setattr(stewardship, "create_default_policy", lambda: policy)
    request = _SummaryRequest()
    kernel_factory = Mock(return_value=request)
    monkeypatch.setattr(stewardship, "LLMRequest", kernel_factory)
    options = (
        {} if override is None else {"authoring_attempt_timeout_seconds": override}
    )

    prepared = await _prepare(
        _payloads(), tmp_path, runtime, model_set=models, **options
    )

    assert prepared is not None
    assert models == original
    policy.new_session.assert_called_once_with(
        model_set=models,
        request_name=f"{runtime}_context_compaction",
    )
    delegate.first.assert_called_once_with()
    kernel_factory.assert_called_once()
    (request_models,) = kernel_factory.call_args.args
    assert request_models == [{**original[1], "timeout": expected_timeout}]
    kwargs = kernel_factory.call_args.kwargs
    session = kwargs["policy"].new_session(
        model_set=request_models,
        request_name=kwargs["request_name"],
    )
    assert session.first().model == request_models[0]
    assert session.first().meta == selected.meta
    error = TimeoutError("fixture selected route timed out")
    next_step = session.next_after_error(error)
    assert next_step.model is None
    assert next_step.error is error
    delegate.next_after_error.assert_not_called()
    assert len(request.requests) == 1


@pytest.mark.parametrize("summary_fails", [False, True])
async def test_failed_heartbeat_round_keeps_exact_unconsumed_inputs(
    tmp_path,
    monkeypatch,
    summary_fails,
) -> None:
    service = _make_service(tmp_path)
    service._cfg().model.task_name = "utility"  # This fixture has one model attempt.
    original = _payloads()[1:-1]
    await save_heartbeat_rolling(
        original, service=service, workspace_path=str(tmp_path)
    )
    current_page_text = "这是仍未消费的心跳事件  \r\n原始精确空白"
    raw_event = await _append_session_message(
        service, "chat:pending", current_page_text
    )
    before_cursor = await _heartbeat_raw_position(service)
    old_roll = snapshot_dict(original)
    candidate_roll = [
        LLMPayload(ROLE.USER, Text("fixture compact snapshot")),
        *original[-2:],
    ]
    author = AsyncMock()
    if summary_fails:
        author.side_effect = TimeoutError("fixture compaction provider failed")
    else:
        author.return_value = SimpleNamespace(
            payloads=candidate_roll,
            checkpoint_id="fixture-auto-checkpoint",
            revision=1,
            released_groups=[object()],
        )
    monkeypatch.setattr(heartbeat_service, "prepare_managed_context_compaction", author)
    monkeypatch.setattr(
        heartbeat_service, "projected_context_pressure", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        heartbeat_service,
        "managed_compaction_prefix_identity",
        lambda *_a, **_k: "prefix",
    )
    monkeypatch.setattr(
        heartbeat_service,
        "get_model_set_by_task",
        lambda _: [
            {"model_identifier": "fixture", "max_context": 64_000, "timeout": 1.0}
        ],
    )
    monkeypatch.setattr(
        service, "_build_heartbeat_system_prompt", AsyncMock(return_value="system")
    )
    monkeypatch.setattr(service, "_get_nucleus_tools", list)
    backend = _SummaryRequest()
    entire_sent = None
    sent_delivery = {}
    expected_roll = old_roll if summary_fails else snapshot_dict(candidate_roll)

    def register(delivery_id, exact_text, *, marker):
        sent_delivery.update(
            delivery_id=delivery_id, exact_text=exact_text, marker=marker
        )

    async def rejecting_model(**_kwargs):
        nonlocal entire_sent
        entire_sent = deepcopy(backend.payloads)
        assert await _heartbeat_raw_position(service) == before_cursor
        restored = await load_heartbeat_rolling(
            service=service, workspace_path=str(tmp_path)
        )
        assert snapshot_dict(restored) == expected_roll
        raise RuntimeError("fixture ordinary heartbeat model failed")

    backend.register_context_delivery = register
    backend.send = rejecting_model
    monkeypatch.setattr(
        heartbeat_service, "create_llm_request", lambda **_kwargs: backend
    )

    with pytest.raises(RuntimeError, match="fixture ordinary heartbeat model failed"):
        await service._run_heartbeat_round(collect_background_missions=False)

    author.assert_awaited_once()
    assert author.await_args.kwargs.get("authoring_attempt_timeout_seconds") is None
    assert await _heartbeat_raw_position(service) == before_cursor
    assert (await service._heartbeat_inbox().prepare()).selected_event_ids == [
        raw_event.occurrence_id
    ]
    assert entire_sent is not None
    assert current_page_text.split("\r")[0] in sent_delivery["exact_text"]
    assert any(
        isinstance(part, Text) and part.text == sent_delivery["exact_text"]
        for payload in entire_sent
        if payload.role == ROLE.USER
        for part in payload.content
    )
    restored = await load_heartbeat_rolling(
        service=service, workspace_path=str(tmp_path)
    )
    assert snapshot_dict(restored) == expected_roll
    assert sent_delivery["exact_text"] not in str(restored)


@pytest.mark.parametrize("backup_succeeds", [True, False])
async def test_heartbeat_window_recovery_reauthors_after_pressure_failure(
    tmp_path, monkeypatch, backup_succeeds,
) -> None:
    service = _make_service(tmp_path)
    service._cfg().chatter.context_compaction_keep_recent_tokens = 1
    service._cfg().chatter.context_checkpoint_cooldown_seconds = 7200
    original = _payloads()[1:-1]
    await save_heartbeat_rolling(
        original, service=service, workspace_path=str(tmp_path),
    )
    pending = await _append_session_message(
        service, "chat:window-recovery-pending", "原始输入  \r\n必须等待送达",
    )
    page = await service._heartbeat_inbox().prepare()
    before_cursor = await _heartbeat_raw_position(service)
    projected = [*original, LLMPayload(ROLE.USER, Text(page.content))]
    model_set = [
        {"model_identifier": "fixture-recovery-primary", "max_context": 64_000},
        {"model_identifier": "fixture-recovery-backup", "max_context": 64_000},
    ]
    primary, backup = (item["model_identifier"] for item in model_set)
    author_routes: list[str] = []

    def author_request(models, **_kwargs):
        model_identifier = models[0]["model_identifier"]
        author_routes.append(model_identifier)
        request = _SummaryRequest()
        if model_identifier != backup or not backup_succeeds:
            request.summary = "fixture reply missing continuity envelope"
        return request

    def choose_first(*, model_set, **_kwargs):
        return SimpleNamespace(
            first=lambda: ModelStep(model=model_set[0]), record_success=Mock(),
        )

    monkeypatch.setattr(
        stewardship, "create_default_policy",
        lambda: SimpleNamespace(new_session=choose_first),
    )
    monkeypatch.setattr(stewardship, "LLMRequest", author_request)
    monkeypatch.setattr(service, "record_conscious_model_turn", AsyncMock())
    monkeypatch.setattr(
        heartbeat_service, "projected_context_pressure", Mock(return_value=True),
    )
    compact = service._compact_heartbeat_history_if_needed
    options = {
        "projected_payloads": projected,
        "model_set": model_set,
        "task_name": "core",
        "system_prompt": "fixture heartbeat",
        "workspace_path": str(tmp_path),
        "heartbeat_deadline": asyncio.get_running_loop().time() + 20.0,
        "timeout_seconds": 5.0,
    }
    assert await compact(original, **options) is original
    assert author_routes == [primary]
    assert service._heartbeat_compaction_retry is not None

    # A hard rejection still needs repair when the pressure estimate is low
    # and the normal pressure-triggered checkpoint is cooling down.
    heartbeat_service.projected_context_pressure.return_value = False
    recovered = await compact(original, recovering=True, **options)

    if backup_succeeds:
        assert author_routes == [primary, backup]
        checkpoint = stewardship.current_checkpoint_data(recovered)
        assert checkpoint is not None
        assert checkpoint["continuity_text"] == f"\n{_SUMMARY}\n"
    else:
        assert recovered is original
        assert backup in author_routes
        attempts_before_retry = list(author_routes)
        assert await compact(original, recovering=True, **options) is original
        assert author_routes == attempts_before_retry

    restored = await load_heartbeat_rolling(service=service, workspace_path=str(tmp_path))
    assert snapshot_dict(restored) == snapshot_dict(recovered)
    assert await _heartbeat_raw_position(service) == before_cursor
    still_pending = await service._heartbeat_inbox().prepare()
    assert still_pending.selected_event_ids == [pending.occurrence_id]
    assert still_pending.delivery_id == page.delivery_id


async def test_heartbeat_window_recovery_retries_exact_sealed_page_once(
    tmp_path, monkeypatch,
) -> None:
    service = _make_service(tmp_path)
    service._cfg().chatter.context_compaction_keep_recent_tokens = 1
    original = _payloads()[1:-1]
    await save_heartbeat_rolling(original, service=service, workspace_path=str(tmp_path))
    await _append_session_message(
        service, "chat:hard-guard-pending", "精确事件  \r\n保留空格",
    )
    page = await service._heartbeat_inbox().prepare()
    before_cursor = await _heartbeat_raw_position(service)
    model = {"model_identifier": "fixture-hard-guard", "max_context": 64_000, "timeout": 2.0}
    monkeypatch.setattr(heartbeat_service, "get_model_set_by_task", lambda _: [model])
    monkeypatch.setattr(heartbeat_service, "projected_context_pressure", lambda *_: False)
    monkeypatch.setattr(service, "record_conscious_model_turn", AsyncMock())
    monkeypatch.setattr(service, "_build_heartbeat_system_prompt", AsyncMock(return_value="heartbeat"))
    monkeypatch.setattr(service, "_get_nucleus_tools", list)
    monkeypatch.setattr(service, "_run_learning_heartbeat_maintenance", AsyncMock())
    compactor = _SummaryRequest()
    monkeypatch.setattr(stewardship, "LLMRequest", lambda *args, **kwargs: compactor)
    attempts: list[str] = []

    class GuardAndReceiptRequest(_SummaryRequest):
        delivery = None

        def register_context_delivery(self, delivery_id, exact_text, *, marker):
            self.delivery = (delivery_id, exact_text, marker)

        async def send(self, **_kwargs):
            assert await _heartbeat_raw_position(service) == before_cursor
            assert self.delivery == (page.delivery_id, page.content, page.delivery_marker)
            assert page.content in self.context_manager.protected_exact_texts
            wake_texts = [
                part.text
                for payload in self.payloads if payload.role == ROLE.USER
                for part in payload.content
                if isinstance(part, Text) and page.delivery_marker in part.text
            ]
            assert wake_texts == [page.content]
            checkpoint = stewardship.current_checkpoint_data(self.payloads)
            if checkpoint is None:
                attempts.append("window_rejected")
                raise stewardship._ContextBudgetExceeded("subject rolling context exceeds the model window")
            assert checkpoint["continuity_text"] == f"\n{_SUMMARY}\n"
            attempts.append("exact_delivery")
            response = _SummaryResponse("fixture final response")
            response.payloads = [
                *self.payloads, LLMPayload(ROLE.ASSISTANT, Text(response.message)),
            ]
            response.effective_context_receipt = lambda delivery_id: (
                _heartbeat_result("", wake_texts[0]).raw_receipt
                if delivery_id == page.delivery_id else None
            )
            response.final_request_id = "fixture-ordinary-retry"
            response.final_attempt_id = "fixture-after-recovery"
            return response

    monkeypatch.setattr(
        heartbeat_service, "create_llm_request", lambda **_kwargs: GuardAndReceiptRequest(),
    )

    reply, committed = await service._run_heartbeat_round(collect_background_missions=False)

    assert attempts == ["window_rejected", "exact_delivery"]
    assert len(compactor.requests) == 1
    assert page.delivery_marker not in str(snapshot_dict(compactor.requests[0]))
    assert reply == "fixture final response"
    assert committed is not None and committed.committed
    assert committed.delivery_id == page.delivery_id
    assert await _heartbeat_raw_position(service) == page.through_position
    assert not await service._heartbeat_inbox().has_pending()


@pytest.mark.parametrize("write_fails", [False, True])
async def test_main_installs_compaction_only_after_committing_exact_predecessor(
    tmp_path,
    monkeypatch,
    write_fails,
) -> None:
    LifeChatter.reset_global_runtime()
    instance = LifeChatter.__new__(LifeChatter)
    instance.stream_id = "fixture-stream"
    config = LifeEngineConfig()
    config.settings.workspace_path = str(tmp_path)
    config.chatter.context_compaction_keep_recent_tokens = 100
    config.chatter.context_compaction_attempt_timeout_seconds = 137
    instance.plugin = SimpleNamespace(config=config)
    history = _payloads()[:-1]
    incoming = [Text("真实待处理的未读输入  \r\n")]
    model_set = [{"model_identifier": "fixture", "max_context": 6400}]
    response = SimpleNamespace(payloads=history, model_set=model_set)
    candidate_roll = [history[0], *history[-2:]]
    prepared = SimpleNamespace(
        payloads=candidate_roll,
        checkpoint_id="fixture-checkpoint",
        revision=1,
        released_groups=[object()],
        before_utf8_bytes=1000,
        after_utf8_bytes=100,
    )

    def pressure(projected, configured_models, _ratio):
        assert configured_models == model_set
        assert projected[-1] == LLMPayload(ROLE.USER, incoming)
        return True

    async def author(settled_history, *, authoring_attempt_timeout_seconds, **_kwargs):
        assert authoring_attempt_timeout_seconds == 137
        assert settled_history == history
        assert all(
            part is not incoming[0]
            for payload in settled_history
            for part in payload.content
        )
        return prepared

    async def save(snapshot):
        assert response.payloads is history
        assert snapshot.payloads == candidate_roll
        if write_fails:
            raise OSError("fixture compaction commit failed")

    monkeypatch.setattr(chatter_core, "projected_context_pressure", pressure)
    monkeypatch.setattr(
        chatter_core, "managed_compaction_prefix_identity", lambda *_a, **_k: "prefix"
    )
    monkeypatch.setattr(chatter_core, "prepare_managed_context_compaction", author)
    monkeypatch.setattr(instance, "_refresh_subject_system_prompt", AsyncMock())
    monkeypatch.setattr(instance, "_await_model_turn", lambda pending: pending)
    monkeypatch.setattr(instance, "_verify_checkpoint_archives", AsyncMock())
    commit = AsyncMock(side_effect=save)
    monkeypatch.setattr(instance, "_save_rolling_context_snapshot", commit)

    if write_fails:
        with pytest.raises(OSError, match="fixture compaction commit failed"):
            await instance._compact_at_boundary(response, None, incoming=incoming)
        assert response.payloads is history
    else:
        await instance._compact_at_boundary(response, None, incoming=incoming)
        assert response.payloads == candidate_roll
    commit.assert_awaited_once()
    assert incoming[0] not in [
        part for payload in response.payloads for part in payload.content
    ]
    LifeChatter.reset_global_runtime()


async def test_changed_predecessor_during_summary_is_not_archived(
    tmp_path, monkeypatch
) -> None:
    original = _payloads()
    request = _SummaryRequest()
    send = request.send

    async def change_predecessor(**kwargs):
        response = await send(**kwargs)
        original[1] = LLMPayload(ROLE.USER, Text("new authoritative predecessor"))
        return response

    request.send = change_predecessor
    monkeypatch.setattr(stewardship, "LLMRequest", lambda *a, **k: request)

    with pytest.raises(
        stewardship.ContextStewardshipError, match="source prefix changed"
    ):
        await _prepare(original, tmp_path, stewardship.CHATTER_RUNTIME_KEY)

    assert "new authoritative predecessor" in repr(original[1])
    assert not list(tmp_path.rglob("ctxg_*.json"))


async def test_checkpoint_that_does_not_reduce_context_is_not_archived(
    tmp_path,
    monkeypatch,
) -> None:
    request = _SummaryRequest()
    request.summary = "<continuity_text>过长 " + "新说明" * 3500 + "</continuity_text>"
    monkeypatch.setattr(stewardship, "LLMRequest", lambda *a, **k: request)
    monkeypatch.setattr(
        stewardship,
        "count_payload_tokens",
        lambda payloads, **_: sum(
            len(part.text)
            for payload in payloads
            for part in payload.content
            if isinstance(part, Text)
        ),
    )
    original = _payloads()
    before = deepcopy(original)

    with pytest.raises(stewardship.ContextStewardshipError, match="would not reduce"):
        await _prepare(
            original,
            tmp_path,
            stewardship.CHATTER_RUNTIME_KEY,
            max_checkpoint_bytes=60_000,
        )

    assert original == before
    assert not list(tmp_path.rglob("ctxg_*.json"))
