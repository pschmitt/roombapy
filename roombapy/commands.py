"""Typed Classic cleaning command builders.

The builders produce the vendor command dictionaries carried by
``RoombaClient.send_command()``, ``ScheduleEntry.command`` and recorded
``lastCommand`` objects. They do not perform I/O.

Room commands and area commands use different map version fields:

* ``clean_rooms_command()`` emits the app's room-only command shape:
  ``command`` is ``"clean"``, regions are bare ``region_id`` entries,
  and the active map version is sent as ``pmapv_id``.
* ``clean_areas_command()`` emits the app's typed area shape for rooms,
  zones and tags: ``command`` is ``"start"``, each region has a ``type``
  (``"rid"``, ``"zid"`` or ``"tag"``), per-area ``params`` are allowed,
  and the user-edited map version is sent as ``user_pmapv_id``.

Whole-home cleaning uses ``start_command()`` with no map fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum, IntFlag, StrEnum
from typing import TYPE_CHECKING, NotRequired, Required, TypedDict

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "AreaType",
    "CleaningPasses",
    "CleaningPreferences",
    "CommandParameters",
    "CommandPayload",
    "CommandRegion",
    "OperatingMode",
    "PadWetness",
    "PadWetnessFields",
    "RoomTarget",
    "VacuumPower",
    "ZoneTarget",
    "clean_areas_command",
    "clean_rooms_command",
    "start_command",
]


class OperatingMode(IntFlag):
    """Simultaneous robot operations in mission params and capabilities."""

    TRAVELING = 1
    VACUUMING = 2
    MOPPING = 4
    VIDEO_STREAMING = 8
    AIR_PURIFYING = 16
    COMBO_BIN_CLEANING = 32
    SCRUBBING = 64
    MOWING = 128
    MOP_ONLY = 256


class CleaningPasses(Enum):
    """Cleaning pass selection for a mission."""

    AUTO = False, False
    SINGLE = False, True
    DOUBLE = True, True

    @property
    def two_pass(self) -> bool:
        """Whether the mission uses two cleaning passes."""
        return bool(self.value[0])

    @property
    def no_auto_passes(self) -> bool:
        """Whether automatic pass selection is explicitly disabled."""
        return bool(self.value[1])


class VacuumPower(Enum):
    """Vacuum power selection encoded as carpetBoost and vacHigh."""

    LOW = False, False
    NORMAL = True, False
    HIGH = False, True

    @property
    def carpet_boost(self) -> bool:
        """Whether carpet boost is enabled."""
        return bool(self.value[0])

    @property
    def high_vacuum(self) -> bool:
        """Whether high vacuum power is enabled."""
        return bool(self.value[1])


class PadWetness(IntEnum):
    """Mop pad wetness level."""

    DAMP = 1
    MODERATE = 2
    WET = 3


class AreaType(StrEnum):
    """Typed area kind written into ``regions[].type``."""

    ROOM = "rid"
    ZONE = "zid"


@dataclass(frozen=True, slots=True, kw_only=True)
class CleaningPreferences:
    """Optional cleaning settings left out when unset."""

    passes: CleaningPasses | None = None
    vacuum_power: VacuumPower | None = None
    careful_drive: bool | None = None
    operating_mode: OperatingMode | None = None
    pad_wetness: PadWetness | None = None
    scrub: bool | None = None

    def __post_init__(self) -> None:
        """Reject combinations the Classic app does not send."""
        if self.passes is CleaningPasses.AUTO:
            msg = "Automatic passes are a persistent setting"
            raise ValueError(msg)
        mode = self.operating_mode
        if mode is not None and mode not in (
            OperatingMode.VACUUMING,
            OperatingMode.MOPPING,
            OperatingMode.VACUUMING | OperatingMode.MOPPING,
        ):
            msg = "Expected vacuuming, mopping or both"
            raise ValueError(msg)
        if self.vacuum_power is not None and mode is OperatingMode.MOPPING:
            msg = "Vacuum power requires vacuuming"
            raise ValueError(msg)
        if (
            self.pad_wetness is not None or self.scrub is not None
        ) and mode is OperatingMode.VACUUMING:
            msg = "Pad settings require mopping"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class RoomTarget:
    """A room and optional settings for one cleaning area."""

    room_id: str
    preferences: CleaningPreferences | None = None

    def __post_init__(self) -> None:
        """Reject an empty room ID."""
        if not self.room_id:
            msg = "Expected a nonempty room ID"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class ZoneTarget:
    """A cleaning zone and optional settings for one cleaning area."""

    zone_id: str
    preferences: CleaningPreferences | None = None

    def __post_init__(self) -> None:
        """Reject an empty zone ID."""
        if not self.zone_id:
            msg = "Expected a nonempty zone ID"
            raise ValueError(msg)


class PadWetnessFields(TypedDict, total=False):
    """Pad wetness pair or mop plate level in command params."""

    disposable: int
    reusable: int
    padPlate: int


class CommandParameters(TypedDict, total=False):
    """Params accepted on a command or on one typed area."""

    operatingMode: int
    twoPass: bool
    noAutoPasses: bool
    carpetBoost: bool
    vacHigh: bool
    gentleMode: int
    padWetness: PadWetnessFields
    swScrub: int


class CommandRegion(TypedDict):
    """One region entry in a cleaning command."""

    region_id: str
    type: NotRequired[str]
    params: NotRequired[CommandParameters]


class CommandPayload(TypedDict, total=False):
    """Full vendor command shape sent on the ``cmd`` topic."""

    command: Required[str]
    time: int
    initiator: str
    pmap_id: str
    pmapv_id: str
    user_pmapv_id: str
    ordered: int
    regions: list[CommandRegion]
    params: CommandParameters


def _encode_preferences(
    preferences: CleaningPreferences | None,
) -> CommandParameters:
    if preferences is None:
        return {}
    params: CommandParameters = {}
    passes = preferences.passes
    if passes is not None:
        params["twoPass"] = passes.two_pass
        params["noAutoPasses"] = passes.no_auto_passes
    power = preferences.vacuum_power
    if power is not None:
        params["carpetBoost"] = power.carpet_boost
        params["vacHigh"] = power.high_vacuum
    drive = preferences.careful_drive
    if drive is not None:
        params["gentleMode"] = int(drive)
    mode = preferences.operating_mode
    if mode is not None:
        params["operatingMode"] = int(mode)
    wetness = preferences.pad_wetness
    if wetness is not None:
        params["padWetness"] = {
            "disposable": int(wetness),
            "reusable": int(wetness),
        }
    scrub = preferences.scrub
    if scrub is not None:
        params["swScrub"] = int(scrub)
    return params


def _require_text(value: str, name: str) -> None:
    if not value:
        msg = f"Expected a nonempty {name}"
        raise ValueError(msg)


def start_command(
    *, preferences: CleaningPreferences | None = None
) -> CommandPayload:
    """Build a whole-home cleaning command without map fields."""
    payload: CommandPayload = {"command": "start"}
    params = _encode_preferences(preferences)
    if params:
        payload["params"] = params
    return payload


def clean_rooms_command(
    *,
    map_id: str,
    map_version_id: str,
    room_ids: Sequence[str],
    ordered: bool = False,
) -> CommandPayload:
    """Build the room-only command shape with an active map revision.

    This shape uses ``pmapv_id`` and bare ``region_id`` entries. Use
    :func:`clean_areas_command` for zones, tags, per-room settings or
    the user-edited map revision.
    """
    _require_text(map_id, "map ID")
    _require_text(map_version_id, "map version ID")
    if isinstance(room_ids, str) or not room_ids:
        msg = "Expected a nonempty sequence of room IDs"
        raise ValueError(msg)
    for room_id in room_ids:
        if not room_id.isascii() or not room_id.isdecimal():
            msg = "Expected a decimal room ID"
            raise ValueError(msg)
    return {
        "command": "clean",
        "ordered": int(ordered),
        "regions": [{"region_id": room_id} for room_id in room_ids],
        "pmap_id": map_id,
        "pmapv_id": map_version_id,
    }


def clean_areas_command(
    *,
    map_id: str,
    user_map_version_id: str,
    targets: Sequence[RoomTarget | ZoneTarget] = (),
    ordered: bool = False,
    preferences: CleaningPreferences | None = None,
) -> CommandPayload:
    """Build a typed room, zone or tag cleaning command.

    The map and user-edited version IDs are required. Each room or zone
    keeps its position and may carry its own settings.
    """
    _require_text(map_id, "map ID")
    _require_text(user_map_version_id, "user map version ID")
    if not targets:
        msg = "Select at least one room or zone"
        raise ValueError(msg)
    regions: list[CommandRegion] = []
    for target in targets:
        if isinstance(target, RoomTarget):
            region: CommandRegion = {
                "region_id": target.room_id,
                "type": AreaType.ROOM.value,
            }
        else:
            region = {
                "region_id": target.zone_id,
                "type": AreaType.ZONE.value,
            }
        params = _encode_preferences(target.preferences)
        if params:
            region["params"] = params
        regions.append(region)
    payload = start_command(preferences=preferences)
    payload["ordered"] = int(ordered)
    payload["regions"] = regions
    payload["pmap_id"] = map_id
    payload["user_pmapv_id"] = user_map_version_id
    return payload
