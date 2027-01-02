"""Tests for switch entities."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.aegis_ajax.switch import SWITCH_DEVICE_TYPES, AjaxSwitch


class TestSwitchDeviceTypes:
    def test_relay_is_switch(self) -> None:
        assert "relay" in SWITCH_DEVICE_TYPES

    def test_wall_switch_is_switch(self) -> None:
        assert "wall_switch" in SWITCH_DEVICE_TYPES

    def test_socket_is_switch(self) -> None:
        assert "socket" in SWITCH_DEVICE_TYPES

    def test_light_switch_two_gang_has_two_channels(self) -> None:
        assert SWITCH_DEVICE_TYPES["light_switch_two_gang"] == 2

    def test_multirelay_fibra_has_four_channels(self) -> None:
        assert SWITCH_DEVICE_TYPES["four_channels_relay_fibra"] == 4

    def test_every_channel_has_a_name(self) -> None:
        root = Path(__file__).resolve().parents[2]
        strings = json.loads(
            (root / "custom_components/aegis_ajax/strings.json").read_text("utf-8")
        )
        names = strings["entity"]["switch"]
        for channel in range(1, max(SWITCH_DEVICE_TYPES.values()) + 1):
            assert names[f"channel_{channel}"]["name"] == f"Channel {channel}"

    def test_transmitter_fibra_two_relays_has_four_channels(self) -> None:
        assert SWITCH_DEVICE_TYPES["transmitter_fibra_four_channels_two_relays_two_logical"] == 4

    @pytest.mark.parametrize(
        "device_type",
        [
            "socket_b",
            "socket_g",
            "socket_outlet_type_e",
            "socket_outlet_type_f",
            "socket_type_g_plus",
            "relay_fibra_base",
            "light_switch_one_gang",
            "light_switch_one_gang_na",
            "light_switch_2_way",
            "light_switch_crossover",
            "light_switch_three_way_na",
            "light_switch_two_channel_two_way",
            "light_switch_four_way_na",
        ],
    )
    def test_extra_switch_variants_known(self, device_type: str) -> None:
        assert device_type in SWITCH_DEVICE_TYPES


class TestAjaxSwitch:
    def test_unique_id(self) -> None:
        coordinator = MagicMock()
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw.unique_id == "aegis_ajax_d1_switch_1"

    def test_turn_on_callable(self) -> None:
        coordinator = MagicMock()
        coordinator.devices_api.send_command = AsyncMock()
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert hasattr(sw, "async_turn_on")

    def test_turn_off_callable(self) -> None:
        coordinator = MagicMock()
        coordinator.devices_api.send_command = AsyncMock()
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert hasattr(sw, "async_turn_off")

    def test_single_channel_name_is_none(self) -> None:
        """Single-channel switch is the primary entity and adopts device name."""
        coordinator = MagicMock()
        mock_device = MagicMock()
        mock_device.name = "Garage Relay"
        coordinator.devices = {"d1": mock_device}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw._attr_name is None

    def test_multi_channel_uses_translation_key(self) -> None:
        coordinator = MagicMock()
        mock_device = MagicMock()
        mock_device.name = "Wall Switch"
        coordinator.devices = {"d1": mock_device}
        sw = AjaxSwitch(
            coordinator=coordinator,
            device_id="d1",
            hub_id="h1",
            device_type="light_switch_two_gang",
            channel=2,
        )
        assert sw._attr_translation_key == "channel_2"

    def test_device_info_with_device(self) -> None:
        coordinator = MagicMock()
        mock_device = MagicMock()
        mock_device.id = "d1"
        mock_device.name = "Relay"
        mock_device.device_type = "relay"
        mock_device.hub_id = "h1"
        coordinator.devices = {"d1": mock_device}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw._attr_device_info is not None
        assert ("aegis_ajax", "d1") in sw._attr_device_info["identifiers"]

    def test_device_info_without_device(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert not hasattr(sw, "_attr_device_info") or sw._attr_device_info is None

    def test_available_when_online(self) -> None:
        coordinator = MagicMock()
        mock_device = MagicMock()
        mock_device.is_online = True
        coordinator.devices = {"d1": mock_device}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw.available is True

    def test_unavailable_when_device_missing(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw.available is False

    def test_is_on_true(self) -> None:
        coordinator = MagicMock()
        mock_device = MagicMock()
        mock_device.statuses = {"switch_ch1": True}
        coordinator.devices = {"d1": mock_device}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw.is_on is True

    def test_is_on_false(self) -> None:
        coordinator = MagicMock()
        mock_device = MagicMock()
        mock_device.statuses = {"switch_ch1": False}
        coordinator.devices = {"d1": mock_device}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw.is_on is False

    def test_is_on_returns_none_when_no_device(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        assert sw.is_on is None

    @pytest.mark.asyncio
    async def test_turn_on_sends_command(self) -> None:
        coordinator = MagicMock()
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        await sw.async_turn_on()
        coordinator.devices_api.send_command.assert_called_once()
        cmd = coordinator.devices_api.send_command.call_args[0][0]
        assert cmd.action == "on"

    @pytest.mark.asyncio
    async def test_turn_off_sends_command(self) -> None:
        coordinator = MagicMock()
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()
        sw = AjaxSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type="relay", channel=1
        )
        await sw.async_turn_off()
        coordinator.devices_api.send_command.assert_called_once()
        cmd = coordinator.devices_api.send_command.call_args[0][0]
        assert cmd.action == "off"


class TestAjaxBypassSwitch:
    """Per-device bypass (deactivation) switch (#bypass)."""

    def _make(
        self,
        device_type: str = "door_protect",
        bypassed: bool = False,
        statuses: dict | None = None,
    ) -> tuple[object, MagicMock]:
        from custom_components.aegis_ajax.switch import AjaxBypassSwitch

        coordinator = MagicMock()
        coordinator.rooms = {}
        device = MagicMock()
        device.device_type = device_type
        device.bypassed = bypassed
        device.is_online = True
        device.statuses = statuses if statuses is not None else {}
        coordinator.devices = {"d1": device}
        sw = AjaxBypassSwitch(
            coordinator=coordinator, device_id="d1", hub_id="h1", device_type=device_type
        )
        return sw, coordinator

    def test_unique_id(self) -> None:
        sw, _ = self._make()
        assert sw.unique_id == "aegis_ajax_d1_bypass"

    def test_translation_key(self) -> None:
        sw, _ = self._make()
        assert sw._attr_translation_key == "bypass"

    def test_is_config_entity(self) -> None:
        from homeassistant.helpers.entity import EntityCategory

        sw, _ = self._make()
        assert sw._attr_entity_category == EntityCategory.CONFIG

    def test_is_on_reflects_bypassed_true(self) -> None:
        sw, _ = self._make(bypassed=True)
        assert sw.is_on is True

    def test_is_on_reflects_bypassed_false(self) -> None:
        sw, _ = self._make(bypassed=False)
        assert sw.is_on is False

    @pytest.mark.asyncio
    async def test_turn_on_sends_bypass_enable(self) -> None:
        sw, coordinator = self._make()
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_turn_on()

        cmd = coordinator.devices_api.send_command.call_args[0][0]
        assert cmd.action == "bypass"
        assert cmd.bypass_enable is True
        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("mode", "once"), [("once", True), ("permanently", False)])
    async def test_deactivate_picks_the_mode(self, mode: str, once: bool) -> None:
        sw, coordinator = self._make()
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_deactivate(mode)

        cmd = coordinator.devices_api.send_command.call_args[0][0]
        assert (cmd.action, cmd.bypass_enable, cmd.bypass_once) == ("bypass", True, once)
        coordinator.schedule_bypass_confirm.assert_called_once_with("d1", expected=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("statuses", "once"),
        [
            ({"one_time_deactivation_whole": True}, True),
            ({"temporary_deactivation_whole": True}, False),
            # Both in force: the permanent clear is the one the switch always sent.
            ({"one_time_deactivation_whole": True, "temporary_deactivation_whole": True}, False),
            ({}, False),
        ],
    )
    async def test_turn_off_clears_a_one_time_deactivation_with_its_own_value(
        self, statuses: dict, once: bool
    ) -> None:
        sw, coordinator = self._make(statuses=statuses)
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_turn_off()

        cmd = coordinator.devices_api.send_command.call_args[0][0]
        assert (cmd.bypass_enable, cmd.bypass_once) == (False, once)

    @pytest.mark.asyncio
    async def test_permission_denied_surfaces_homeassistant_error(self) -> None:
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        sw, coordinator = self._make()
        coordinator.devices_api.send_command = AsyncMock(
            side_effect=DeviceCommandError("bypass: permission_denied", reason="permission_denied")
        )
        coordinator.async_request_refresh = AsyncMock()

        with pytest.raises(HomeAssistantError) as exc:
            await sw.async_turn_on()

        assert exc.value.translation_key == "command_permission_denied"

    @pytest.mark.asyncio
    async def test_turn_off_sends_bypass_disable(self) -> None:
        sw, coordinator = self._make(bypassed=True)
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_turn_off()

        cmd = coordinator.devices_api.send_command.call_args[0][0]
        assert cmd.action == "bypass"
        assert cmd.bypass_enable is False

    # --- #338: the switch must read the panel's real deactivation state -----
    # A device deactivated from the Ajax app never sets `profile.bypassed`;
    # the truth arrives as one of the `*_deactivation_*` statuses. Without
    # this the switch shows `off` (= protected) on a sensor the panel has
    # disabled — the dangerous half of #338.

    def test_is_on_true_when_temporary_deactivation_whole_present(self) -> None:
        sw, _ = self._make(bypassed=False, statuses={"temporary_deactivation_whole": True})
        assert sw.is_on is True

    def test_is_on_true_when_one_time_deactivation_tamper_present(self) -> None:
        sw, _ = self._make(bypassed=False, statuses={"one_time_deactivation_tamper": True})
        assert sw.is_on is True

    def test_is_on_true_when_folded_deactivated_key_present(self) -> None:
        # The parser/delta fold writes the shared key; the switch binds to it.
        sw, _ = self._make(bypassed=False, statuses={"deactivated": True})
        assert sw.is_on is True

    def test_is_on_false_when_unrelated_status_present(self) -> None:
        sw, _ = self._make(bypassed=False, statuses={"door_opened": True})
        assert sw.is_on is False

    def test_attributes_expose_active_deactivation_kinds(self) -> None:
        sw, _ = self._make(
            bypassed=False,
            statuses={
                "deactivated": True,
                "temporary_deactivation_whole": True,
                "one_time_deactivation_tamper": True,
                "door_opened": True,
            },
        )
        assert sw.extra_state_attributes == {
            "deactivation_kinds": [
                "temporary_deactivation_whole",
                "one_time_deactivation_tamper",
            ]
        }

    def test_attributes_empty_list_when_active(self) -> None:
        sw, _ = self._make(bypassed=False, statuses={"door_opened": True})
        assert sw.extra_state_attributes == {"deactivation_kinds": []}

    @pytest.mark.asyncio
    async def test_turn_on_schedules_confirm_read(self) -> None:
        # #338 option A: the write can be accepted and silently not applied,
        # so the entity must be corrected by an independent read-back.
        sw, coordinator = self._make()
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_turn_on()

        coordinator.schedule_bypass_confirm.assert_called_once_with("d1", expected=True)

    @pytest.mark.asyncio
    async def test_turn_off_schedules_confirm_read(self) -> None:
        sw, coordinator = self._make(bypassed=True)
        coordinator.devices_api.send_command = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_turn_off()

        coordinator.schedule_bypass_confirm.assert_called_once_with("d1", expected=False)

    @pytest.mark.asyncio
    async def test_no_confirm_scheduled_when_the_write_fails(self) -> None:
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        sw, coordinator = self._make()
        coordinator.devices_api.send_command = AsyncMock(
            side_effect=DeviceCommandError("bypass: permission_denied", reason="permission_denied")
        )
        coordinator.async_request_refresh = AsyncMock()

        with pytest.raises(HomeAssistantError):
            await sw.async_turn_on()

        coordinator.schedule_bypass_confirm.assert_not_called()


