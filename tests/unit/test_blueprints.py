"""The shipped automation blueprints, run by Home Assistant itself."""

from __future__ import annotations

import logging
import shutil
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import voluptuous as vol
from homeassistant.helpers import config_validation as cv
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant, ServiceCall

BLUEPRINTS = (
    Path(__file__).parents[2] / "custom_components" / "aegis_ajax" / "blueprints" / "automation"
)
PANEL = "alarm_control_panel.home"
EVENT = "event.hub_security_event"


@pytest.fixture
def notified(hass: HomeAssistant) -> list[ServiceCall]:
    return async_mock_service(hass, "notify", "phone")


async def _use(hass: HomeAssistant, tmp_path: Path, name: str, **inputs: object) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation"
    target.mkdir(parents=True)
    shutil.copy(BLUEPRINTS / name, target / name)
    config = {
        "id": "test",
        "alias": "test",
        "use_blueprint": {"path": name, "input": {"notify_service": "notify.phone", **inputs}},
    }
    assert await async_setup_component(hass, "automation", {"automation": [config]})
    await hass.async_block_till_done()
    state = hass.states.get("automation.test")
    assert state is not None
    assert state.state == "on"


async def _pass_minutes(hass: HomeAssistant, minutes: int) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("day", "expected"), [({}, 1), ({"send_day": "0"}, 1), ({"send_day": "1"}, 0)]
)
async def test_low_battery_summary_is_sent_on_its_day(
    hass: HomeAssistant,
    tmp_path: Path,
    freezer: FrozenDateTimeFactory,
    notified: list[ServiceCall],
    day: dict[str, str],
    expected: int,
) -> None:
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to("2026-12-21 08:59:50+00:00")  # a Monday
    hass.states.async_set("sensor.door_battery", "5", {"friendly_name": "Door"})
    await _use(
        hass, tmp_path, "low_battery_weekly.yaml", battery_sensors=["sensor.door_battery"], **day
    )

    freezer.move_to("2026-12-21 09:00:01+00:00")
    await _pass_minutes(hass, 0)
    # Off again, or its timer for the next day outlives the test.
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": "automation.test"}, blocking=True
    )

    assert len(notified) == expected


@pytest.mark.parametrize(
    ("panel", "expected"),
    [
        ("armed_away", 1),
        ("armed_home", 1),
        ("armed_night", 1),
        ("armed_custom_bypass", 1),
        ("arming", 1),
        ("disarmed", 0),
    ],
)
async def test_door_warning_covers_every_armed_mode(
    hass: HomeAssistant,
    tmp_path: Path,
    notified: list[ServiceCall],
    panel: str,
    expected: int,
) -> None:
    hass.states.async_set("binary_sensor.door", "off")
    hass.states.async_set(PANEL, panel)
    await _use(
        hass,
        tmp_path,
        "door_opened_while_armed.yaml",
        alarm_entity=PANEL,
        door_sensor="binary_sensor.door",
    )

    hass.states.async_set("binary_sensor.door", "on")
    await hass.async_block_till_done()

    assert len(notified) == expected


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        ("not_home", "not_home", True),
        ("Work", "not_home", True),
        ("not_home", "Work", True),
        ("home", "not_home", False),
        ("unknown", "not_home", False),
    ],
)
async def test_nobody_home_counts_people_in_other_zones_as_away(
    hass: HomeAssistant,
    tmp_path: Path,
    notified: list[ServiceCall],
    first: str,
    last: str,
    expected: bool,
) -> None:
    hass.states.async_set("person.a", "home")
    hass.states.async_set("person.b", "home")
    hass.states.async_set(PANEL, "disarmed")
    await _use(
        hass,
        tmp_path,
        "nobody_home_remind_arm.yaml",
        alarm_entity=PANEL,
        person_entities=["person.a", "person.b"],
    )

    hass.states.async_set("person.a", first)
    await hass.async_block_till_done()
    hass.states.async_set("person.b", last)
    await hass.async_block_till_done()
    await _pass_minutes(hass, 11)

    assert bool(notified) is expected


