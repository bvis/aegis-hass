"""Light entities for Ajax Security."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from custom_components.aegis_ajax.api.models import DeviceCommand
from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator
from custom_components.aegis_ajax.device_handlers import capabilities_for
from custom_components.aegis_ajax.entity import async_send_device_command, build_device_info

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from custom_components.aegis_ajax.api.models import Device

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.12 deprecates its constant; the enum that replaces it is
# missing on the oldest version we support.
ATTR_BRIGHTNESS = "brightness"

# One action at a time: never send Ajax more requests than the app would.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: AjaxCobrandedCoordinator = entry.runtime_data
    entities: list[AjaxLight] = []
    for device_id, device in coordinator.devices.items():
        if capabilities_for(device).is_light:
            entities.append(
                AjaxLight(
                    coordinator=coordinator,
                    device_id=device_id,
                    hub_id=device.hub_id,
                    device_type=device.device_type,
                    channel=1,
                )
            )
    async_add_entities(entities)


class AjaxLight(CoordinatorEntity[AjaxCobrandedCoordinator], LightEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    def __init__(
        self,
        coordinator: AjaxCobrandedCoordinator,
        device_id: str,
        hub_id: str,
        device_type: str,
        channel: int,
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._hub_id = hub_id
        self._device_type = device_type
        self._channel = channel
        self._attr_unique_id = f"aegis_ajax_{device_id}_light_{channel}"
        device = coordinator.devices.get(device_id)
        if device:
            self._attr_device_info = build_device_info(
                device, coordinator.rooms, via_device_id=coordinator.hub_registry_id(device.hub_id)
            )

    @property
    def _device(self) -> Device | None:
        return self.coordinator.devices.get(self._device_id)

    @property
    def available(self) -> bool:
        device = self._device
        return device is not None and device.is_online

    @property
    def is_on(self) -> bool | None:
        # The dimmer carries a real switch state next to the brightness
        # (`LightSwitchChannel.state`), and the two are independent: the
        # brightness holds its level while the load is off. Deriving on/off
        # from brightness>0 is the #429 bug.
        device = self._device
        if device is None:
            return None
        return bool(device.statuses.get(f"switch_ch{self._channel}", False))

    @property
    def brightness(self) -> int | None:
        device = self._device
        if device is None:
            return None
        pct = device.statuses.get(f"brightness_ch{self._channel}", 0)
        return int(round(pct * 255 / 100))

    async def async_turn_on(self, **kwargs: object) -> None:
        # DeviceCommandBrightness only sets the level — it never powers the
        # load (#429: the % moved between 1 and 100 while the light stayed
        # off). Powering on/off is DeviceCommandDeviceOn/Off, same as the
        # non-dimmer light switches. Brightness goes first so the light comes
        # on at the requested level instead of flashing the old one.
        if ATTR_BRIGHTNESS in kwargs:
            # The dimmest step rounds to 0 %, which the light can't show.
            brightness_pct = max(1, round(cast("int", kwargs[ATTR_BRIGHTNESS]) * 100 / 255))
            cmd = DeviceCommand.set_brightness(
                hub_id=self._hub_id,
                device_id=self._device_id,
                device_type=self._device_type,
                brightness=brightness_pct,
                channels=[self._channel],
            )
            await async_send_device_command(self.coordinator, cmd)
            if self.is_on:
                return
        cmd = DeviceCommand.on(
            hub_id=self._hub_id,
            device_id=self._device_id,
            device_type=self._device_type,
            channels=[self._channel],
        )
        await async_send_device_command(self.coordinator, cmd)

    async def async_turn_off(self, **kwargs: object) -> None:
        cmd = DeviceCommand.off(
            hub_id=self._hub_id,
            device_id=self._device_id,
            device_type=self._device_type,
            channels=[self._channel],
        )
        await async_send_device_command(self.coordinator, cmd)
