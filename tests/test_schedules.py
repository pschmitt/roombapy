"""Typed schedule parsing, edits, and local delta writes."""

from __future__ import annotations

import asyncio
import json
from calendar import Day
from dataclasses import replace
from datetime import time
from typing import Any

import orjson
import pytest
from roombapy import (
    MAX_SCHEDULE_ENTRIES,
    DailyCycle,
    RobotSchedule,
    RoombaClient,
    RoombaScheduleError,
    ScheduleEntry,
    ScheduleFormat,
    ScheduleFormatError,
)

from tests.conftest import ROOMBA_HOST, ROOMBA_PASSWORD, ROOMBA_USERNAME


class _ScheduleClient(RoombaClient):
    """A client that records delta writes and optionally echoes them."""

    def __init__(
        self, *, echo: bool = True, yield_publish: bool = False
    ) -> None:
        super().__init__(
            ROOMBA_HOST,
            ROOMBA_USERNAME,
            ROOMBA_PASSWORD,
            transport=None,
        )
        self.published: list[tuple[str, str]] = []
        self.echo = echo
        self.yield_publish = yield_publish

    async def _publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, payload))
        if self.yield_publish:
            await asyncio.sleep(0)
        if topic == "delta" and self.echo:
            state = orjson.loads(payload)["state"]
            self._handle_message(
                "cmd", orjson.dumps({"state": {"reported": state}})
            )


def _set_reported(client: RoombaClient, reported: dict[str, Any]) -> None:
    client._handle_message(
        "cmd", orjson.dumps({"state": {"reported": reported}})
    )


DAILY = {
    "cycle": ["none", "clean", "quick", "start", "clean", "quick", "start"],
    "h": [8, 0, 11, 9, 13, 15, 23],
    "m": [15, 0, 10, 0, 0, 0, 59],
    "opaque": {"keep": True},
}

MULTIPLE = [
    {
        "enabled": True,
        "type": 0,
        "start": {"day": [1, 6], "hour": 7, "min": 15, "keep": "yes"},
        "cmd": {
            "command": "start",
            "regions": [{"region_id": "1", "type": "rid"}],
        },
        "rowExtra": [1, 2, 3],
    },
    {
        "enabled": False,
        "type": 1,
        "start": {"day": [3], "hour": 19, "min": 0},
        "cmdStr": "{'favorite_id':'desk','pmap_id':'Ann\\u0027s'}",
        "opaque": 7,
    },
]


def test_daily_schedule_is_typed_with_sunday_first_wire_days() -> None:
    """The legacy seven-slot object keeps disabled times and extra keys."""
    schedule = RobotSchedule.from_reported({"cleanSchedule": DAILY})
    assert schedule is not None
    assert schedule.format is ScheduleFormat.DAILY
    assert schedule.key == "cleanSchedule"
    assert len(schedule.entries) == 7

    sunday, monday, tuesday, *_ = schedule.entries
    assert sunday.days == frozenset({Day.SUNDAY})
    assert sunday.local_time == time(8, 15)
    assert sunday.enabled is False
    assert sunday.command_name == DailyCycle.NONE.value
    assert monday.days == frozenset({Day.MONDAY})
    assert monday.local_time == time(0, 0)
    assert monday.command_name == DailyCycle.CLEAN.value
    assert tuesday.days == frozenset({Day.TUESDAY})
    assert tuesday.command_name == DailyCycle.QUICK.value
    assert schedule.to_wire_value() == DAILY


def test_multiple_schedule_is_typed_and_preserves_wire_rows() -> None:
    """Both cmd and cmdStr rows parse and round-trip without changes."""
    schedule = RobotSchedule.from_reported({"cleanSchedule2": MULTIPLE})
    assert schedule is not None
    assert schedule.format is ScheduleFormat.MULTIPLE
    assert schedule.key == "cleanSchedule2"
    recurring, once = schedule.entries
    assert recurring.days == frozenset({Day.MONDAY, Day.SATURDAY})
    assert recurring.local_time == time(7, 15)
    assert recurring.enabled is True
    assert recurring.repeats_weekly is True
    assert recurring.command_name == "start"
    assert recurring.wire_days == [1, 6]
    assert once.days == frozenset({Day.WEDNESDAY})
    assert once.local_time == time(19, 0)
    assert once.enabled is False
    assert once.repeats_weekly is False
    assert once.command == {"favorite_id": "desk", "pmap_id": "Ann's"}
    assert schedule.to_wire_value() == MULTIPLE


