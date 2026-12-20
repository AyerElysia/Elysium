"""Session history references carried by subject-authored checkpoints."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from plugins.life_engine.core import context_stewardship as cs
from src.kernel.llm import ROLE
from test.plugins.life_engine.test_automatic_context_compaction import (
    _SummaryRequest,
    _payloads,
    _prepare,
)


def _service(enabled=True):
    config = SimpleNamespace(session_history=SimpleNamespace(enabled=enabled))
    return SimpleNamespace(plugin=SimpleNamespace(config=config))


def _citing_request(monkeypatch, choose):
    request = _SummaryRequest()

    async def send(**kwargs):
        sources = json.loads(request.payloads[1].content[0].text)
        request.summary = f"<continuity_text>{choose(sources)}</continuity_text>"
        return await _SummaryRequest.send(request, **kwargs)

    monkeypatch.setattr(request, "send", send)
    monkeypatch.setattr(cs, "LLMRequest", lambda *a, **k: request)
    return request


@pytest.mark.parametrize("runtime", [cs.CHATTER_RUNTIME_KEY, cs.HEARTBEAT_RUNTIME_KEY])
async def test_citations_survive_two_compactions_and_verify_original_archive(
    tmp_path, monkeypatch, runtime
):
    service = _service()
    guide = tmp_path / "SESSION_CONTINUITY.md"
    guide.write_text("fixture citation rules", encoding="utf-8")
    first = _citing_request(
        monkeypatch, lambda page: f"继续 [[{page['released_context'][0]['group_ref']}]]"
    )
    result = await _prepare(_payloads(), tmp_path, runtime, service=service)
    assert [p.role for p in first.requests[0]] == [ROLE.SYSTEM, ROLE.USER]
    assert "fixture citation rules" in first.requests[0][0].content[0].text
    source = json.loads(first.requests[0][1].content[0].text)
    ref = result.released_groups[0].group_ref
    assert source["released_context"][0]["group_ref"] == ref
    assert source["released_context"][0]["payloads"][0]["role"] == "user"
    assert source["previous_group_refs"] == []
    assert cs.current_checkpoint_data(result.payloads)["continuity_group_refs"] == [ref]

    guide.write_text("new guide", encoding="utf-8")
    second = _citing_request(
        monkeypatch, lambda page: f"仍在继续 [[{page['previous_group_refs'][0]}]]"
    )
    inputs = [*result.payloads[:3], *_payloads()[5:]]
    updated = await _prepare(inputs, tmp_path, runtime, service=service)
    assert "new guide" in second.requests[0][0].content[0].text
    data = cs.current_checkpoint_data(updated.payloads)
    assert data["continuity_text"] == f"仍在继续 [[{ref}]]"
    assert ref not in data["released_group_refs"]
    assert data["continuity_group_refs"] == [ref]
    namespace, folder = cs.archive_target_for_runtime(runtime)
    options = dict(
        service=None,
        workspace_path=str(tmp_path),
        actor_consciousness_instance_id="chat_global",
        namespace=namespace,
        local_subdir=folder,
    )
    await cs.verify_subject_checkpoint_archives(updated.payloads, **options)
    (tmp_path / "runtime" / folder / f"{ref}.json").write_text("{}", encoding="utf-8")
    with pytest.raises(cs.ContextStewardshipError, match="archive identity"):
        await cs.verify_subject_checkpoint_archives(updated.payloads, **options)


@pytest.mark.parametrize("ref", ["ctxg_short", "ctxg_" + "0" * 64])
async def test_fabricated_reference_does_not_release_the_window(
    tmp_path, monkeypatch, ref
):
    old = _payloads()
    _citing_request(monkeypatch, lambda page: f"继续 [[{ref}]]")
    with pytest.raises(cs.ContextStewardshipError, match="reference"):
        await _prepare(old, tmp_path, cs.CHATTER_RUNTIME_KEY, service=_service())
    assert cs.current_checkpoint_data(old) is None
    assert not (tmp_path / "runtime").exists()


async def test_disabled_history_preserves_legacy_format(tmp_path, monkeypatch):
    (tmp_path / "SESSION_CONTINUITY.md").write_text("disabled guide", encoding="utf-8")
    request = _citing_request(
        monkeypatch, lambda page: "过去引用的原话 [[ctxg_example]]"
    )
    old = await _prepare(
        _payloads(), tmp_path, cs.CHATTER_RUNTIME_KEY, service=_service(False)
    )
    assert "disabled guide" not in str(request.requests[0])
    assert "previous_group_refs" not in str(request.requests[0])
    assert "continuity_group_refs" not in cs.current_checkpoint_data(old.payloads)
    await cs.verify_subject_checkpoint_archives(
        old.payloads,
        actor_consciousness_instance_id="chat_global",
        workspace_path=str(tmp_path),
        service=None,
    )


def test_budgeted_author_input_exposes_only_the_selected_prefix():
    plan = cs._plan_managed_compaction(
        _payloads(), token_model_identifier="fixture", keep_recent_tokens=0
    )
    plan = replace(plan, history_guidance="source guide")
    page = json.loads(cs._render_managed_authoring_input(plan, group_count=1))
    assert [row["group_ref"] for row in page["released_context"]] == [
        plan.authoring_groups[0].group_ref
    ]
    assert plan.authoring_groups[1].group_ref not in str(page)