class TestBypassSwitchSetup:
    """`async_setup_entry` gates bypass switches by the `bypass_switches` option."""

    async def _run(self, *, mode: str | None, perms: set | None) -> set[str]:
        from custom_components.aegis_ajax.switch import AjaxBypassSwitch, async_setup_entry

        coordinator = MagicMock()
        coordinator.rooms = {}
        hub = MagicMock(device_type="hub_two_plus", hub_id="hub-1")
        sensor = MagicMock(device_type="door_protect", hub_id="hub-1")
        coordinator.devices = {"hub-1": hub, "d1": sensor}
        space = MagicMock(id="s1", hub_id="hub-1")
        coordinator.spaces = {"s1": space}
        coordinator.spaces_api.get_member_space_permissions = AsyncMock(return_value=perms)

        entry = MagicMock()
        entry.runtime_data = coordinator
        entry.data = {"user_hex_id": "ABCD1234"}
        entry.options = {} if mode is None else {"bypass_switches": mode}
        added: list = []

        def _add(entities: list, *a: object, **k: object) -> None:
            added.extend(entities)

        await async_setup_entry(MagicMock(), entry, _add)
        return {e._device_id for e in added if isinstance(e, AjaxBypassSwitch)}

    @pytest.mark.asyncio
    async def test_always_creates_for_non_hub(self) -> None:
        ids = await self._run(mode="always", perms=None)
        assert ids == {"d1"}

    @pytest.mark.asyncio
    async def test_never_creates_none(self) -> None:
        ids = await self._run(mode="never", perms={"DEVICE_EDIT"})
        assert ids == set()

    @pytest.mark.asyncio
    async def test_auto_creates_when_user_has_device_edit(self) -> None:
        ids = await self._run(mode="auto", perms={"ARM", "DEVICE_EDIT"})
        assert ids == {"d1"}

    @pytest.mark.asyncio
    async def test_auto_skips_when_user_lacks_device_edit(self) -> None:
        ids = await self._run(mode="auto", perms={"ARM", "DISARM"})
        assert ids == set()

    @pytest.mark.asyncio
    async def test_auto_fail_open_when_permissions_unknown(self) -> None:
        ids = await self._run(mode="auto", perms=None)
        assert ids == {"d1"}

    @pytest.mark.asyncio
    async def test_default_is_auto(self) -> None:
        # No option set → default (auto); user lacks DEVICE_EDIT → no switches.
        ids = await self._run(mode=None, perms={"ARM"})
        assert ids == set()