def test_schedule_requires_exactly_one_reported_shape() -> None:
    """Both fields together are ambiguous rather than picking one."""
    with pytest.raises(ScheduleFormatError, match="both"):
        RobotSchedule.from_reported(
            {"cleanSchedule": DAILY, "cleanSchedule2": MULTIPLE}
        )


@pytest.mark.parametrize(
    "reported",
    [
        {"cleanSchedule": {"cycle": ["none"] * 7, "h": [0] * 7}},
        {"cleanSchedule2": [{"enabled": True, "type": 0}]},
        {
            "cleanSchedule2": [
                {
                    "enabled": True,
                    "type": 2,
                    "start": {"day": [0], "hour": 8, "min": 0},
                    "cmd": {},
                }
            ]
        },
        {
            "cleanSchedule2": [
                {
                    "enabled": True,
                    "type": 0,
                    "start": {"day": [0], "hour": 8, "min": 0},
                }
            ]
        },
    ],
)
def test_malformed_reported_schedule_is_rejected(
    reported: dict[str, Any],
) -> None:
    """A malformed payload fails visibly instead of yielding no entries."""
    with pytest.raises(ScheduleFormatError):
        RobotSchedule.from_reported(reported)


def test_daily_create_disable_delete_and_enable_preserve_other_days() -> None:
    """Daily edits touch one weekday and keep the time of disabled slots."""
    schedule = RobotSchedule.from_reported({"cleanSchedule": DAILY})
    assert schedule is not None

    created = schedule.create_entry(
        ScheduleEntry(
            days=frozenset({Day.SUNDAY}),
            local_time=time(10, 30),
            enabled=True,
            command={"command": DailyCycle.START.value},
        )
    )
    assert created.entries[0].enabled is True
    assert created.entries[0].local_time == time(10, 30)
    assert created.entries[1:] == schedule.entries[1:]

    disabled = created.set_entry_enabled(created.entries[1], enabled=False)
    assert disabled.entries[1].enabled is False
    assert disabled.entries[1].command_name == DailyCycle.NONE.value
    assert disabled.entries[1].local_time == time(0, 0)

    deleted = disabled.delete_entry(disabled.entries[2])
    assert deleted.entries[2].enabled is False
    assert deleted.entries[2].local_time == time(11, 10)

    enabled = deleted.set_entry_enabled(deleted.entries[0], enabled=False)
    assert enabled.entries[0].enabled is False
    assert enabled.entries[0].local_time == time(10, 30)
    assert enabled.to_wire_value()["cycle"] == [
        "none",
        "none",
        "none",
        "start",
        "clean",
        "quick",
        "start",
    ]
    assert enabled.to_wire_value()["opaque"] == {"keep": True}


def test_daily_create_refuses_occupied_day_and_non_quarter_hour() -> None:
    """Replacing is explicit and the app only offers 15-minute steps."""
    schedule = RobotSchedule.from_reported({"cleanSchedule": DAILY})
    assert schedule is not None
    entry = ScheduleEntry(
        days=frozenset({Day.MONDAY}),
        local_time=time(10, 30),
        command={"command": "start"},
    )
    with pytest.raises(ScheduleFormatError, match="Monday already"):
        schedule.create_entry(entry)
    replaced = schedule.create_entry(entry, replace=True)
    assert replaced.entries[1].local_time == time(10, 30)
    assert replaced.entries[1].enabled is True
    with pytest.raises(ScheduleFormatError, match="quarter-hour"):
        schedule.create_entry(
            ScheduleEntry(
                days=frozenset({Day.SUNDAY}),
                local_time=time(10, 10),
                command={"command": "start"},
            )
        )


def test_daily_update_rejects_moving_a_slot_and_keeps_its_cycle() -> None:
    """A time edit preserves clean/quick/start and cannot change weekday."""
    schedule = RobotSchedule.from_reported({"cleanSchedule": DAILY})
    assert schedule is not None
    tuesday = schedule.entries[2]
    moved = replace(tuesday, local_time=time(11, 45))
    updated = schedule.update_entry(tuesday, moved)
    assert updated.entries[2].local_time == time(11, 45)
    assert updated.entries[2].command_name == DailyCycle.QUICK.value
    assert updated.entries[2].enabled is True
    with pytest.raises(ScheduleFormatError, match="another weekday"):
        schedule.update_entry(
            tuesday, replace(tuesday, days=frozenset({Day.WEDNESDAY}))
        )


