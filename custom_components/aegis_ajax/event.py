"""Event platform for Ajax Security."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from custom_components.aegis_ajax.const import (
    ALL_EVENT_TYPES,
    BUTTON_PRESS_EVENT_TYPE,
    DOMAIN,
    DOORBELL_EVENT_TYPE,
    DOORBELL_RING_EVENT_TYPE,
    KEYPAD_ACCESS_EVENT_TYPE,
    MANUFACTURER,
)
from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator
from custom_components.aegis_ajax.device_handlers import capabilities_for
from custom_components.aegis_ajax.entity import build_device_info

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Context, HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

_LOGGER = logging.getLogger(__name__)

# Entities only read coordinator data; nothing to throttle.
PARALLEL_UPDATES = 0


class _AlwaysAvailable:
    """Event entities mark moments, so they stay available through a failed poll.

    Coming back from `unavailable` restores the last event's timestamp, and a
    state trigger without an `unavailable` guard reads that as a new event: a
    doorbell ring or button press nobody made.
    """

    @property
    def available(self) -> bool:
        return True


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: AjaxCobrandedCoordinator = entry.runtime_data
    entities = [
        AjaxSecurityEvent(coordinator=coordinator, space_id=space_id)
        for space_id in coordinator.spaces
    ]
    doorbell_entities = [
        AjaxDoorbellEvent(coordinator=coordinator, device_id=device_id)
        for device_id, device in coordinator.devices.items()
        if capabilities_for(device).is_doorbell
    ]
    button_entities = [
        AjaxButtonPressEvent(coordinator=coordinator, device_id=device_id)
        for device_id, device in coordinator.devices.items()
        if capabilities_for(device).is_button_press
    ]
    keypad_entities = [
        AjaxKeypadAccessEvent(coordinator=coordinator, device_id=device_id)
        for device_id, device in coordinator.devices.items()
        if capabilities_for(device).is_access_reader
    ]
    async_add_entities([*entities, *doorbell_entities, *button_entities, *keypad_entities])
    # Registered even while disabled: it also fires the bus event that device
    # triggers, the logbook and the persistent notifications live on.
    for entity in entities:
        coordinator.register_event_entity(entity._space_id, entity)


class AjaxSecurityEvent(_AlwaysAvailable, CoordinatorEntity[AjaxCobrandedCoordinator], EventEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "security_event"

    def __init__(self, coordinator: AjaxCobrandedCoordinator, space_id: str) -> None:
        super().__init__(coordinator)
        self._space_id = space_id
        space = coordinator.spaces.get(space_id)
        hub_id = space.hub_id if space else space_id
        self._hub_id = hub_id
        self._attr_unique_id = f"aegis_ajax_{hub_id}_event"
        self._attr_event_types = ALL_EVENT_TYPES
        hub_device = coordinator.devices.get(hub_id)
        if hub_device:
            self._attr_device_info = build_device_info(hub_device, coordinator.rooms)
        else:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, hub_id)},
                name=space.name if space else "Ajax Hub",
                manufacturer=MANUFACTURER,
                model="Hub",
            )

    @property
    def event_types(self) -> list[str]:
        return self._attr_event_types

    def handle_event(
        self, event_type: str, data: dict[str, Any], context: Context | None = None
    ) -> None:
        """Called by coordinator when a push event arrives."""
        if event_type not in ALL_EVENT_TYPES:
            _LOGGER.debug("Ignoring unknown event type: %s", event_type)
            return
        # Fire bus event for logbook descriptions and device triggers. The
        # identity stamp goes after the payload spread: `data` carries the
        # *source* device (a fob, a sensor), and the device trigger filters
        # on which hub fired (#358) — only this entity knows that.
        #
        # Fired before the state is written: the activity view names as the
        # cause whatever was recorded first under this context, and only the
        # bus event's logbook entry carries who it was (#659).
        self.coordinator.hass.bus.async_fire(
            f"{DOMAIN}_event",
            {"event_type": event_type, **data, "hub_id": self._hub_id, "space_id": self._space_id},
            context=context,
        )
        if self.enabled:
            if context is not None:
                self.async_set_context(context)
            self._trigger_event(event_type, data)
            self.async_write_ha_state()
        # Optionally surface the event as an HA persistent notification (2.2).
        # The coordinator no-ops when the feature is off or the type isn't in
        # the configured filter. Include this entity's space_id so the notifier
        # can key space-scoped events (no device_id) per space instead of
        # collapsing them onto one shared card.
        self.coordinator.notify_persistent_event(event_type, {**data, "space_id": self._space_id})


class AjaxDoorbellEvent(_AlwaysAvailable, CoordinatorEntity[AjaxCobrandedCoordinator], EventEntity):
    """Per-device doorbell event entity living on the doorbell device card (#173).

    The hub-level `AjaxSecurityEvent` already fires `doorbell_pressed`, but it
    lives on the hub card so users watching the doorbell device saw no
    activity. This mirrors the ring onto the doorbell's own card with the
    idiomatic HA `doorbell` device class.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "doorbell"
    _attr_device_class = EventDeviceClass.DOORBELL
    # HA requires a `doorbell` device-class event entity to advertise the
    # canonical "ring" type (warns now, rejects from HA 2027.4) — #173.
    _attr_event_types = [DOORBELL_RING_EVENT_TYPE]

    def __init__(self, coordinator: AjaxCobrandedCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"aegis_ajax_{device_id}_doorbell_event"
        device = coordinator.devices.get(device_id)
        if device is not None:
            self._attr_device_info = build_device_info(
                device, coordinator.rooms, via_device_id=coordinator.hub_registry_id(device.hub_id)
            )
        else:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, device_id)},
                manufacturer=MANUFACTURER,
            )

    @property
    def event_types(self) -> list[str]:
        return self._attr_event_types

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.coordinator.register_device_event_entity(self._device_id, self)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister from coordinator when removed."""
        self.coordinator._device_event_entities.pop(self._device_id, None)
        await super().async_will_remove_from_hass()

    def handle_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Called by coordinator when a doorbell push for this device arrives.

        Updates this entity's own state only. The shared `aegis_ajax_event`
        bus event (logbook + automation triggers) is fired once by the
        hub-level `AjaxSecurityEvent`; firing it here too would double-trigger
        every doorbell press (#173 follow-up).
        """
        if event_type != DOORBELL_EVENT_TYPE:
            return
        # Emit HA's canonical "ring" type, not the internal routing key.
        self._trigger_event(DOORBELL_RING_EVENT_TYPE, data)
        self.async_write_ha_state()