@pytest.mark.parametrize(
    ("inputs", "voice"),
    [({}, "tts.first"), ({"tts_entity": "tts.second"}, "tts.second")],
)
async def test_arm_reminder_speaks_with_its_defaults(
    hass: HomeAssistant,
    tmp_path: Path,
    notified: list[ServiceCall],
    inputs: dict[str, str],
    voice: str,
) -> None:
    # The fields tts.speak requires.
    schema = cv.make_entity_service_schema(
        {
            vol.Required("media_player_entity_id"): cv.comp_entity_ids,
            vol.Required("message"): cv.string,
        }
    )
    spoken = async_mock_service(hass, "tts", "speak", schema=schema)
    hass.states.async_set("tts.first", "unknown")
    hass.states.async_set("tts.second", "unknown")
    hass.states.async_set("person.a", "home")
    hass.states.async_set(PANEL, "armed_away")
    await _use(
        hass,
        tmp_path,
        "remind_arm_with_tts.yaml",
        alarm_entity=PANEL,
        person_entities=["person.a"],
        media_player="media_player.kitchen",
        **inputs,
    )

    hass.states.async_set(PANEL, "disarmed")
    await hass.async_block_till_done()
    await _pass_minutes(hass, 4)

    assert len(notified) == 1
    assert [call.data["entity_id"] for call in spoken] == [[voice]]
    assert spoken[0].data["media_player_entity_id"] == ["media_player.kitchen"]


async def test_arm_reminder_without_any_voice_sends_the_push_and_stays_quiet(
    hass: HomeAssistant,
    tmp_path: Path,
    notified: list[ServiceCall],
    caplog: pytest.LogCaptureFixture,
) -> None:
    spoken = async_mock_service(hass, "tts", "speak")
    hass.states.async_set("person.a", "home")
    hass.states.async_set(PANEL, "armed_away")
    await _use(
        hass,
        tmp_path,
        "remind_arm_with_tts.yaml",
        alarm_entity=PANEL,
        person_entities=["person.a"],
        media_player="media_player.kitchen",
    )

    hass.states.async_set(PANEL, "disarmed")
    await hass.async_block_till_done()
    with caplog.at_level(logging.WARNING):
        await _pass_minutes(hass, 4)

    assert len(notified) == 1
    assert spoken == []
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_arm_reminder_still_works_with_an_older_tts_service(
    hass: HomeAssistant, tmp_path: Path, notified: list[ServiceCall]
) -> None:
    spoken = async_mock_service(hass, "tts", "google_translate_say")
    hass.states.async_set("person.a", "home")
    hass.states.async_set(PANEL, "armed_away")
    await _use(
        hass,
        tmp_path,
        "remind_arm_with_tts.yaml",
        alarm_entity=PANEL,
        person_entities=["person.a"],
        media_player="media_player.kitchen",
        tts_service="tts.google_translate_say",
    )

    hass.states.async_set(PANEL, "disarmed")
    await hass.async_block_till_done()
    await _pass_minutes(hass, 4)

    assert [call.data["entity_id"] for call in spoken] == ["media_player.kitchen"]


@pytest.mark.parametrize(("transition", "expected"), [("triggered", 1), ("recovered", 0)])
@pytest.mark.parametrize(
    ("blueprint", "event_type"),
    [("tamper_alert.yaml", "tamper"), ("intrusion_alarm_capture.yaml", "alarm")],
)
async def test_going_back_to_normal_is_not_an_alert(
    hass: HomeAssistant,
    tmp_path: Path,
    notified: list[ServiceCall],
    blueprint: str,
    event_type: str,
    transition: str,
    expected: int,
) -> None:
    async_mock_service(hass, "button", "press")
    hass.states.async_set(EVENT, "2026-12-24T10:00:00+00:00", {"event_type": "disarm"})
    await _use(hass, tmp_path, blueprint, event_entity=EVENT)

    hass.states.async_set(
        EVENT, "2026-12-24T10:00:01+00:00", {"event_type": event_type, "transition": transition}
    )
    await hass.async_block_till_done()

    assert len(notified) == expected


@pytest.mark.parametrize(
    ("event_type", "transition", "title"),
    [
        ("fire", "triggered", "🔥 Fire"),
        ("fire", "recovered", "🔥 Fire (restored)"),
        ("arm", "recovered", "🔒 Armed"),
    ],
)
async def test_event_notification_marks_a_recovery(
    hass: HomeAssistant,
    tmp_path: Path,
    notified: list[ServiceCall],
    event_type: str,
    transition: str,
    title: str,
) -> None:
    hass.states.async_set(EVENT, "2026-12-24T10:00:00+00:00", {"event_type": "disarm"})
    await _use(hass, tmp_path, "security_event_notification.yaml", event_entity=EVENT)

    hass.states.async_set(
        EVENT, "2026-12-24T10:00:01+00:00", {"event_type": event_type, "transition": transition}
    )
    await hass.async_block_till_done()

    assert [call.data["title"] for call in notified] == [title]