def test_multiple_create_update_delete_and_enable_preserve_other_rows() -> (
    None
):
    """Multiple edits keep unknown row fields and unrelated entries intact."""
    schedule = RobotSchedule.from_reported({"cleanSchedule2": MULTIPLE})
    assert schedule is not None

    created = schedule.create_entry(
        ScheduleEntry(
            days=frozenset({Day.FRIDAY}),
            local_time=time(8, 0),
            enabled=True,
            repeats_weekly=True,
            command={"command": "start"},
        )
    )
    wire = created.to_wire_value()
    assert wire[:2] == MULTIPLE
    assert wire[2] == {
        "enabled": True,
        "type": 0,
        "start": {"day": [5], "hour": 8, "min": 0},
        "cmd": {"command": "start"},
    }

    updated_entry = replace(created.entries[1], local_time=time(18, 30))
    updated = created.update_entry(created.entries[1], updated_entry)
    updated_wire = updated.to_wire_value()
    assert updated_wire[0] == MULTIPLE[0]
    assert updated_wire[1]["opaque"] == 7
    assert "cmdStr" in updated_wire[1]
    assert "cmd" not in updated_wire[1]
    assert updated_wire[1]["start"]["hour"] == 18
    assert updated_wire[1]["start"]["min"] == 30

    disabled = updated.set_entry_enabled(updated.entries[0], enabled=False)
    assert disabled.to_wire_value()[0]["enabled"] is False
    assert disabled.to_wire_value()[0]["rowExtra"] == [1, 2, 3]
    assert disabled.to_wire_value()[2] == wire[2]

    deleted = disabled.delete_entry(disabled.entries[1])
    assert len(deleted.entries) == 2
    assert deleted.to_wire_value()[0] == {
        **MULTIPLE[0],
        "enabled": False,
    }
    assert deleted.to_wire_value()[1] == wire[2]


def test_multiple_update_keeps_cmdstr_encoding_and_escapes_apostrophes() -> (
    None
):
    """A changed command stays in cmdStr and escapes an apostrophe."""
    schedule = RobotSchedule.from_reported({"cleanSchedule2": MULTIPLE})
    assert schedule is not None
    updated = schedule.update_entry(
        schedule.entries[1],
        replace(
            schedule.entries[1],
            command={"favorite_id": "kitchen", "pmap_id": "Mom's"},
        ),
    )
    row = updated.to_wire_value()[1]
    assert "cmdStr" in row
    assert "cmd" not in row
    assert row["cmdStr"] == (
        "{'favorite_id': 'kitchen', 'pmap_id': 'Mom\\u0027s'}"
    )
    assert row["opaque"] == 7


def test_multiple_create_can_replace_days_across_existing_rows() -> None:
    """Replace strips the new days from other rows and drops empty rows."""
    schedule = RobotSchedule.from_reported({"cleanSchedule2": MULTIPLE})
    assert schedule is not None
    entry = ScheduleEntry(
        days=frozenset({Day.WEDNESDAY, Day.SATURDAY}),
        local_time=time(8, 0),
        command={"command": "start"},
    )
    replaced = schedule.create_entry(entry, replace=True)
    assert len(replaced.entries) == 2
    assert replaced.entries[0].days == frozenset({Day.MONDAY})
    assert replaced.entries[1].days == frozenset({Day.WEDNESDAY, Day.SATURDAY})
    assert replaced.to_wire_value()[0]["rowExtra"] == [1, 2, 3]


def test_edit_rejects_stale_or_ambiguous_entry() -> None:
    """Edits match a previously read entry instead of trusting an index."""
    schedule = RobotSchedule.from_reported({"cleanSchedule2": MULTIPLE})
    assert schedule is not None
    first = schedule.entries[0]
    remaining = schedule.delete_entry(first)
    assert len(remaining.entries) == 1
    with pytest.raises(ScheduleFormatError, match="changed or is ambiguous"):
        remaining.delete_entry(first)
    with pytest.raises(ScheduleFormatError, match="changed or is ambiguous"):
        remaining.update_entry(first, replace(first, local_time=time(9, 0)))
    with pytest.raises(ScheduleFormatError, match="changed or is ambiguous"):
        remaining.set_entry_enabled(first, enabled=False)

    duplicate = RobotSchedule.from_reported(
        {"cleanSchedule2": [MULTIPLE[0], MULTIPLE[0]]}
    )
    assert duplicate is not None
    with pytest.raises(ScheduleFormatError, match="changed or is ambiguous"):
        duplicate.delete_entry(duplicate.entries[0])


