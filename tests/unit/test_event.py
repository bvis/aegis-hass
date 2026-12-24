"""Tests for event platform."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
    async_capture_events,
)

from custom_components.aegis_ajax.api.models import Device
from custom_components.aegis_ajax.const import (
    ALL_EVENT_TYPES,
    DOMAIN,
    HUB_EVENT_TAG_MAP,
    RAW_TAG_TO_SECURITY_STATE,
    DeviceState,
)
from custom_components.aegis_ajax.event import (
    AjaxButtonPressEvent,
    AjaxDoorbellEvent,
    AjaxKeypadAccessEvent,
    AjaxSecurityEvent,
    async_setup_entry,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


class TestAjaxSecurityEvent:
    def _make_event_entity(self) -> AjaxSecurityEvent:
        coordinator = MagicMock()
        coordinator.spaces = {
            "space-1": MagicMock(hub_id="hub-1", name="Home"),
        }
        coordinator.devices = {}
        return AjaxSecurityEvent(coordinator=coordinator, space_id="space-1")

    def test_unique_id(self) -> None:
        entity = self._make_event_entity()
        assert entity.unique_id == "aegis_ajax_hub-1_event"

    def test_event_types(self) -> None:
        entity = self._make_event_entity()
        assert entity.event_types == ALL_EVENT_TYPES

    def test_has_entity_name(self) -> None:
        entity = self._make_event_entity()
        assert entity._attr_has_entity_name is True

    def test_translation_key(self) -> None:
        entity = self._make_event_entity()
        assert entity._attr_translation_key == "security_event"

    def test_handle_event_triggers_event(self) -> None:
        entity = self._make_event_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        entity.handle_event("alarm", {"raw_tag": "intrusion_alarm", "transition": "triggered"})

        entity._trigger_event.assert_called_once_with(
            "alarm", {"raw_tag": "intrusion_alarm", "transition": "triggered"}
        )
        entity.async_write_ha_state.assert_called_once()
        entity.coordinator.hass.bus.async_fire.assert_called_once()

    def test_bus_event_fires_before_the_state_is_written(self) -> None:
        # #659: the activity view names as the cause whatever was recorded
        # first under the shared context. Only the bus event's logbook entry
        # carries who armed, so it has to come before the state write.
        entity = self._make_event_entity()
        calls: list[str] = []
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock(side_effect=lambda: calls.append("state"))
        entity.hass = MagicMock()
        entity.coordinator.hass.bus.async_fire.side_effect = lambda *_a, **_k: calls.append("bus")

        entity.handle_event("disarm", {"device_name": "Ana"})

        assert calls == ["bus", "state"]

    def test_handle_event_forwards_to_persistent_notifier(self) -> None:
        # The hub-level entity is the single choke point that also drives the
        # optional persistent-notification feature (2.2).
        entity = self._make_event_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        data = {"raw_tag": "intrusion_alarm"}
        entity.handle_event("alarm", data)

        # The entity enriches the forwarded payload with its own space_id so
        # the notifier can key space-scoped events per space (#331 review).
        entity.coordinator.notify_persistent_event.assert_called_once_with(
            "alarm", {"raw_tag": "intrusion_alarm", "space_id": "space-1"}
        )

    def test_handle_event_with_source_info(self) -> None:
        entity = self._make_event_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        data = {
            "raw_tag": "door_opened",
            "transition": "triggered",
            "device_name": "HALLWAY",
            "device_id": "A1B2C3D4",
            "device_type": "MOTION_CAM_PHOD",
            "room_name": "Hall",
        }
        entity.handle_event("door_open", data)

        entity._trigger_event.assert_called_once_with("door_open", data)
        entity.async_write_ha_state.assert_called_once()
        # Verify bus event fired with correct data
        fire_call = entity.coordinator.hass.bus.async_fire.call_args
        assert fire_call[0][0] == "aegis_ajax_event"
        assert fire_call[0][1]["event_type"] == "door_open"
        assert fire_call[0][1]["device_name"] == "HALLWAY"

    def test_bus_event_carries_the_firing_hub_identity(self) -> None:
        # The device trigger filters on `hub_id` (#358): without it, an
        # automation scoped to one hub fires for every hub's events. The
        # entity is the only place that knows which hub the event belongs
        # to, so it must stamp its own identity onto the bus payload.
        entity = self._make_event_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        entity.handle_event("arm", {"raw_tag": "space_armed"})

        fire_call = entity.coordinator.hass.bus.async_fire.call_args
        assert fire_call[0][1]["hub_id"] == "hub-1"
        assert fire_call[0][1]["space_id"] == "space-1"

    def test_bus_hub_identity_wins_over_payload_keys(self) -> None:
        # The push payload's own fields (device_id of the source fob, and
        # any future hub_id-shaped key Ajax might add) must not overwrite
        # the entity's authoritative identity stamp.
        entity = self._make_event_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        entity.handle_event("arm", {"hub_id": "spoofed", "space_id": "spoofed"})

        fire_call = entity.coordinator.hass.bus.async_fire.call_args
        assert fire_call[0][1]["hub_id"] == "hub-1"
        assert fire_call[0][1]["space_id"] == "space-1"

    def test_handle_event_ignores_unknown_type(self) -> None:
        entity = self._make_event_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()

        entity.handle_event("unknown_type_xyz", {})

        entity._trigger_event.assert_not_called()

    def test_device_info(self) -> None:
        entity = self._make_event_entity()
        assert entity._attr_device_info is not None
        assert ("aegis_ajax", "hub-1") in entity._attr_device_info["identifiers"]

    async def test_a_disabled_event_entity_still_reaches_the_bus(self, hass: HomeAssistant) -> None:
        """Device triggers, the logbook and the notifications live on that event."""
        coordinator = MagicMock(hass=hass, devices={})
        coordinator.spaces = {"space-1": SimpleNamespace(hub_id="hub-1", name="Home")}
        entry = MockConfigEntry(domain=DOMAIN)
        entry.add_to_hass(hass)
        entry.runtime_data = coordinator
        er.async_get(hass).async_get_or_create(
            "event",
            DOMAIN,
            "aegis_ajax_hub-1_event",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        platform = MockEntityPlatform(hass, domain="event", platform_name=DOMAIN)
        platform.config_entry = entry
        entities: list[AjaxSecurityEvent] = []
        await async_setup_entry(hass, entry, entities.extend)
        await platform.async_add_entities(entities)
        assert not hass.states.async_all("event")
        coordinator.register_event_entity.assert_called_once_with("space-1", entities[0])

        events = async_capture_events(hass, "aegis_ajax_event")
        entities[0].handle_event("disarm", {"device_name": "Keypad"})

        assert [e.data["event_type"] for e in events] == ["disarm"]
        coordinator.notify_persistent_event.assert_called_once()


class TestAjaxDoorbellEvent:
    """Per-device doorbell event entity living on the doorbell card (#173)."""

    def _make_doorbell_entity(self) -> AjaxDoorbellEvent:
        coordinator = MagicMock()
        coordinator.rooms = {}
        coordinator.devices = {
            "doorbell-1": MagicMock(
                id="doorbell-1",
                name="Deurbel",
                device_type="video_edge_doorbell",
                room_id=None,
            ),
        }
        return AjaxDoorbellEvent(coordinator=coordinator, device_id="doorbell-1")

    def test_unique_id(self) -> None:
        entity = self._make_doorbell_entity()
        assert entity.unique_id == "aegis_ajax_doorbell-1_doorbell_event"

    def test_has_entity_name(self) -> None:
        entity = self._make_doorbell_entity()
        assert entity._attr_has_entity_name is True

    def test_device_class_is_doorbell(self) -> None:
        from homeassistant.components.event import EventDeviceClass

        entity = self._make_doorbell_entity()
        assert entity._attr_device_class == EventDeviceClass.DOORBELL

    def test_event_types_is_ring(self) -> None:
        # HA requires a `doorbell` device-class event entity to advertise the
        # canonical "ring" type (warns now, rejects from HA 2027.4) — #173.
        entity = self._make_doorbell_entity()
        assert entity.event_types == ["ring"]

    def test_handle_event_triggers_and_writes(self) -> None:
        entity = self._make_doorbell_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        # Routing key in, canonical "ring" type out.
        entity.handle_event("doorbell_pressed", {"raw_tag": "ring_button_pressed"})

        entity._trigger_event.assert_called_once_with("ring", {"raw_tag": "ring_button_pressed"})
        entity.async_write_ha_state.assert_called_once()

    def test_handle_event_does_not_fire_bus_event(self) -> None:
        # The hub-level AjaxSecurityEvent already fires `aegis_ajax_event` for
        # the logbook + automations. The per-device entity must NOT fire it
        # again, or every doorbell press would double-trigger (#173 follow-up).
        entity = self._make_doorbell_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        entity.handle_event("doorbell_pressed", {"raw_tag": "ring_button_pressed"})

        entity.hass.bus.async_fire.assert_not_called()

    def test_handle_event_ignores_non_doorbell_type(self) -> None:
        entity = self._make_doorbell_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()

        entity.handle_event("motion", {})

        entity._trigger_event.assert_not_called()

    def test_device_info_targets_doorbell_device(self) -> None:
        entity = self._make_doorbell_entity()
        assert entity._attr_device_info is not None
        assert ("aegis_ajax", "doorbell-1") in entity._attr_device_info["identifiers"]


class TestDeviceEventDispatch:
    def test_register_and_fire_device_event(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        coordinator._device_event_entities = {}

        AjaxCobrandedCoordinator.register_device_event_entity(
            coordinator, "doorbell-1", MagicMock()
        )
        entity = coordinator._device_event_entities["doorbell-1"]

        handled = AjaxCobrandedCoordinator.fire_push_device_event(
            coordinator, "doorbell-1", "doorbell_pressed", {"x": 1}
        )
        assert handled is True
        entity.handle_event.assert_called_once_with("doorbell_pressed", {"x": 1})

    def test_fire_device_event_no_entity_returns_false(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        coordinator._device_event_entities = {}

        handled = AjaxCobrandedCoordinator.fire_push_device_event(
            coordinator, "unknown", "doorbell_pressed", {}
        )
        assert handled is False


class TestEventConstants:
    def test_all_event_types_not_empty(self) -> None:
        assert len(ALL_EVENT_TYPES) > 0

    def test_hub_event_tag_map_has_arm(self) -> None:
        assert "arm" in HUB_EVENT_TAG_MAP

    def test_hub_event_tag_map_has_disarm(self) -> None:
        assert "disarm" in HUB_EVENT_TAG_MAP

    def test_hub_event_tag_map_has_intrusion_alarm(self) -> None:
        assert "intrusion_alarm" in HUB_EVENT_TAG_MAP

    def test_refused_arming_is_not_an_arm(self) -> None:
        # #702: the hub refused the attempt, so nothing was armed.
        assert HUB_EVENT_TAG_MAP["arm_attempt"] == "arm_failed"
        assert "arm_attempt" not in RAW_TAG_TO_SECURITY_STATE

    def test_all_event_types_are_sorted(self) -> None:
        assert sorted(ALL_EVENT_TYPES) == ALL_EVENT_TYPES

    def test_all_mapped_values_in_event_types(self) -> None:
        for value in HUB_EVENT_TAG_MAP.values():
            assert value in ALL_EVENT_TYPES


class TestCoordinatorEventDispatch:
    def test_register_and_fire_event(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        coordinator._event_entities = {}

        # Call the real methods
        AjaxCobrandedCoordinator.register_event_entity(coordinator, "space-1", MagicMock())
        entity = coordinator._event_entities["space-1"]

        AjaxCobrandedCoordinator.fire_push_event(coordinator, "space-1", "alarm", {"test": True})
        assert entity.handle_event.call_args.args[:2] == ("alarm", {"test": True})

    def test_fire_event_no_entity(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        coordinator._event_entities = {}

        # Should not raise
        AjaxCobrandedCoordinator.fire_push_event(coordinator, "space-999", "alarm", {})


class TestCoordinatorPersistentNotification:
    def test_notify_forwards_to_notifier(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        notifier = MagicMock()
        coordinator._persistent_notifier = notifier

        AjaxCobrandedCoordinator.notify_persistent_event(coordinator, "alarm", {"x": 1})
        notifier.notify.assert_called_once_with("alarm", {"x": 1})

    def test_notify_noop_when_no_notifier(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        coordinator._persistent_notifier = None

        # Should not raise
        AjaxCobrandedCoordinator.notify_persistent_event(coordinator, "alarm", {})

    def test_notify_swallows_notifier_errors(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        notifier = MagicMock()
        notifier.notify.side_effect = RuntimeError("boom")
        coordinator._persistent_notifier = notifier

        # A failing notification must never break event dispatch.
        AjaxCobrandedCoordinator.notify_persistent_event(coordinator, "alarm", {})

    def test_set_persistent_notifier(self) -> None:
        from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

        coordinator = MagicMock(spec=AjaxCobrandedCoordinator)
        notifier = MagicMock()

        AjaxCobrandedCoordinator.set_persistent_notifier(coordinator, notifier)
        assert coordinator._persistent_notifier is notifier


class TestNotificationEventParsing:
    def test_parse_and_fire_event_called(self) -> None:
        """Verify _parse_and_fire_event is called when ENCODED_DATA present."""
        import base64

        from custom_components.aegis_ajax.notification import AjaxNotificationListener

        hass = MagicMock()
        hass.loop = MagicMock()
        hass.loop.is_running.return_value = True
        coordinator = MagicMock()
        coordinator.async_request_refresh = MagicMock()

        listener = AjaxNotificationListener(
            hass=hass,
            coordinator=coordinator,
            fcm_project_id="p",
            fcm_app_id="a",
            fcm_api_key="k",
            fcm_sender_id="s",
        )
        listener._parse_and_fire_event = MagicMock()

        encoded = base64.b64encode(b"\x0a\x02\x08\x01").decode()
        listener._on_notification({"ENCODED_DATA": encoded}, "pid-1")

        listener._parse_and_fire_event.assert_called_once_with(encoded, notification_id=None)

    def test_extract_event_raw_returns_none(self) -> None:
        from custom_components.aegis_ajax.notification import AjaxNotificationListener

        result = AjaxNotificationListener._extract_event_raw(b"\x00\x01\x02")
        assert result is None


class TestAjaxButtonPressEvent:
    """Per-device Button control-mode press event (#348)."""

    def _make_button_entity(self) -> AjaxButtonPressEvent:
        coordinator = MagicMock()
        coordinator.rooms = {}
        coordinator.devices = {
            "313E5F32": MagicMock(
                id="313E5F32",
                name="Boto",
                device_type="button",
                room_id=None,
            ),
        }
        return AjaxButtonPressEvent(coordinator=coordinator, device_id="313E5F32")

    def test_unique_id(self) -> None:
        entity = self._make_button_entity()
        assert entity.unique_id == "aegis_ajax_313E5F32_button_press_event"

    def test_device_class_is_button(self) -> None:
        from homeassistant.components.event import EventDeviceClass

        entity = self._make_button_entity()
        assert entity._attr_device_class == EventDeviceClass.BUTTON

    def test_advertises_exactly_one_event_type(self) -> None:
        # Short and long click are indistinguishable in everything the hub
        # reports, so advertising two would imply a distinction that does not
        # exist. See BUTTON_PRESS_EVENT_TYPE.
        entity = self._make_button_entity()
        assert entity.event_types == ["pressed"]

    def test_handle_event_triggers_and_writes(self) -> None:
        entity = self._make_button_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.hass = MagicMock()

        entity.handle_event("pressed", {"pressed_at": "2026-07-29T06:21:41+00:00"})

        entity._trigger_event.assert_called_once_with(
            "pressed", {"pressed_at": "2026-07-29T06:21:41+00:00"}
        )
        entity.async_write_ha_state.assert_called_once()

    def test_handle_event_ignores_other_types(self) -> None:
        entity = self._make_button_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()

        entity.handle_event("panic", {})

        entity._trigger_event.assert_not_called()

    def test_device_info_points_at_the_button(self) -> None:
        entity = self._make_button_entity()
        assert entity._attr_device_info is not None
        assert ("aegis_ajax", "313E5F32") in entity._attr_device_info["identifiers"]


class TestAjaxKeypadAccessEvent:
    """Per-keypad pass or code event (#686)."""

    def _make_entity(self) -> AjaxKeypadAccessEvent:
        coordinator = MagicMock()
        coordinator.rooms = {}
        coordinator.devices = {
            "314F9F2A": MagicMock(
                id="314F9F2A", name="Front door", device_type="keypad_outdoor", room_id=None
            ),
        }
        return AjaxKeypadAccessEvent(coordinator=coordinator, device_id="314F9F2A")

    def test_unique_id_and_event_type(self) -> None:
        entity = self._make_entity()
        assert entity.unique_id == "aegis_ajax_314F9F2A_keypad_access_event"
        assert entity.event_types == ["access"]

    def test_handle_event_triggers_and_writes(self) -> None:
        entity = self._make_entity()
        entity._trigger_event = MagicMock()
        entity.async_write_ha_state = MagicMock()

        entity.handle_event("access", {"device_id": "314F9F2A"})

        entity._trigger_event.assert_called_once_with("access", {"device_id": "314F9F2A"})
        entity.async_write_ha_state.assert_called_once()

    def test_handle_event_ignores_other_types(self) -> None:
        entity = self._make_entity()
        entity._trigger_event = MagicMock()

        entity.handle_event("pressed", {})

        entity._trigger_event.assert_not_called()


class TestEventSetup:
    async def test_creates_device_events_for_registered_capabilities(self) -> None:
        def device(device_id: str, device_type: str) -> Device:
            return Device(
                id=device_id,
                hub_id="hub-1",
                name=device_id,
                device_type=device_type,
                room_id=None,
                group_id=None,
                state=DeviceState.ONLINE,
                malfunctions=0,
                bypassed=False,
                statuses={},
                battery=None,
            )

        coordinator = MagicMock()
        coordinator.spaces = {}
        coordinator.rooms = {}
        coordinator.devices = {
            "video-doorbell": device("video-doorbell", "video_edge_doorbell"),
            "motion-doorbell": device("motion-doorbell", "motion_cam_video_doorbell"),
            "button": device("button", "button"),
            "outdoor": device("outdoor", "keypad_outdoor"),
            "touch": device("touch", "keypad_touchscreen"),
            "plus": device("plus", "keypad_plus"),
            "other": device("other", "door_protect"),
        }
        entry = MagicMock(runtime_data=coordinator)
        added: list = []

        await async_setup_entry(MagicMock(), entry, added.extend)

        assert {entity.unique_id for entity in added} == {
            "aegis_ajax_video-doorbell_doorbell_event",
            "aegis_ajax_motion-doorbell_doorbell_event",
            "aegis_ajax_button_button_press_event",
            "aegis_ajax_outdoor_keypad_access_event",
            "aegis_ajax_touch_keypad_access_event",
        }


def test_event_entities_stay_available_when_a_poll_fails() -> None:
    # Coming back from unavailable would replay the last event to state triggers.
    coordinator = MagicMock()
    coordinator.last_update_success = False
    coordinator.spaces = {"space-1": MagicMock(hub_id="hub-1", name="Home")}
    coordinator.devices = {}
    entities = [
        AjaxSecurityEvent(coordinator=coordinator, space_id="space-1"),
        AjaxDoorbellEvent(coordinator=coordinator, device_id="doorbell-1"),
        AjaxButtonPressEvent(coordinator=coordinator, device_id="button-1"),
    ]
    assert all(entity.available for entity in entities)