class AjaxButtonPressEvent(
    _AlwaysAvailable, CoordinatorEntity[AjaxCobrandedCoordinator], EventEntity
):
    """Per-device press event for an Ajax Button in control mode (#348).

    A Button in *panic* mode already surfaces through the hub-level
    `AjaxSecurityEvent` as `panic`. Control mode had no path at all: the hub
    sends no push for it, so the press was invisible to Home Assistant. The
    coordinator picks it up off the status stream instead and calls
    `handle_event` here.

    **One event type, not two.** The Button's short and long click are
    indistinguishable in everything the hub reports — see
    `BUTTON_PRESS_EVENT_TYPE`. Advertising two would imply a distinction the
    data cannot support.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "button_press"
    _attr_device_class = EventDeviceClass.BUTTON
    _attr_event_types = [BUTTON_PRESS_EVENT_TYPE]

    def __init__(self, coordinator: AjaxCobrandedCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"aegis_ajax_{device_id}_button_press_event"
        device = coordinator.devices.get(device_id)
        if device is not None:
            self._attr_device_info = build_device_info(
                device, coordinator.rooms, via_device_id=coordinator.hub_registry_id(device.hub_id)
            )
        else:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, device_id)},
                manufacturer=MANUFACTURER,
            )

    @property
    def event_types(self) -> list[str]:
        return self._attr_event_types

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.coordinator.register_button_event_entity(self._device_id, self)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister from the coordinator when removed."""
        self.coordinator._button_event_entities.pop(self._device_id, None)
        await super().async_will_remove_from_hass()

    def handle_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Called by the coordinator when this Button's press epoch advances."""
        if event_type != BUTTON_PRESS_EVENT_TYPE:
            return
        self._trigger_event(event_type, data)
        self.async_write_ha_state()


class AjaxKeypadAccessEvent(
    _AlwaysAvailable, CoordinatorEntity[AjaxCobrandedCoordinator], EventEntity
):
    """Per-keypad event for a pass or code read at a KeyPad Outdoor/TouchScreen (#686).

    Fires on every read, also one that only opens a door and changes nothing on
    the alarm, for which the hub sends no push at all. Which keypad armed or
    disarmed is on the security event itself (`keypad_name`).
    """

    _attr_has_entity_name = True
    _attr_translation_key = "keypad_access"
    _attr_event_types = [KEYPAD_ACCESS_EVENT_TYPE]

    def __init__(self, coordinator: AjaxCobrandedCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"aegis_ajax_{device_id}_keypad_access_event"
        device = coordinator.devices.get(device_id)
        if device is not None:
            self._attr_device_info = build_device_info(
                device, coordinator.rooms, via_device_id=coordinator.hub_registry_id(device.hub_id)
            )
        else:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, device_id)}, manufacturer=MANUFACTURER
            )

    @property
    def event_types(self) -> list[str]:
        return self._attr_event_types

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.coordinator.register_keypad_event_entity(self._device_id, self)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister from the coordinator when removed."""
        self.coordinator._keypad_event_entities.pop(self._device_id, None)
        await super().async_will_remove_from_hass()

    def handle_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Called by the coordinator when the keypad's read counter moves."""
        if event_type != KEYPAD_ACCESS_EVENT_TYPE:
            return
        self._trigger_event(event_type, data)
        self.async_write_ha_state()