def test_multiple_schedule_enforces_firmware_limit() -> None:
    """Firmware rejects an array of 22 entries, so refuse the 22nd."""
    rows = [MULTIPLE[0]] * MAX_SCHEDULE_ENTRIES
    schedule = RobotSchedule.from_reported({"cleanSchedule2": rows})
    assert schedule is not None
    with pytest.raises(ScheduleFormatError, match="21"):
        schedule.create_entry(
            ScheduleEntry(
                days=frozenset({Day.FRIDAY}),
                local_time=time(8, 0),
            )
        )


def test_multiple_replace_at_limit_checks_capacity_after_removal() -> None:
    """A replacement that frees a row fits even when the list starts full."""
    rows = [MULTIPLE[0]] + [MULTIPLE[1]] * (MAX_SCHEDULE_ENTRIES - 1)
    schedule = RobotSchedule.from_reported({"cleanSchedule2": rows})
    assert schedule is not None
    replacement = ScheduleEntry(
        days=frozenset({Day.MONDAY, Day.SATURDAY}),
        local_time=time(8, 0),
    )
    replaced = schedule.create_entry(replacement, replace=True)
    assert len(replaced.entries) == MAX_SCHEDULE_ENTRIES
    assert replaced.entries[0].days == frozenset({Day.WEDNESDAY})
    assert replaced.entries[-1].days == frozenset({Day.MONDAY, Day.SATURDAY})

    with pytest.raises(ScheduleFormatError, match="21"):
        schedule.create_entry(
            ScheduleEntry(
                days=frozenset({Day.MONDAY}),
                local_time=time(8, 0),
            ),
            replace=True,
        )


def test_empty_schedule_uses_reported_capability() -> None:
    """A robot with no reported array can still start from cap.sched."""
    multiple = RobotSchedule.from_reported({"cap": {"sched": 2}})
    assert multiple is not None
    assert multiple.format is ScheduleFormat.MULTIPLE
    assert multiple.entries == ()
    daily = RobotSchedule.from_reported({"cap": {"sched": 0}})
    assert daily is not None
    assert daily.format is ScheduleFormat.DAILY
    assert len(daily.entries) == 7
    assert all(not entry.enabled for entry in daily.entries)
    assert RobotSchedule.from_reported({}) is None


@pytest.mark.asyncio
async def test_client_create_sends_full_state_and_waits_for_echo() -> None:
    """The delta carries the complete field, not a merge patch."""
    client = _ScheduleClient()
    _set_reported(client, {"cleanSchedule2": MULTIPLE})

    result = await client.create_schedule_entry(
        ScheduleEntry(
            days=frozenset({Day.FRIDAY}),
            local_time=time(8, 0),
            command={"command": "start"},
        )
    )

    assert len(client.published) == 1
    topic, payload = client.published[0]
    assert topic == "delta"
    assert json.loads(payload) == {
        "state": {"cleanSchedule2": result.to_wire_value()}
    }
    sent = json.loads(payload)["state"]["cleanSchedule2"]
    assert sent[0]["rowExtra"] == [1, 2, 3]
    assert sent[0]["start"]["keep"] == "yes"
    assert result.entries[0].days == frozenset({Day.MONDAY, Day.SATURDAY})
    assert result.entries[1].command == {
        "favorite_id": "desk",
        "pmap_id": "Ann's",
    }
    assert result.entries[2].days == frozenset({Day.FRIDAY})


@pytest.mark.asyncio
async def test_client_update_and_delete_use_reported_entries() -> None:
    """Client edit helpers rebuild the full field from the latest report."""
    client = _ScheduleClient()
    _set_reported(client, {"cleanSchedule2": MULTIPLE})
    schedule = client.schedule
    assert schedule is not None

    updated = await client.update_schedule_entry(
        schedule.entries[1],
        replace(schedule.entries[1], local_time=time(18, 30)),
    )
    assert updated.entries[1].local_time == time(18, 30)
    assert len(client.published) == 1

    deleted = await client.delete_schedule_entry(updated.entries[0])
    assert len(deleted.entries) == 1
    assert deleted.entries[0].days == frozenset({Day.WEDNESDAY})
    sent = json.loads(client.published[1][1])["state"]["cleanSchedule2"]
    assert len(sent) == 1
    assert sent[0]["opaque"] == 7


