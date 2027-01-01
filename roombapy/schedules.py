"""Typed cleaning schedules for Classic robots.

The robot reports one of two schedule shapes, never both:

``cleanSchedule``
    One slot per weekday. The Sunday-first ``cycle`` array holds
    ``"none"``, ``"clean"``, ``"quick"`` or ``"start"``; ``h`` and ``m``
    keep the time for disabled days too. The app offers start times in
    quarter-hour steps.

``cleanSchedule2``
    Up to 21 entries. Each entry has ``enabled``, ``type`` (0 weekly,
    1 one-time), ``start`` with Sunday-based ``day`` values, hour and
    minute, and a ``cmd`` object or ``cmdStr`` single-quoted JSON string.
    Entries this module does not edit are carried through unchanged,
    including unknown keys and the original ``cmd``/``cmdStr`` encoding.

The wire day index is Sunday=0 through Saturday=6; the public API uses
:class:`calendar.Day`, where Monday is 0 and Sunday is 6.
"""

from __future__ import annotations

import json
from calendar import Day
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from datetime import time
from enum import StrEnum
from typing import Any, Literal, Self

__all__ = [
    "MAX_SCHEDULE_ENTRIES",
    "DailyCycle",
    "RobotSchedule",
    "ScheduleEntry",
    "ScheduleFormat",
    "ScheduleFormatError",
]

MAX_SCHEDULE_ENTRIES = 21
_WEEK = (
    Day.SUNDAY,
    Day.MONDAY,
    Day.TUESDAY,
    Day.WEDNESDAY,
    Day.THURSDAY,
    Day.FRIDAY,
    Day.SATURDAY,
)
_WIRE_DAY = {day: index for index, day in enumerate(_WEEK)}
_DAILY_CYCLES = frozenset({"none", "clean", "quick", "start"})
_START_CYCLES = frozenset({"start", "clean", "quick"})


class ScheduleFormatError(ValueError):
    """The schedule shape or a requested edit is invalid."""


class ScheduleFormat(StrEnum):
    """Which schedule field the robot uses."""

    DAILY = "cleanSchedule"
    MULTIPLE = "cleanSchedule2"