def _reg_entry(entity_id: str, unique_id: str, domain: str = "switch") -> MagicMock:
    e = MagicMock()
    e.entity_id = entity_id
    e.unique_id = unique_id
    e.domain = domain
    return e


class TestBypassOrphanEviction:
    """`async_setup_entry` removes bypass-switch entities the current
    `bypass_switches` option no longer provides — HA doesn't self-heal orphans
    (#bypass)."""

    async def _run(
        self, *, mode: str | None, perms: set | None, registry_entries: list
    ) -> list[str]:
        from custom_components.aegis_ajax.switch import async_setup_entry

        coordinator = MagicMock()
        coordinator.rooms = {}
        hub = MagicMock(device_type="hub_two_plus", hub_id="hub-1")
        sensor = MagicMock(device_type="door_protect", hub_id="hub-1")
        coordinator.devices = {"hub-1": hub, "d1": sensor}
        space = MagicMock(id="s1", hub_id="hub-1")
        coordinator.spaces = {"s1": space}
        coordinator.spaces_api.get_member_space_permissions = AsyncMock(return_value=perms)

        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.runtime_data = coordinator
        entry.data = {"user_hex_id": "ABCD1234"}
        entry.options = {} if mode is None else {"bypass_switches": mode}

        removed: list[str] = []
        entity_reg = MagicMock()
        entity_reg.async_remove.side_effect = removed.append

        def _add(entities: list, *a: object, **k: object) -> None:
            pass

        with (
            patch(
                "custom_components.aegis_ajax.switch.er.async_get",
                return_value=entity_reg,
            ),
            patch(
                "custom_components.aegis_ajax.switch.er.async_entries_for_config_entry",
                return_value=registry_entries,
            ),
        ):
            await async_setup_entry(MagicMock(), entry, _add)
        return removed

    @pytest.mark.asyncio
    async def test_never_evicts_existing_bypass(self) -> None:
        removed = await self._run(
            mode="never",
            perms={"DEVICE_EDIT"},
            registry_entries=[_reg_entry("switch.d1_bypass", "aegis_ajax_d1_bypass")],
        )
        assert removed == ["switch.d1_bypass"]

    @pytest.mark.asyncio
    async def test_always_keeps_provided_bypass(self) -> None:
        removed = await self._run(
            mode="always",
            perms=None,
            registry_entries=[_reg_entry("switch.d1_bypass", "aegis_ajax_d1_bypass")],
        )
        assert removed == []

    @pytest.mark.asyncio
    async def test_auto_evicts_when_permission_lost(self) -> None:
        removed = await self._run(
            mode="auto",
            perms={"ARM"},
            registry_entries=[_reg_entry("switch.d1_bypass", "aegis_ajax_d1_bypass")],
        )
        assert removed == ["switch.d1_bypass"]

    @pytest.mark.asyncio
    async def test_channel_switches_are_never_evicted(self) -> None:
        removed = await self._run(
            mode="never",
            perms={"DEVICE_EDIT"},
            registry_entries=[
                _reg_entry("switch.relay_1", "aegis_ajax_relay1_switch_1"),
                _reg_entry("switch.d1_bypass", "aegis_ajax_d1_bypass"),
            ],
        )
        assert removed == ["switch.d1_bypass"]

    @pytest.mark.asyncio
    async def test_non_switch_domain_ignored(self) -> None:
        removed = await self._run(
            mode="never",
            perms={"DEVICE_EDIT"},
            registry_entries=[
                _reg_entry("sensor.d1_bypass", "aegis_ajax_d1_bypass", domain="sensor"),
            ],
        )
        assert removed == []


