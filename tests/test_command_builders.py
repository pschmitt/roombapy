"""Typed cleaning command builders and the send_command payload path."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest
from roombapy import (
    CleaningPasses,
    CleaningPreferences,
    OperatingMode,
    PadWetness,
    RoombaClient,
    RoombaScopeError,
    RoomTarget,
    VacuumPower,
    ZoneTarget,
    clean_areas_command,
    clean_rooms_command,
    start_command,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def test_start_command_omits_map_fields_and_unset_preferences() -> None:
    """Whole-home cleaning only carries the options the caller chose."""
    assert start_command() == {"command": "start"}

    payload = start_command(
        preferences=CleaningPreferences(
            passes=CleaningPasses.DOUBLE,
            vacuum_power=VacuumPower.NORMAL,
            careful_drive=False,
        )
    )
    assert payload == {
        "command": "start",
        "params": {
            "twoPass": True,
            "noAutoPasses": True,
            "carpetBoost": True,
            "vacHigh": False,
            "gentleMode": 0,
        },
    }
    params = payload["params"]
    assert type(params["gentleMode"]) is int


def test_mode_pad_and_scrub_preferences_use_integer_codes() -> None:
    """Combined mode, wetness and SmartScrub keep their wire types."""
    payload = start_command(
        preferences=CleaningPreferences(
            operating_mode=OperatingMode.VACUUMING | OperatingMode.MOPPING,
            pad_wetness=PadWetness.MODERATE,
            scrub=True,
        )
    )
    assert payload["params"] == {
        "operatingMode": 6,
        "padWetness": {"disposable": 2, "reusable": 2},
        "swScrub": 1,
    }
    assert type(payload["params"]["swScrub"]) is int
    assert type(payload["params"]["padWetness"]["disposable"]) is int

    scrub_off = start_command(
        preferences=CleaningPreferences(
            operating_mode=OperatingMode.MOPPING,
            scrub=False,
        )
    )
    assert scrub_off["params"] == {"operatingMode": 4, "swScrub": 0}


@pytest.mark.parametrize(
    "factory",
    [
        lambda: CleaningPreferences(passes=CleaningPasses.AUTO),
        lambda: CleaningPreferences(operating_mode=OperatingMode.MOP_ONLY),
        lambda: CleaningPreferences(operating_mode=OperatingMode.SCRUBBING),
        lambda: CleaningPreferences(
            operating_mode=OperatingMode.VIDEO_STREAMING
        ),
        lambda: CleaningPreferences(
            operating_mode=OperatingMode.MOPPING,
            vacuum_power=VacuumPower.NORMAL,
        ),
        lambda: CleaningPreferences(
            operating_mode=OperatingMode.VACUUMING,
            pad_wetness=PadWetness.DAMP,
        ),
        lambda: CleaningPreferences(
            operating_mode=OperatingMode.VACUUMING,
            scrub=True,
        ),
    ],
)
def test_invalid_preference_combinations_are_rejected(
    factory: Callable[[], CleaningPreferences],
) -> None:
    """Unsupported mode or conflicting settings fail before publication."""
    with pytest.raises(ValueError):
        start_command(preferences=factory())


def test_clean_rooms_command_uses_clean_shape_and_active_version() -> None:
    """The room-only shape keeps bare regions and pmapv_id."""
    payload = clean_rooms_command(
        map_id="floor",
        map_version_id="active-revision",
        room_ids=["2", "1"],
        ordered=True,
    )
    assert payload == {
        "command": "clean",
        "ordered": 1,
        "regions": [{"region_id": "2"}, {"region_id": "1"}],
        "pmap_id": "floor",
        "pmapv_id": "active-revision",
    }
    assert type(payload["ordered"]) is int


@pytest.mark.parametrize(
    "kwargs",
    [
        {"map_id": "", "map_version_id": "v", "room_ids": ["1"]},
        {"map_id": "floor", "map_version_id": "", "room_ids": ["1"]},
        {"map_id": "floor", "map_version_id": "v", "room_ids": []},
        {"map_id": "floor", "map_version_id": "v", "room_ids": "1"},
        {"map_id": "floor", "map_version_id": "v", "room_ids": ["-1"]},
        {"map_id": "floor", "map_version_id": "v", "room_ids": ["1a"]},
    ],
)
def test_clean_rooms_command_rejects_bad_selection(
    kwargs: dict[str, object],
) -> None:
    """Empty, non-decimal or unterminated room selections are refused."""
    with pytest.raises(ValueError):
        clean_rooms_command(**kwargs)  # type: ignore[arg-type]


def test_clean_areas_command_keeps_order_ids_and_per_area_settings() -> None:
    """Typed rooms, zones and per-area params use the user map version."""
    combined = CleaningPreferences(
        operating_mode=OperatingMode.VACUUMING | OperatingMode.MOPPING,
        pad_wetness=PadWetness.MODERATE,
        scrub=False,
    )
    mop = CleaningPreferences(
        operating_mode=OperatingMode.MOPPING,
        pad_wetness=PadWetness.WET,
        scrub=True,
    )
    payload = clean_areas_command(
        map_id="floor",
        user_map_version_id="user-revision",
        ordered=True,
        preferences=CleaningPreferences(
            passes=CleaningPasses.SINGLE,
        ),
        targets=[
            RoomTarget("3", combined),
            ZoneTarget("3", mop),
        ],
    )
    assert payload == {
        "command": "start",
        "params": {"twoPass": False, "noAutoPasses": True},
        "pmap_id": "floor",
        "user_pmapv_id": "user-revision",
        "ordered": 1,
        "regions": [
            {
                "region_id": "3",
                "type": "rid",
                "params": {
                    "operatingMode": 6,
                    "padWetness": {"disposable": 2, "reusable": 2},
                    "swScrub": 0,
                },
            },
            {
                "region_id": "3",
                "type": "zid",
                "params": {
                    "operatingMode": 4,
                    "padWetness": {"disposable": 3, "reusable": 3},
                    "swScrub": 1,
                },
            },
        ],
    }
    assert "pmapv_id" not in payload
    assert type(payload["regions"][0]["params"]["swScrub"]) is int


def test_clean_areas_command_requires_map_version_and_targets() -> None:
    """Area commands cannot silently become whole-home commands."""
    for kwargs in (
        {
            "map_id": "",
            "user_map_version_id": "u",
            "targets": [RoomTarget("1")],
        },
        {
            "map_id": "m",
            "user_map_version_id": "",
            "targets": [RoomTarget("1")],
        },
        {"map_id": "m", "user_map_version_id": "u", "targets": []},
    ):
        with pytest.raises(ValueError):
            clean_areas_command(**kwargs)
    with pytest.raises(ValueError, match="room ID"):
        RoomTarget("")
    with pytest.raises(ValueError, match="zone ID"):
        ZoneTarget("")


class _Capturing(RoombaClient):
    """Capture command publications without a broker."""

    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def _publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, payload))


def test_send_command_accepts_a_built_payload() -> None:
    """A command payload gets the normal envelope without a raw dict copy."""
    client = _Capturing()
    payload = clean_areas_command(
        map_id="floor",
        user_map_version_id="user",
        targets=[RoomTarget("1"), ZoneTarget("2")],
        ordered=False,
    )
    asyncio.run(client.send_command(payload))

    assert len(client.published) == 1
    topic, encoded = client.published[0]
    assert topic == "cmd"
    sent = json.loads(encoded)
    assert sent["command"] == "start"
    assert sent["initiator"] == "localApp"
    assert type(sent["time"]) is int
    assert sent["pmap_id"] == "floor"
    assert sent["user_pmapv_id"] == "user"
    assert sent["ordered"] == 0
    assert sent["regions"] == [
        {"region_id": "1", "type": "rid"},
        {"region_id": "2", "type": "zid"},
    ]


def test_send_command_payload_still_honours_region_scope_guard() -> None:
    """The empty-regions guard also applies to prebuilt payloads."""
    client = _Capturing()
    with pytest.raises(RoombaScopeError):
        asyncio.run(client.send_command({"command": "start", "regions": []}))


def test_send_command_rejects_payload_with_separate_params() -> None:
    """Do not allow ambiguous payload plus params arguments."""
    client = _Capturing()
    with pytest.raises(TypeError, match="cannot be combined"):
        asyncio.run(client.send_command({"command": "start"}, {"ordered": 1}))