class DailyCycle(StrEnum):
    """Cycle stored for one day in the legacy ``cleanSchedule``."""

    NONE = "none"
    CLEAN = "clean"
    QUICK = "quick"
    START = "start"


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    """One cleaning time in either schedule shape.

    For ``cleanSchedule`` every entry covers one day; disabled entries
    retain their local time and carry the ``"none"`` cycle. For
    ``cleanSchedule2`` an entry may cover several days and its
    ``command`` is the command object stored in the row.
    """

    days: frozenset[Day]
    local_time: time
    enabled: bool = True
    repeats_weekly: bool = True
    command: Mapping[str, Any] = field(
        default_factory=lambda: {"command": "start"}
    )
    _raw: Mapping[str, Any] = field(
        default_factory=dict, repr=False, compare=False
    )
    _start_raw: Mapping[str, Any] = field(
        default_factory=dict, repr=False, compare=False
    )
    _command_field: Literal["cmd", "cmdStr"] = field(
        default="cmd", repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Validate fields that are invalid in every schedule shape."""
        object.__setattr__(self, "days", frozenset(self.days))
        if not self.days:
            msg = "A schedule entry needs at least one day"
            raise ScheduleFormatError(msg)
        if any(type(day) is not Day for day in self.days):
            msg = "Schedule days must be calendar.Day"
            raise ScheduleFormatError(msg)
        local_time = self.local_time
        if (
            local_time.tzinfo is not None
            or local_time.second
            or local_time.microsecond
        ):
            msg = "Schedule times need local hour and minute precision"
            raise ScheduleFormatError(msg)
        command = self.command
        if not isinstance(command, Mapping):
            msg = "Schedule command must be a mapping"
            raise ScheduleFormatError(msg)
        if "command" in command and not isinstance(command["command"], str):
            msg = "Schedule command.command must be a string"
            raise ScheduleFormatError(msg)
        object.__setattr__(self, "command", deepcopy(dict(command)))
        object.__setattr__(self, "_raw", deepcopy(dict(self._raw)))
        object.__setattr__(self, "_start_raw", deepcopy(dict(self._start_raw)))

    @property
    def command_name(self) -> str:
        """Command name, using the firmware default when absent."""
        value = self.command.get("command")
        return value if isinstance(value, str) else "start"

    @property
    def wire_days(self) -> list[int]:
        """Sunday-based day indices in the order written to the robot."""
        return sorted(_WIRE_DAY[day] for day in self.days)

    def to_wire_row(self) -> dict[str, Any]:
        """Build the ``cleanSchedule2`` row for this entry."""
        row = deepcopy(dict(self._raw))
        row["enabled"] = self.enabled
        row["type"] = 0 if self.repeats_weekly else 1
        start = deepcopy(dict(self._start_raw))
        start["day"] = self.wire_days
        start["hour"] = self.local_time.hour
        start["min"] = self.local_time.minute
        row["start"] = start
        if self._command_field == "cmdStr":
            row.pop("cmd", None)
            raw_str = self._raw.get("cmdStr")
            if isinstance(raw_str, str) and _decode_command(raw_str) == dict(
                self.command
            ):
                row["cmdStr"] = raw_str
            else:
                row["cmdStr"] = _encode_command(self.command)
        else:
            row.pop("cmdStr", None)
            raw_cmd = self._raw.get("cmd")
            if isinstance(raw_cmd, Mapping) and dict(raw_cmd) == dict(
                self.command
            ):
                row["cmd"] = deepcopy(dict(raw_cmd))
            else:
                row["cmd"] = deepcopy(dict(self.command))
        return row

    def preserve_metadata(self, target: ScheduleEntry) -> ScheduleEntry:
        """Return ``target`` carrying this entry's unchanged wire fields."""
        return dataclass_replace(
            target,
            _raw=self._raw,
            _start_raw=self._start_raw,
            _command_field=self._command_field,
        )

    def as_new(self) -> ScheduleEntry:
        """Return this entry as a new multiple-schedule row."""
        return dataclass_replace(
            self, _raw={}, _start_raw={}, _command_field="cmd"
        )


@dataclass(frozen=True, slots=True)
class RobotSchedule:
    """A typed view of the robot's reported schedule."""

    format: ScheduleFormat
    entries: tuple[ScheduleEntry, ...]
    _raw: Mapping[str, Any] = field(
        default_factory=dict, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Check invariants that make serialization unambiguous."""
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(self, "_raw", deepcopy(dict(self._raw)))
        if self.format is ScheduleFormat.DAILY:
            if len(self.entries) != len(_WEEK):
                msg = "A daily schedule has seven weekday slots"
                raise ScheduleFormatError(msg)
            for day, entry in zip(_WEEK, self.entries, strict=True):
                if entry.days != frozenset({day}):
                    msg = "Daily schedule slots must follow Sunday to Saturday"
                    raise ScheduleFormatError(msg)
                if not entry.repeats_weekly:
                    msg = "Daily schedules repeat weekly"
                    raise ScheduleFormatError(msg)
        elif len(self.entries) > MAX_SCHEDULE_ENTRIES:
            msg = f"Multiple schedules allow at most {MAX_SCHEDULE_ENTRIES}"
            raise ScheduleFormatError(msg)

    @classmethod
    def from_reported(
        cls, reported: Mapping[str, Any]
    ) -> RobotSchedule | None:
        """Read the schedule from a reported shadow document.

        Returns ``None`` only when the robot reports neither a schedule
        field nor a known ``cap.sched`` capability.
        """
        has_daily = "cleanSchedule" in reported
        has_multiple = "cleanSchedule2" in reported
        if has_daily and has_multiple:
            msg = "Robot reports both cleanSchedule and cleanSchedule2"
            raise ScheduleFormatError(msg)
        if has_multiple:
            multiple = [
                _parse_multiple_entry(row)
                for row in _require_list(
                    reported["cleanSchedule2"], "cleanSchedule2"
                )
            ]
            return cls(ScheduleFormat.MULTIPLE, tuple(multiple))
        if has_daily:
            daily, raw = _parse_daily(reported["cleanSchedule"])
            return cls(ScheduleFormat.DAILY, daily, raw)

        capability = reported.get("cap")
        if isinstance(capability, Mapping) and "sched" in capability:
            sched = capability["sched"]
            if type(sched) is int and sched == 0:
                return cls(ScheduleFormat.DAILY, _empty_daily_entries())
            if type(sched) is int and sched in (1, 2, 3):
                return cls(ScheduleFormat.MULTIPLE, ())
        return None

    @property
    def key(self) -> str:
        """The reported field name this schedule is written under."""
        return self.format.value

    def to_wire_value(self) -> Any:
        """Return the value written under :attr:`key` in a delta."""
        if self.format is ScheduleFormat.DAILY:
            cycles = [entry.command_name for entry in self.entries]
            for index, entry in enumerate(self.entries):
                if not entry.enabled:
                    cycles[index] = DailyCycle.NONE.value
                elif cycles[index] not in _START_CYCLES:
                    msg = f"Unknown daily cycle {cycles[index]!r}"
                    raise ScheduleFormatError(msg)
            value = deepcopy(dict(self._raw))
            value["cycle"] = cycles
            value["h"] = [entry.local_time.hour for entry in self.entries]
            value["m"] = [entry.local_time.minute for entry in self.entries]
            return value

        return [entry.to_wire_row() for entry in self.entries]

    def to_wire(self) -> dict[str, Any]:
        """Return the full ``{field: value}`` state update."""
        return {self.key: self.to_wire_value()}

    def create_entry(
        self, entry: ScheduleEntry, *, replace: bool = False
    ) -> Self:
        """Add one cleaning while preserving unrelated entries.

        On a daily schedule the entry's days are filled with the same
        time and cycle; an already enabled day is refused unless
        ``replace`` is true. On a multiple-entry schedule a row is
        appended; with ``replace`` the new entry's days are first
        removed from other rows.
        """
        if self.format is ScheduleFormat.DAILY:
            if not entry.repeats_weekly:
                msg = "Daily schedules repeat weekly"
                raise ScheduleFormatError(msg)
            if entry.enabled and entry.command_name not in _START_CYCLES:
                msg = f"Unknown daily cycle {entry.command_name!r}"
                raise ScheduleFormatError(msg)
            _validate_daily_time(entry.local_time)
            entries = list(self.entries)
            for day in entry.days:
                index = _WIRE_DAY[day]
                current = entries[index]
                if current.enabled and not replace:
                    msg = f"{day.name.title()} already has a cleaning"
                    raise ScheduleFormatError(msg)
                cycle = (
                    entry.command_name
                    if entry.enabled
                    else DailyCycle.NONE.value
                )
                entries[index] = ScheduleEntry(
                    days=frozenset({day}),
                    local_time=entry.local_time,
                    enabled=entry.enabled,
                    repeats_weekly=True,
                    command={"command": cycle},
                )
            return dataclass_replace(self, entries=tuple(entries))

        entries = list(self.entries)
        if replace:
            trimmed: list[ScheduleEntry] = []
            for current in entries:
                remaining = current.days - entry.days
                if remaining == current.days:
                    trimmed.append(current)
                elif remaining:
                    trimmed.append(dataclass_replace(current, days=remaining))
            entries = trimmed
        if len(entries) >= MAX_SCHEDULE_ENTRIES:
            msg = f"Multiple schedules allow at most {MAX_SCHEDULE_ENTRIES}"
            raise ScheduleFormatError(msg)
        entries.append(entry.as_new())
        return dataclass_replace(self, entries=tuple(entries))

    def update_entry(
        self, entry: ScheduleEntry, updated: ScheduleEntry
    ) -> Self:
        """Replace one entry while keeping every other entry unchanged.

        ``entry`` must match exactly one entry in the current report so a
        concurrent edit cannot redirect the change to another row.
        """
        index, current = self._entry_for(entry)
        if self.format is ScheduleFormat.DAILY:
            if updated.days != current.days:
                msg = "Daily schedule entries cannot move to another weekday"
                raise ScheduleFormatError(msg)
            if not updated.repeats_weekly:
                msg = "Daily schedules repeat weekly"
                raise ScheduleFormatError(msg)
            if updated.local_time != current.local_time:
                _validate_daily_time(updated.local_time)
            if updated.enabled and updated.command_name not in _START_CYCLES:
                msg = f"Unknown daily cycle {updated.command_name!r}"
                raise ScheduleFormatError(msg)
            cycle = (
                updated.command_name
                if updated.enabled
                else DailyCycle.NONE.value
            )
            entries = list(self.entries)
            entries[index] = dataclass_replace(
                current,
                local_time=updated.local_time,
                enabled=updated.enabled,
                command={"command": cycle},
            )
            return dataclass_replace(self, entries=tuple(entries))

        entries = list(self.entries)
        entries[index] = current.preserve_metadata(updated)
        return dataclass_replace(self, entries=tuple(entries))

    def delete_entry(self, entry: ScheduleEntry) -> Self:
        """Disable a daily slot or remove a multiple-entry row."""
        index, current = self._entry_for(entry)
        if self.format is ScheduleFormat.DAILY:
            entries = list(self.entries)
            entries[index] = dataclass_replace(
                current,
                enabled=False,
                command={"command": DailyCycle.NONE.value},
            )
            return dataclass_replace(self, entries=tuple(entries))
        entries = list(self.entries)
        del entries[index]
        return dataclass_replace(self, entries=tuple(entries))

    def set_entry_enabled(
        self, entry: ScheduleEntry, *, enabled: bool
    ) -> Self:
        """Enable or disable one entry without changing its time."""
        index, current = self._entry_for(entry)
        if not isinstance(enabled, bool):
            msg = "enabled must be a boolean"
            raise ScheduleFormatError(msg)
        if self.format is ScheduleFormat.DAILY:
            if enabled:
                if current.enabled or current.command_name in _START_CYCLES:
                    cycle = current.command_name
                else:
                    cycle = DailyCycle.START.value
            else:
                cycle = DailyCycle.NONE.value
            entries = list(self.entries)
            entries[index] = dataclass_replace(
                current,
                enabled=enabled,
                command={"command": cycle},
            )
            return dataclass_replace(self, entries=tuple(entries))
        entries = list(self.entries)
        entries[index] = dataclass_replace(current, enabled=enabled)
        return dataclass_replace(self, entries=tuple(entries))

    def _entry_for(self, entry: ScheduleEntry) -> tuple[int, ScheduleEntry]:
        matches = [
            (index, current)
            for index, current in enumerate(self.entries)
            if current == entry
        ]
        if len(matches) != 1:
            msg = "Schedule entry changed or is ambiguous"
            raise ScheduleFormatError(msg)
        return matches[0]


def _require_list(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        msg = f"{name} must be a list"
        raise ScheduleFormatError(msg)
    return value


def _strict_int(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        msg = f"{name} must be an integer in {low}-{high}"
        raise ScheduleFormatError(msg)
    return value


def _validate_daily_time(local_time: time) -> None:
    if local_time.minute % 15:
        msg = "Daily schedule times use quarter-hour steps"
        raise ScheduleFormatError(msg)


def _empty_daily_entries() -> tuple[ScheduleEntry, ...]:
    return tuple(
        ScheduleEntry(
            days=frozenset({day}),
            local_time=time(0, 0),
            enabled=False,
            repeats_weekly=True,
            command={"command": DailyCycle.NONE.value},
        )
        for day in _WEEK
    )


def _parse_daily(
    raw: Any,
) -> tuple[tuple[ScheduleEntry, ...], Mapping[str, Any]]:
    if not isinstance(raw, Mapping):
        msg = "cleanSchedule must be an object"
        raise ScheduleFormatError(msg)
    for key in ("cycle", "h", "m"):
        if key not in raw:
            msg = f"cleanSchedule is missing {key!r}"
            raise ScheduleFormatError(msg)
    cycles = _require_list(raw["cycle"], "cleanSchedule.cycle")
    hours = _require_list(raw["h"], "cleanSchedule.h")
    minutes = _require_list(raw["m"], "cleanSchedule.m")
    if (
        len(cycles) != len(_WEEK)
        or len(hours) != len(_WEEK)
        or len(minutes) != len(_WEEK)
    ):
        msg = "Daily schedule arrays must have seven entries"
        raise ScheduleFormatError(msg)
    entries: list[ScheduleEntry] = []
    for day, cycle, hour, minute in zip(
        _WEEK, cycles, hours, minutes, strict=True
    ):
        if not isinstance(cycle, str) or cycle not in _DAILY_CYCLES:
            msg = f"Unknown daily cycle {cycle!r}"
            raise ScheduleFormatError(msg)
        entries.append(
            ScheduleEntry(
                days=frozenset({day}),
                local_time=time(
                    _strict_int(hour, "cleanSchedule.h", 0, 23),
                    _strict_int(minute, "cleanSchedule.m", 0, 59),
                ),
                enabled=cycle != DailyCycle.NONE.value,
                repeats_weekly=True,
                command={"command": cycle},
            )
        )
    return tuple(entries), dict(raw)


def _parse_start(
    raw: Mapping[str, Any],
) -> tuple[frozenset[Day], time, Mapping[str, Any]]:
    start = raw.get("start")
    if not isinstance(start, Mapping):
        msg = "Schedule entry is missing 'start' object"
        raise ScheduleFormatError(msg)
    for key in ("day", "hour", "min"):
        if key not in start:
            msg = f"Schedule entry start is missing {key!r}"
            raise ScheduleFormatError(msg)
    day_values = _require_list(start["day"], "Schedule start.day")
    if not day_values:
        msg = "Schedule start.day cannot be empty"
        raise ScheduleFormatError(msg)
    days = frozenset(
        _WEEK[_strict_int(day, "Schedule start.day", 0, 6)]
        for day in day_values
    )
    hour = _strict_int(start["hour"], "Schedule start.hour", 0, 23)
    minute = _strict_int(start["min"], "Schedule start.min", 0, 59)
    return days, time(hour, minute), start


def _parse_command(
    raw: Mapping[str, Any],
) -> tuple[dict[str, Any], Literal["cmd", "cmdStr"]]:
    has_cmd = "cmd" in raw
    has_cmd_str = "cmdStr" in raw
    if has_cmd == has_cmd_str:
        msg = "Schedule entry needs exactly one of 'cmd' or 'cmdStr'"
        raise ScheduleFormatError(msg)
    if has_cmd:
        command_value = raw["cmd"]
        if not isinstance(command_value, Mapping):
            msg = "Schedule entry 'cmd' must be an object"
            raise ScheduleFormatError(msg)
        return dict(command_value), "cmd"
    command_value = raw["cmdStr"]
    if not isinstance(command_value, str):
        msg = "Schedule entry 'cmdStr' must be a string"
        raise ScheduleFormatError(msg)
    return _decode_command(command_value), "cmdStr"


def _decode_command(command_value: str) -> dict[str, Any]:
    try:
        decoded = json.loads(command_value.replace("'", '"'))
    except json.JSONDecodeError as err:
        msg = "Schedule entry 'cmdStr' is not JSON"
        raise ScheduleFormatError(msg) from err
    if not isinstance(decoded, Mapping):
        msg = "Schedule entry 'cmdStr' must encode an object"
        raise ScheduleFormatError(msg)
    return dict(decoded)


def _parse_multiple_entry(raw: Any) -> ScheduleEntry:
    if not isinstance(raw, Mapping):
        msg = "cleanSchedule2 entries must be objects"
        raise ScheduleFormatError(msg)
    if "enabled" not in raw:
        msg = "Schedule entry is missing 'enabled'"
        raise ScheduleFormatError(msg)
    enabled = raw["enabled"]
    if type(enabled) is not bool:
        msg = "Schedule entry 'enabled' must be boolean"
        raise ScheduleFormatError(msg)
    if "type" not in raw:
        msg = "Schedule entry is missing 'type'"
        raise ScheduleFormatError(msg)
    frequency = _strict_int(raw["type"], "Schedule entry 'type'", 0, 1)
    days, local_time, start = _parse_start(raw)
    command, command_field = _parse_command(raw)
    return ScheduleEntry(
        days=days,
        local_time=local_time,
        enabled=enabled,
        repeats_weekly=frequency == 0,
        command=command,
        _raw=dict(raw),
        _start_raw=dict(start),
        _command_field=command_field,
    )


def _encode_command(command: Mapping[str, Any]) -> str:
    r"""Encode a command as the single-quoted JSON used by ``cmdStr``.

    Firmware turns apostrophes back into quotes before parsing, so an
    apostrophe inside a value is escaped as ``\\u0027`` first.
    """
    encoded = json.dumps(dict(command), sort_keys=True).replace("'", r"\u0027")
    return encoded.replace('"', "'")