class TestAjaxChimeSwitch:
    """Hub-wide Chime switch (#239)."""

    def _make(self, chime_status: object = None, online: bool = True) -> tuple[object, MagicMock]:
        from custom_components.aegis_ajax.const import ChimeStatus
        from custom_components.aegis_ajax.switch import AjaxChimeSwitch

        if chime_status is None:
            chime_status = ChimeStatus.ENABLED
        coordinator = MagicMock()
        coordinator.rooms = {}
        hub = MagicMock(device_type="hub_two_plus")
        coordinator.devices = {"hub-1": hub}
        space = MagicMock(id="s1", hub_id="hub-1")
        space.is_online = online
        space.chime_status = chime_status
        coordinator.spaces = {"s1": space}
        sw = AjaxChimeSwitch(coordinator=coordinator, space_id="s1", hub_id="hub-1")
        return sw, coordinator

    def test_unique_id(self) -> None:
        sw, _ = self._make()
        assert sw.unique_id == "aegis_ajax_hub-1_chime"

    def test_translation_key(self) -> None:
        sw, _ = self._make()
        assert sw._attr_translation_key == "chime"

    def test_is_config_entity(self) -> None:
        from homeassistant.helpers.entity import EntityCategory

        sw, _ = self._make()
        assert sw._attr_entity_category == EntityCategory.CONFIG

    def test_is_on_when_enabled(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        sw, _ = self._make(chime_status=ChimeStatus.ENABLED)
        assert sw.is_on is True

    def test_is_off_when_can_be_enabled(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        sw, _ = self._make(chime_status=ChimeStatus.CAN_BE_ENABLED)
        assert sw.is_on is False

    def test_is_off_when_disabled(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        sw, _ = self._make(chime_status=ChimeStatus.DISABLED)
        assert sw.is_on is False

    def test_available_requires_online_and_supported(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        sw, _ = self._make(chime_status=ChimeStatus.ENABLED, online=True)
        assert sw.available is True

    def test_unavailable_when_offline(self) -> None:
        sw, _ = self._make(online=False)
        assert sw.available is False

    def test_unavailable_when_unspecified(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        sw, _ = self._make(chime_status=ChimeStatus.UNSPECIFIED)
        assert sw.available is False

    def test_is_on_none_when_space_missing(self) -> None:
        sw, coordinator = self._make()
        coordinator.spaces = {}
        assert sw.is_on is None

    @pytest.mark.asyncio
    async def test_turn_on_enables(self) -> None:
        sw, coordinator = self._make()
        coordinator.devices_api.set_chimes_mode = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_turn_on()

        coordinator.devices_api.set_chimes_mode.assert_awaited_once_with("hub-1", enable=True)
        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_turn_off_disables(self) -> None:
        sw, coordinator = self._make()
        coordinator.devices_api.set_chimes_mode = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await sw.async_turn_off()

        coordinator.devices_api.set_chimes_mode.assert_awaited_once_with("hub-1", enable=False)

    @pytest.mark.asyncio
    async def test_permission_denied_surfaces_homeassistant_error(self) -> None:
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        sw, coordinator = self._make()
        coordinator.devices_api.set_chimes_mode = AsyncMock(
            side_effect=DeviceCommandError(
                "chimes_mode: permission_denied", reason="permission_denied"
            )
        )
        coordinator.async_request_refresh = AsyncMock()

        with pytest.raises(HomeAssistantError) as exc:
            await sw.async_turn_on()

        assert exc.value.translation_key == "command_permission_denied"
        coordinator.async_request_refresh.assert_not_awaited()


class TestChimeSwitchSetup:
    """`async_setup_entry` creates a Chime switch only for hubs that expose it."""

    async def _run(self, *, chime_status: object) -> set[str]:
        from custom_components.aegis_ajax.switch import AjaxChimeSwitch, async_setup_entry

        coordinator = MagicMock()
        coordinator.rooms = {}
        hub = MagicMock(device_type="hub_two_plus", hub_id="hub-1")
        coordinator.devices = {"hub-1": hub}
        space = MagicMock(id="s1", hub_id="hub-1")
        space.chime_status = chime_status
        coordinator.spaces = {"s1": space}

        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.runtime_data = coordinator
        entry.data = {"user_hex_id": "ABCD1234"}
        entry.options = {"bypass_switches": "never"}
        added: list = []

        def _add(entities: list, *a: object, **k: object) -> None:
            added.extend(entities)

        with (
            patch("custom_components.aegis_ajax.switch.er.async_get", return_value=MagicMock()),
            patch(
                "custom_components.aegis_ajax.switch.er.async_entries_for_config_entry",
                return_value=[],
            ),
        ):
            await async_setup_entry(MagicMock(), entry, _add)
        return {e.unique_id for e in added if isinstance(e, AjaxChimeSwitch)}

    @pytest.mark.asyncio
    async def test_creates_when_enabled(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        ids = await self._run(chime_status=ChimeStatus.ENABLED)
        assert ids == {"aegis_ajax_hub-1_chime"}

    @pytest.mark.asyncio
    async def test_creates_when_can_be_enabled(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        ids = await self._run(chime_status=ChimeStatus.CAN_BE_ENABLED)
        assert ids == {"aegis_ajax_hub-1_chime"}

    @pytest.mark.asyncio
    async def test_no_switch_when_unspecified(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        ids = await self._run(chime_status=ChimeStatus.UNSPECIFIED)
        assert ids == set()


class TestChimeOrphanEviction:
    """Chime switches no longer provided are evicted (#239)."""

    async def _run(self, *, chime_status: object, registry_entries: list) -> list[str]:
        from custom_components.aegis_ajax.switch import async_setup_entry

        coordinator = MagicMock()
        coordinator.rooms = {}
        hub = MagicMock(device_type="hub_two_plus", hub_id="hub-1")
        coordinator.devices = {"hub-1": hub}
        space = MagicMock(id="s1", hub_id="hub-1")
        space.chime_status = chime_status
        coordinator.spaces = {"s1": space}
        coordinator.spaces_api.get_member_space_permissions = AsyncMock(return_value=None)

        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.runtime_data = coordinator
        entry.data = {"user_hex_id": "ABCD1234"}
        entry.options = {"bypass_switches": "never"}

        removed: list[str] = []
        entity_reg = MagicMock()
        entity_reg.async_remove.side_effect = removed.append

        def _add(entities: list, *a: object, **k: object) -> None:
            pass

        with (
            patch("custom_components.aegis_ajax.switch.er.async_get", return_value=entity_reg),
            patch(
                "custom_components.aegis_ajax.switch.er.async_entries_for_config_entry",
                return_value=registry_entries,
            ),
        ):
            await async_setup_entry(MagicMock(), entry, _add)
        return removed

    @pytest.mark.asyncio
    async def test_evicts_when_unspecified(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        removed = await self._run(
            chime_status=ChimeStatus.UNSPECIFIED,
            registry_entries=[_reg_entry("switch.hub_chime", "aegis_ajax_hub-1_chime")],
        )
        assert removed == ["switch.hub_chime"]

    @pytest.mark.asyncio
    async def test_keeps_when_supported(self) -> None:
        from custom_components.aegis_ajax.const import ChimeStatus

        removed = await self._run(
            chime_status=ChimeStatus.ENABLED,
            registry_entries=[_reg_entry("switch.hub_chime", "aegis_ajax_hub-1_chime")],
        )
        assert removed == []
