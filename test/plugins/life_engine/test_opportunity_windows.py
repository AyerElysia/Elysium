"""Civil scheduling windows and their configuration compatibility."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.opportunity_windows import DailyWindows


def test_overnight_slot_keeps_same_key_through_midnight() -> None:
    windows = DailyWindows("Asia/Shanghai", ["22:30-02:00"])
    evening = datetime.fromisoformat("2026-11-24T22:30:00+08:00")
    morning = datetime.fromisoformat("2026-11-25T01:59:59+08:00")
    end = datetime.fromisoformat("2026-11-25T02:00:00+08:00")

    slot = windows.active(evening)
    assert slot is not None
    assert slot == windows.active(morning)
    assert slot.key == "2026-11-24:22:30-02:00"
    assert slot.start == evening and slot.start.tzinfo is UTC
    assert slot.end == end and slot.end.tzinfo is UTC
    assert windows.next_open(morning) == end
    assert windows.active(end) is None
    assert windows.next_open(end) == end


def test_blocked_ranges_can_overlap_or_touch_across_midnight() -> None:
    windows = DailyWindows("UTC", ["22:00-24:00", "00:00-02:00", "01:00-03:00"])
    now = datetime(2026, 11, 23, 23, 30, tzinfo=UTC)
    assert windows.next_open(now) == datetime(2026, 11, 24, 3, tzinfo=UTC)
    assert windows.active(now) == DailyWindows("UTC", ["22:00-00:00"]).active(now)


def test_spring_forward_window_boundaries_share_first_valid_instant() -> None:
    windows = DailyWindows("America/New_York", ["01:45-02:30", "02:30-03:15"])
    before_gap = datetime(2026, 3, 8, 6, 59, tzinfo=UTC)
    after_gap = datetime(2026, 3, 8, 7, tzinfo=UTC)
    before_slot = windows.active(before_gap)
    after_slot = windows.active(after_gap)
    assert before_slot is not None and after_slot is not None
    assert before_slot.end == after_slot.start == after_gap
    assert windows.next_open(before_gap) == datetime(2026, 3, 8, 7, 15, tzinfo=UTC)


def test_fall_back_slot_has_one_key_and_respects_utc_elapsed_time() -> None:
    windows = DailyWindows("America/New_York", ["01:15-02:00"])
    first = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    second = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    slot = windows.active(first)
    assert slot is not None
    assert windows.active(second) == slot
    assert slot.start == datetime(2026, 11, 1, 5, 15, tzinfo=UTC)
    assert slot.end == datetime(2026, 11, 1, 7, tzinfo=UTC)


@pytest.mark.parametrize("window", ["9:00-10:00", "09:00-24:01", "24:00-01:00", "01:00-01:00"])
def test_config_rejects_malformed_or_empty_duration(window: str) -> None:
    with pytest.raises(ValueError):
        LifeEngineConfig.OpportunitySection(care_windows=[window])


def test_config_validates_timezone_and_overlapping_windows() -> None:
    with pytest.raises(ValueError, match="IANA"):
        LifeEngineConfig.OpportunitySection(schedule_timezone="Unknown/City")
    with pytest.raises(ValueError, match="不能重叠"):
        LifeEngineConfig.OpportunitySection(care_windows=["22:00-02:00", "01:30-04:00"])
    windows = ["22:00-02:00", "02:00-06:00"]
    assert LifeEngineConfig.OpportunitySection(care_windows=windows).care_windows == windows
    with pytest.raises(ValueError, match="须留出"):
        LifeEngineConfig.OpportunitySection(
            revisit_blocked_windows=["18:00-06:00", "06:00-18:00"],
        )
    assert LifeEngineConfig.OpportunitySection(care_windows=["00:00-24:00"]).care_windows


@pytest.mark.parametrize("paused", [False, True])
def test_care_windows_distinguish_omitted_from_empty_across_toml_updates(
    tmp_path: Path, paused: bool,
) -> None:
    path = tmp_path / "config.toml"
    original = '[opportunity]\nappointment_timezone = "UTC"\n'
    if paused:
        original += "care_windows = []\n"
    path.write_text(original, encoding="utf-8")
    expected_windows = [] if paused else None

    assert LifeEngineConfig.load(path).opportunity.care_windows == expected_windows
    updated = LifeEngineConfig.load(path, auto_update=True).opportunity
    assert updated.care_windows == expected_windows
    assert updated.schedule_timezone is None
    assert updated.appointment_timezone == "UTC"
    assert updated.revisit_blocked_windows == []
    assert LifeEngineConfig.load(path).opportunity == updated


@pytest.mark.parametrize("cap", [0, -1, 1.5, 1.0, True, "2"])
def test_config_rejects_nonpositive_or_noninteger_window_cap(cap: object) -> None:
    with pytest.raises(ValueError, match="care_max_per_window"):
        LifeEngineConfig.OpportunitySection(care_max_per_window=cap)


def test_window_cap_default_and_configurable_value() -> None:
    assert LifeEngineConfig.OpportunitySection().care_max_per_window == 1
    config = LifeEngineConfig.OpportunitySection(care_windows=[], care_max_per_window=3)
    assert config.care_max_per_window == 3
    assert config.care_windows == []


@pytest.mark.parametrize("auto_update", [False, True])
def test_window_config_loads_with_retired_idle_threshold(tmp_path: Path, auto_update: bool) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[opportunity]\ncare_windows = ["09:00-10:00"]\n'
        'care_min_idle_minutes = 300\ncare_max_per_window = 2\n',
        encoding="utf-8",
    )

    config = LifeEngineConfig.load(path, auto_update=auto_update).opportunity
    assert config.care_windows == ["09:00-10:00"]
    assert config.care_max_per_window == 2
    assert "care_min_idle_minutes" not in config.model_dump()
    assert ("care_min_idle_minutes" not in path.read_text(encoding="utf-8")) is auto_update
    assert LifeEngineConfig.load(path).opportunity == config