@pytest.mark.asyncio
async def test_client_refuses_stale_entry_after_external_edit() -> None:
    """A row removed by the app cannot redirect a pending edit to another."""
    client = _ScheduleClient()
    _set_reported(client, {"cleanSchedule2": MULTIPLE})
    schedule = client.schedule
    assert schedule is not None
    removed = schedule.entries[0]
    _set_reported(client, {"cleanSchedule2": [MULTIPLE[1]]})

    with pytest.raises(ScheduleFormatError, match="changed or is ambiguous"):
        await client.delete_schedule_entry(removed)
    assert client.published == []


@pytest.mark.asyncio
async def test_client_set_schedule_writes_the_given_shape() -> None:
    """The direct write path works without pre-existing schedule data."""
    client = _ScheduleClient()
    _set_reported(client, {"cap": {"sched": 2}})
    schedule = client.schedule
    assert schedule is not None
    updated = schedule.create_entry(
        ScheduleEntry(
            days=frozenset({Day.MONDAY}),
            local_time=time(8, 0),
        )
    )
    result = await client.set_schedule(updated)
    assert result == updated
    assert json.loads(client.published[0][1]) == {
        "state": {"cleanSchedule2": updated.to_wire_value()}
    }


@pytest.mark.asyncio
async def test_client_daily_enable_preserves_disabled_time_in_payload() -> (
    None
):
    """Enabling Sunday uses start and leaves Monday's stored time alone."""
    client = _ScheduleClient()
    _set_reported(client, {"cleanSchedule": DAILY})

    schedule = client.schedule
    assert schedule is not None
    result = await client.set_schedule_entry_enabled(
        schedule.entries[0], enabled=True
    )

    assert result.entries[0].command_name == DailyCycle.START.value
    assert result.entries[0].local_time == time(8, 15)
    assert result.to_wire_value()["h"] == DAILY["h"]
    assert result.to_wire_value()["m"] == DAILY["m"]


@pytest.mark.asyncio
async def test_client_timeout_raises_when_robot_does_not_confirm() -> None:
    """A publish alone is not confirmation."""
    client = _ScheduleClient(echo=False)
    _set_reported(client, {"cleanSchedule2": []})

    with pytest.raises(RoombaScheduleError, match="did not confirm"):
        await client.create_schedule_entry(
            ScheduleEntry(
                days=frozenset({Day.FRIDAY}),
                local_time=time(8, 0),
            ),
            timeout=0.01,
        )


@pytest.mark.asyncio
async def test_client_without_schedule_reports_unavailable() -> None:
    """A robot with no schedule field or capability refuses edits."""
    client = _ScheduleClient()
    assert client.schedule is None
    with pytest.raises(RoombaScheduleError, match="does not report"):
        await client.create_schedule_entry(
            ScheduleEntry(
                days=frozenset({Day.FRIDAY}),
                local_time=time(8, 0),
            )
        )


@pytest.mark.asyncio
async def test_client_write_refuses_format_mismatch() -> None:
    """Writing the other field would create a competing schedule."""
    client = _ScheduleClient()
    _set_reported(client, {"cleanSchedule": DAILY})
    multiple = RobotSchedule.from_reported({"cleanSchedule2": []})
    assert multiple is not None
    with pytest.raises(ScheduleFormatError, match="reports cleanSchedule"):
        await client.set_schedule(multiple)
    assert client.published == []


@pytest.mark.asyncio
async def test_concurrent_schedule_edits_are_serialized() -> None:
    """A second edit sees the first edit's echoed schedule."""
    client = _ScheduleClient(yield_publish=True)
    _set_reported(client, {"cleanSchedule2": []})
    first = ScheduleEntry(days=frozenset({Day.MONDAY}), local_time=time(8, 0))
    second = ScheduleEntry(
        days=frozenset({Day.TUESDAY}), local_time=time(9, 0)
    )

    await asyncio.gather(
        client.create_schedule_entry(first),
        client.create_schedule_entry(second),
    )

    assert len(client.published) == 2
    first_payload = json.loads(client.published[0][1])
    second_payload = json.loads(client.published[1][1])
    assert len(first_payload["state"]["cleanSchedule2"]) == 1
    assert len(second_payload["state"]["cleanSchedule2"]) == 2
    assert client.schedule is not None
    assert len(client.schedule.entries) == 2
