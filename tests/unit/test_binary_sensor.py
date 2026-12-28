"""Tests for binary sensor entities."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.aegis_ajax.api.hts.hub_state import (
    KEY_ACTIVE_CHANNELS,
    HubNetworkState,
    parse_hub_params,
)
from custom_components.aegis_ajax.api.models import (
    Device,
    MonitoringCompany,
    MonitoringCompanyStatus,
    Space,
)
from custom_components.aegis_ajax.binary_sensor import (
    _WIRE_INPUT_DEVICE_TYPES,
    BINARY_SENSOR_TYPES,
    AjaxBinarySensor,
    AjaxConnectivitySensor,
    AjaxCraConnectionSensor,
    AjaxHubNetworkBinarySensor,
    AjaxHubPowerSensor,
    AjaxHubWifiSensor,
    AjaxProblemSensor,
    async_setup_entry,
)
from custom_components.aegis_ajax.const import ConnectionStatus, DeviceState, SecurityState
from custom_components.aegis_ajax.device_handlers import _DEVICE_HANDLERS, capabilities_for


def _sensor_keys_for(device_type: str) -> list[str]:
    device = Device(
        id="test",
        hub_id="hub",
        name="Test device",
        device_type=device_type,
        room_id=None,
        group_id=None,
        state=DeviceState.ONLINE,
        malfunctions=0,
        bypassed=False,
        statuses={},
        battery=None,
    )
    return list(capabilities_for(device).binary_sensor_keys)


class _DeviceTypeSensorsHelper:
    def __contains__(self, device_type: object) -> bool:
        return isinstance(device_type, str) and device_type in _DEVICE_HANDLERS

    def __getitem__(self, device_type: str) -> list[str]:
        return _sensor_keys_for(device_type)


_DEVICE_TYPE_SENSORS = _DeviceTypeSensorsHelper()


class TestBinarySensorTypes:
    def test_door_sensor_type_exists(self) -> None:
        assert "door_opened" in BINARY_SENSOR_TYPES

    def test_motion_sensor_type_exists(self) -> None:
        assert "motion_detected" in BINARY_SENSOR_TYPES

    def test_smoke_sensor_type_exists(self) -> None:
        assert "smoke_detected" in BINARY_SENSOR_TYPES

    def test_leak_sensor_type_exists(self) -> None:
        assert "leak_detected" in BINARY_SENSOR_TYPES

    def test_tamper_sensor_type_exists(self) -> None:
        assert "tamper" in BINARY_SENSOR_TYPES

    def test_co_sensor_type_exists(self) -> None:
        assert "co_detected" in BINARY_SENSOR_TYPES

    def test_high_temperature_type_exists(self) -> None:
        assert "high_temperature" in BINARY_SENSOR_TYPES

    def test_gsm_connected_type_exists(self) -> None:
        assert "gsm_connected" in BINARY_SENSOR_TYPES

    def test_lid_opened_type_exists(self) -> None:
        assert "lid_opened" in BINARY_SENSOR_TYPES

    def test_external_contact_broken_type_exists(self) -> None:
        assert "external_contact_broken" in BINARY_SENSOR_TYPES

    def test_case_drilling_type_exists(self) -> None:
        assert "case_drilling" in BINARY_SENSOR_TYPES

    def test_anti_masking_type_exists(self) -> None:
        assert "anti_masking" in BINARY_SENSOR_TYPES

    def test_malfunction_type_exists(self) -> None:
        assert "malfunction" in BINARY_SENSOR_TYPES

    def test_interference_type_exists(self) -> None:
        assert "interference" in BINARY_SENSOR_TYPES

    def test_relay_stuck_type_exists(self) -> None:
        assert "relay_stuck" in BINARY_SENSOR_TYPES

    def test_always_active_type_exists(self) -> None:
        assert "always_active" in BINARY_SENSOR_TYPES

    def test_glass_break_sensor_type_exists(self) -> None:
        assert "glass_break" in BINARY_SENSOR_TYPES

    def test_external_contact_open_type_is_an_opening_sensor(self) -> None:
        # #413: mirrors the app's per-input Alerte/OK contact state — open =
        # disrupted. OPENING, not SAFETY: the whole point is a door/garage
        # state usable independently of the alarm.
        from homeassistant.components.binary_sensor import BinarySensorDeviceClass

        assert "external_contact_open" in BINARY_SENSOR_TYPES
        assert (
            BINARY_SENSOR_TYPES["external_contact_open"].device_class
            == BinarySensorDeviceClass.OPENING
        )

    def test_delay_when_leaving_is_a_disabled_diagnostic_flag(self) -> None:
        # #443: a read-only mirror of the detector's "Delay when leaving"
        # setting. No device class fits a configuration flag; diagnostic and
        # off by default like the hub siren settings (#438).
        from homeassistant.const import EntityCategory

        info = BINARY_SENSOR_TYPES["delay_when_leaving"]
        assert info.device_class is None
        assert info.translation_key == "delay_when_leaving"
        assert info.entity_category == EntityCategory.DIAGNOSTIC
        assert info.enabled_default is False

    def test_delay_when_leaving_goes_to_arming_capable_families_only(self) -> None:
        # Families whose device model carries an arming part (door/motion/
        # combi detectors and MotionCams); keypads, sirens, fire detectors,
        # wire inputs and hubs have no leaving delay to mirror.
        for dtype in (
            "door_protect",
            "door_protect_plus",
            "motion_protect",
            "motion_protect_curtain_outdoor_plus",
            "dual_curtain_outdoor",
            "motion_cam_phod",
            "combi_protect",
        ):
            assert "delay_when_leaving" in _sensor_keys_for(dtype), dtype
        for dtype in (
            "keypad_combi",
            "street_siren",
            "fire_protect_two",
            "wire_input_mt",
            "hub_two_4g",
            "glass_protect",
            "unknown_family",
        ):
            assert "delay_when_leaving" not in _sensor_keys_for(dtype), dtype

    def test_wired_inputs_get_the_contact_sensor(self) -> None:
        # Only the capture-validated families (#413); plain wire_input and
        # transmitter key the same concept on different sub-keys.
        assert "external_contact_open" in _DEVICE_TYPE_SENSORS["wire_input_mt"]
        assert "external_contact_open" in _DEVICE_TYPE_SENSORS["wire_input_rs"]
        assert "external_contact_open" not in _DEVICE_TYPE_SENSORS["wire_input"]
        assert "external_contact_open" not in _DEVICE_TYPE_SENSORS["transmitter"]

    def test_dual_curtain_outdoor_gets_a_motion_sensor(self) -> None:
        # #434: the family was missing from the map, so it fell through to the
        # tamper-only default and the detector produced no motion entity —
        # invisible to every perimeter automation.
        assert "motion_detected" in _DEVICE_TYPE_SENSORS["dual_curtain_outdoor"]
        assert "tamper" in _DEVICE_TYPE_SENSORS["dual_curtain_outdoor"]

    def test_vibration_sensor_type_exists(self) -> None:
        assert "vibration" in BINARY_SENSOR_TYPES

    def test_tilt_sensor_type_exists(self) -> None:
        assert "tilt" in BINARY_SENSOR_TYPES

    def test_steam_sensor_type_exists(self) -> None:
        assert "steam" in BINARY_SENSOR_TYPES

    def test_wire_input_alert_type_exists(self) -> None:
        assert "wire_input_alert" in BINARY_SENSOR_TYPES


class TestAjaxBinarySensor:
    def _make_device(self, statuses: dict) -> Device:
        return Device(
            id="dev-1",
            hub_id="hub-1",
            name="Front Door",
            device_type="door_protect",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses=statuses,
            battery=None,
        )

    def test_is_on_true(self) -> None:
        device = self._make_device({"door_opened": True})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert sensor.is_on is True

    def test_is_on_false_when_key_absent(self) -> None:
        device = self._make_device({})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert sensor.is_on is False

    def test_is_on_false_when_no_device(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert sensor.is_on is False

    def test_unique_id(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": self._make_device({})}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert sensor.unique_id == "aegis_ajax_dev-1_door_opened"

    def test_device_info_with_device(self) -> None:
        device = self._make_device({})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert sensor._attr_device_info is not None
        assert ("aegis_ajax", "dev-1") in sensor._attr_device_info["identifiers"]

    def test_device_info_without_device(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert not hasattr(sensor, "_attr_device_info") or sensor._attr_device_info is None

    def test_available_when_online(self) -> None:
        device = self._make_device({})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert sensor.available is True

    def test_unavailable_when_device_missing(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="door_opened"
        )
        assert sensor.available is False

    def test_tamper_has_translation_key(self) -> None:
        device = self._make_device({"tamper": True})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(coordinator=coordinator, device_id="dev-1", status_key="tamper")
        assert sensor._attr_translation_key == "tamper"

    def test_motion_sensor(self) -> None:
        device = self._make_device({"motion_detected": True})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="motion_detected"
        )
        assert sensor.is_on is True

    def test_tamper_sensor(self) -> None:
        device = self._make_device({"tamper": True})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(coordinator=coordinator, device_id="dev-1", status_key="tamper")
        assert sensor.is_on is True

    def test_delay_when_leaving_reflects_the_status_flag(self) -> None:
        # #443 — presence-only status: the key exists when the setting is on
        # and is absent otherwise (statuses are rebuilt from every snapshot).
        from homeassistant.const import EntityCategory

        coordinator = MagicMock()
        coordinator.devices = {"dev-1": self._make_device({"delay_when_leaving": True})}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="delay_when_leaving"
        )
        assert sensor.is_on is True
        assert sensor.entity_category == EntityCategory.DIAGNOSTIC
        assert sensor.entity_registry_enabled_default is False
        assert sensor.device_class is None

        coordinator.devices = {"dev-1": self._make_device({})}
        assert sensor.is_on is False

    def test_non_hub_device_has_via_device_on_old_ha(self) -> None:
        device = self._make_device({})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        with patch("custom_components.aegis_ajax.entity._VIA_DEVICE_ID_SUPPORTED", False):
            sensor = AjaxBinarySensor(
                coordinator=coordinator, device_id="dev-1", status_key="door_opened"
            )
        assert sensor._attr_device_info is not None
        assert sensor._attr_device_info.get("via_device") == ("aegis_ajax", "hub-1")

    def test_non_hub_device_links_by_registry_id_on_new_ha(self) -> None:
        # #444: on HA 2026.8+ the link is the hub's registry entry id, which
        # the entity asks the coordinator for at construction time.
        device = self._make_device({})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        coordinator.hub_registry_id.return_value = "reg-hub-1"
        with patch("custom_components.aegis_ajax.entity._VIA_DEVICE_ID_SUPPORTED", True):
            sensor = AjaxBinarySensor(
                coordinator=coordinator, device_id="dev-1", status_key="door_opened"
            )
        assert sensor._attr_device_info is not None
        assert sensor._attr_device_info.get("via_device_id") == "reg-hub-1"
        assert "via_device" not in sensor._attr_device_info
        coordinator.hub_registry_id.assert_called_once_with("hub-1")

    def test_motion_sensor_extra_attributes_with_timestamp(self) -> None:
        device = self._make_device({"motion_detected": True, "motion_detected_at": 1700000000})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="motion_detected"
        )
        attrs = sensor.extra_state_attributes
        assert attrs.get("detected_at") == 1700000000

    def test_motion_sensor_extra_attributes_without_timestamp(self) -> None:
        device = self._make_device({"motion_detected": True})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dev-1", status_key="motion_detected"
        )
        attrs = sensor.extra_state_attributes
        assert attrs == {}

    def test_non_motion_sensor_no_extra_attributes(self) -> None:
        device = self._make_device({"tamper": True})
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxBinarySensor(coordinator=coordinator, device_id="dev-1", status_key="tamper")
        assert sensor.extra_state_attributes == {}


class TestAjaxCraConnectionSensor:
    def _make_hub_device(self) -> Device:
        return Device(
            id="hub-1",
            hub_id="hub-1",
            name="Hub",
            device_type="hub_two_4g",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )

    def _make_space(self, companies: tuple[MonitoringCompany, ...]) -> Space:
        return Space(
            id="space-1",
            hub_id="hub-1",
            name="Home",
            security_state=SecurityState.DISARMED,
            connection_status=ConnectionStatus.ONLINE,
            malfunctions_count=0,
            monitoring_companies=companies,
            monitoring_companies_loaded=True,
        )

    def test_unique_id_matches_legacy_entity(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": self._make_hub_device()}
        coordinator.spaces = {"space-1": self._make_space(())}

        sensor = AjaxCraConnectionSensor(coordinator, "space-1", "hub-1")

        assert sensor.unique_id == "aegis_ajax_hub-1_monitoring_active"

    def test_is_on_when_space_has_approved_monitoring_company(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": self._make_hub_device()}
        coordinator.spaces = {
            "space-1": self._make_space(
                (
                    MonitoringCompany(
                        name="Central One",
                        status=MonitoringCompanyStatus.APPROVED,
                    ),
                )
            )
        }

        sensor = AjaxCraConnectionSensor(coordinator, "space-1", "hub-1")

        assert sensor.is_on is True

    def test_is_off_when_space_has_only_pending_monitoring_company(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": self._make_hub_device()}
        coordinator.spaces = {
            "space-1": self._make_space(
                (
                    MonitoringCompany(
                        name="Central One",
                        status=MonitoringCompanyStatus.PENDING_APPROVAL,
                    ),
                )
            )
        }

        sensor = AjaxCraConnectionSensor(coordinator, "space-1", "hub-1")

        assert sensor.is_on is False

    def test_is_unavailable_until_monitoring_snapshot_loaded(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": self._make_hub_device()}
        coordinator.spaces = {
            "space-1": replace(self._make_space(()), monitoring_companies_loaded=False)
        }

        sensor = AjaxCraConnectionSensor(coordinator, "space-1", "hub-1")

        assert sensor.available is False

    def test_is_on_when_hub_reports_cms_active(self) -> None:
        """Primary signal — matches the Ajax app's "Conectada" row (#?).

        The hub's `monitoring.cms_active` flag is the same boolean the
        mobile app surfaces on the "Central receptora de alarmas" row.
        It takes priority over the (empty) `monitoring_companies` list:
        cobranded installs (Protegim, AIKO, etc.) often have an active
        CMS channel without an APPROVED company entry in the snapshot.
        """
        hub = replace(self._make_hub_device(), statuses={"monitoring_active": True})
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub}
        coordinator.spaces = {"space-1": self._make_space(())}

        sensor = AjaxCraConnectionSensor(coordinator, "space-1", "hub-1")

        assert sensor.available is True
        assert sensor.is_on is True

    def test_is_off_when_hub_reports_cms_inactive(self) -> None:
        """Hub-reported `cms_active=False` wins even with an approved company."""
        hub = replace(self._make_hub_device(), statuses={"monitoring_active": False})
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub}
        coordinator.spaces = {
            "space-1": self._make_space(
                (
                    MonitoringCompany(
                        name="Central One",
                        status=MonitoringCompanyStatus.APPROVED,
                    ),
                )
            )
        }

        sensor = AjaxCraConnectionSensor(coordinator, "space-1", "hub-1")

        assert sensor.available is True
        assert sensor.is_on is False

    def test_available_via_hub_status_when_space_snapshot_not_loaded(self) -> None:
        """Hub status is enough — don't gate availability on the space snapshot."""
        hub = replace(self._make_hub_device(), statuses={"monitoring_active": True})
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub}
        coordinator.spaces = {
            "space-1": replace(self._make_space(()), monitoring_companies_loaded=False)
        }

        sensor = AjaxCraConnectionSensor(coordinator, "space-1", "hub-1")

        assert sensor.available is True
        assert sensor.is_on is True


class TestDeviceTypeSensors:
    def test_glass_protect_s_in_device_types(self) -> None:
        assert "glass_protect_s" in _DEVICE_TYPE_SENSORS

    def test_glass_protect_fibra_in_device_types(self) -> None:
        assert "glass_protect_fibra" in _DEVICE_TYPE_SENSORS

    def test_combi_protect_s_in_device_types(self) -> None:
        assert "combi_protect_s" in _DEVICE_TYPE_SENSORS

    def test_combi_protect_fibra_in_device_types(self) -> None:
        assert "combi_protect_fibra" in _DEVICE_TYPE_SENSORS

    def test_home_siren_in_device_types(self) -> None:
        assert "home_siren" in _DEVICE_TYPE_SENSORS

    def test_street_siren_in_device_types(self) -> None:
        assert "street_siren" in _DEVICE_TYPE_SENSORS

    def test_rex_in_device_types(self) -> None:
        assert "rex" in _DEVICE_TYPE_SENSORS

    def test_rex_2_in_device_types(self) -> None:
        assert "rex_2" in _DEVICE_TYPE_SENSORS

    def test_fire_protect_plus_has_co(self) -> None:
        assert "co_detected" in _DEVICE_TYPE_SENSORS["fire_protect_plus"]

    @pytest.mark.parametrize("device_type", ["en54_h", "en54_hs", "en54_s", "en54_s_a"])
    def test_en54_detectors_have_one_fire_alarm(self, device_type: str) -> None:
        # #742: the alarm arrives as `fire_alarm_fp`, never as smoke or heat.
        assert _DEVICE_TYPE_SENSORS[device_type] == ["fire_alarm_fp", "tamper"]

    def test_leak_protect_has_leak(self) -> None:
        # #211: key must be `leak_protect` — the device_type `parse_device`
        # emits (ObjectType oneof field name). The old plural `leaks_protect`
        # never matched, so LeakProtect units showed no leak sensor.
        assert "leak_detected" in _DEVICE_TYPE_SENSORS["leak_protect"]
        assert "leaks_protect" not in _DEVICE_TYPE_SENSORS

    def test_door_protect_s_in_device_types(self) -> None:
        assert "door_protect_s" in _DEVICE_TYPE_SENSORS

    def test_door_protect_g3_in_device_types(self) -> None:
        assert "door_protect_g3" in _DEVICE_TYPE_SENSORS

    def test_motion_cam_fibra_in_device_types(self) -> None:
        assert "motion_cam_fibra" in _DEVICE_TYPE_SENSORS

    def test_glass_protect_has_glass_break(self) -> None:
        assert "glass_break" in _DEVICE_TYPE_SENSORS["glass_protect"]

    def test_glass_protect_s_has_glass_break(self) -> None:
        assert "glass_break" in _DEVICE_TYPE_SENSORS["glass_protect_s"]

    def test_glass_protect_fibra_has_glass_break(self) -> None:
        assert "glass_break" in _DEVICE_TYPE_SENSORS["glass_protect_fibra"]

    def test_combi_protect_has_glass_break(self) -> None:
        assert "glass_break" in _DEVICE_TYPE_SENSORS["combi_protect"]

    def test_combi_protect_s_has_glass_break(self) -> None:
        assert "glass_break" in _DEVICE_TYPE_SENSORS["combi_protect_s"]

    def test_combi_protect_fibra_has_glass_break(self) -> None:
        assert "glass_break" in _DEVICE_TYPE_SENSORS["combi_protect_fibra"]

    def test_door_protect_plus_has_vibration(self) -> None:
        assert "vibration" in _DEVICE_TYPE_SENSORS["door_protect_plus"]

    def test_door_protect_plus_fibra_has_vibration(self) -> None:
        assert "vibration" in _DEVICE_TYPE_SENSORS["door_protect_plus_fibra"]

    def test_door_protect_s_plus_has_vibration(self) -> None:
        assert "vibration" in _DEVICE_TYPE_SENSORS["door_protect_s_plus"]

    # DoorProtect Plus accelerometer — only the `_plus` variants ship the
    # accelerometer that distinguishes vibration from tilt.
    @pytest.mark.parametrize(
        "device_type",
        [
            "door_protect_plus",
            "door_protect_plus_fibra",
            "door_protect_s_plus",
            "door_protect_plus_g3_fibra",
        ],
    )
    def test_door_protect_plus_family_has_tilt(self, device_type: str) -> None:
        assert "tilt" in _DEVICE_TYPE_SENSORS[device_type]

    @pytest.mark.parametrize(
        "device_type",
        [
            "door_protect",
            "door_protect_fibra",
            "door_protect_s",
            "door_protect_g3",
        ],
    )
    def test_door_protect_non_plus_has_no_tilt(self, device_type: str) -> None:
        assert "tilt" not in _DEVICE_TYPE_SENSORS[device_type]

    @pytest.mark.parametrize(
        "device_type",
        [
            "door_protect",
            "door_protect_plus",
            "door_protect_fibra",
            "door_protect_s",
            "door_protect_s_plus",
            "door_protect_plus_fibra",
            "door_protect_g3",
            "door_protect_plus_g3_fibra",
        ],
    )
    def test_door_protect_family_has_external_contact_alert(self, device_type: str) -> None:
        assert "external_contact_alert" in _DEVICE_TYPE_SENSORS[device_type]

    # FireProtect 2 family — Ajax's catalog uses both `_2` (legacy) and
    # `_two*` (current) for the same generation. Every variant must surface
    # at least the tamper sensor; the multi-sensor models also expose smoke,
    # CO and heat. (Bug #51 — the cloud sends `fire_protect_two`, the older
    # mapping only knew `fire_protect_2`.)
    @pytest.mark.parametrize(
        "device_type",
        [
            "fire_protect_2",
            "fire_protect_two",
            "fire_protect_two_base",
            "fire_protect_two_plus",
            "fire_protect_two_plus_sb",
            "fire_protect_two_sb",
            "fire_protect_two_hcrb",
            "fire_protect_two_hcsb",
            "fire_protect_two_hrb",
            "fire_protect_two_hsb",
            "fire_protect_two_crb",
            "fire_protect_two_csb",
            "fire_protect_two_h_ac",
            "fire_protect_two_c_ac",
            "fire_protect_two_hc_ac",
            "fire_protect_two_hs_ac",
            "fire_protect_two_hsc_ac",
            "fire_protect_two_c_rb_ul",
            "fire_protect_two_h_rb_ul",
            "fire_protect_two_hs_ac_ul",
            "fire_protect_two_hs_rb_ul",
            "fire_protect_two_hs_sb_ul",
            "fire_protect_two_hsc_ac_ul",
            "fire_protect_two_hsc_rb_ul",
            "fire_protect_two_hsc_sb_ul",
        ],
    )
    def test_fire_protect_two_family_has_tamper(self, device_type: str) -> None:
        assert device_type in _DEVICE_TYPE_SENSORS
        assert "tamper" in _DEVICE_TYPE_SENSORS[device_type]

    @pytest.mark.parametrize(
        "device_type",
        [
            "fire_protect_2",
            "fire_protect_two",
            "fire_protect_two_base",
            "fire_protect_two_plus",
            "fire_protect_two_plus_sb",
            "fire_protect_two_sb",
            "fire_protect_two_hs_ac",
            "fire_protect_two_hsc_ac",
            "fire_protect_two_hcrb",
            "fire_protect_two_hcsb",
        ],
    )
    def test_fire_protect_two_smoke_variants_have_smoke(self, device_type: str) -> None:
        assert "smoke_detected" in _DEVICE_TYPE_SENSORS[device_type]

    # Steam discrimination is a FireProtect 2 feature — every variant whose
    # smoke chamber is present (i.e. that already exposes `smoke_detected`)
    # should also surface the steam-discriminator entity so users can tell a
    # cooking/shower steam alert apart from real smoke.
    @pytest.mark.parametrize(
        "device_type",
        [
            "fire_protect_2",
            "fire_protect_two",
            "fire_protect_two_base",
            "fire_protect_two_plus",
            "fire_protect_two_plus_sb",
            "fire_protect_two_sb",
            "fire_protect_two_hcrb",
            "fire_protect_two_hcsb",
            "fire_protect_two_hs_ac",
            "fire_protect_two_hsc_ac",
            "fire_protect_two_hs_ac_ul",
            "fire_protect_two_hs_rb_ul",
            "fire_protect_two_hs_sb_ul",
            "fire_protect_two_hsc_ac_ul",
            "fire_protect_two_hsc_rb_ul",
            "fire_protect_two_hsc_sb_ul",
        ],
    )
    def test_fire_protect_two_smoke_variants_have_steam(self, device_type: str) -> None:
        assert "steam" in _DEVICE_TYPE_SENSORS[device_type]

    @pytest.mark.parametrize(
        "device_type",
        [
            "fire_protect",
            "fire_protect_plus",
            "fire_protect_two_hrb",
            "fire_protect_two_hsb",
            "fire_protect_two_crb",
            "fire_protect_two_csb",
            "fire_protect_two_h_ac",
            "fire_protect_two_c_ac",
            "fire_protect_two_hc_ac",
            "fire_protect_two_c_rb_ul",
            "fire_protect_two_h_rb_ul",
        ],
    )
    def test_fire_protect_without_smoke_chamber_has_no_steam(self, device_type: str) -> None:
        assert "steam" not in _DEVICE_TYPE_SENSORS[device_type]

    # #231: CO is the optional cell on the FireProtect 2 line. The generic
    # object_type (which the cloud reports for plain Heat/Smoke RB units that
    # lack a dedicated enum variant) must NOT advertise a CO sensor — that
    # created a phantom "Clear" CO entity on detectors with no CO cell.
    @pytest.mark.parametrize(
        "device_type",
        [
            "fire_protect_2",
            "fire_protect_two",
            "fire_protect",
            "fire_protect_two_hrb",
            "fire_protect_two_hsb",
            "fire_protect_two_h_ac",
            "fire_protect_two_h_rb_ul",
            "fire_protect_two_hs_ac",
            "fire_protect_two_hs_ac_ul",
            "fire_protect_two_hs_rb_ul",
            "fire_protect_two_hs_sb_ul",
        ],
    )
    def test_fire_protect_without_co_cell_has_no_co(self, device_type: str) -> None:
        assert "co_detected" not in _DEVICE_TYPE_SENSORS[device_type]

    # Regression guard: every variant whose object_type explicitly encodes a CO
    # cell (`*_c*`, `*_hc*`, `*_hsc*`) must keep its CO sensor.
    @pytest.mark.parametrize(
        "device_type",
        [
            "fire_protect_plus",
            "fire_protect_two_crb",
            "fire_protect_two_csb",
            "fire_protect_two_c_ac",
            "fire_protect_two_c_rb_ul",
            "fire_protect_two_hcrb",
            "fire_protect_two_hcsb",
            "fire_protect_two_hc_ac",
            "fire_protect_two_hsc_ac",
            "fire_protect_two_hsc_ac_ul",
            "fire_protect_two_hsc_rb_ul",
            "fire_protect_two_hsc_sb_ul",
        ],
    )
    def test_fire_protect_with_co_cell_has_co(self, device_type: str) -> None:
        assert "co_detected" in _DEVICE_TYPE_SENSORS[device_type]

    # Hub family — `hub`, `hub_plus`, `hub_two_4g` were already mapped, but
    # the v3 catalog also names `hub_two`, `hub_two_plus`, `hub_hybrid_*`,
    # `hub_mega`, `hub_lite`, `hub_4g`, `hub_three`, etc. Anyone running a
    # Hub 2 / Hub 2 Plus was missing the hub-level GSM/lid entities because
    # of the same legacy-vs-current naming mismatch.
    @pytest.mark.parametrize(
        "device_type",
        [
            "hub",
            "hub_plus",
            "hub_4g",
            "hub_lite",
            "hub_two",
            "hub_two_plus",
            "hub_two_4g",
            "hub_two_lte_rtk",
            "hub_three",
            "hub_fibra",
            "hub_hybrid_2",
            "hub_hybrid_4g",
            "hub_mega",
            "hub_void_4g",
            "hub_yavir",
            "hub_yavir_plus",
            "hub_fire",
            "hub_superior",
        ],
    )
    def test_hub_family_has_gsm_and_lid_sensors(self, device_type: str) -> None:
        sensors = _DEVICE_TYPE_SENSORS[device_type]
        assert "gsm_connected" in sensors
        assert "lid_opened" in sensors

    # Range Extender naming — `rex` / `rex_2` were the legacy keys; current
    # cloud naming is `range_extender` / `range_extender_2`. Both must be
    # accepted as known device types so we don't fall back to tamper-only.
    @pytest.mark.parametrize(
        "device_type",
        [
            "rex",
            "rex_2",
            "range_extender",
            "range_extender_2",
            "range_extender_2_fire",
        ],
    )
    def test_range_extender_aliases_known(self, device_type: str) -> None:
        assert device_type in _DEVICE_TYPE_SENSORS

    def test_wire_input_mt_in_device_types(self) -> None:
        assert "wire_input_mt" in _DEVICE_TYPE_SENSORS

    def test_wire_input_in_device_types(self) -> None:
        assert "wire_input" in _DEVICE_TYPE_SENSORS

    def test_wire_input_mt_has_alert_sensor(self) -> None:
        assert "wire_input_alert" in _DEVICE_TYPE_SENSORS["wire_input_mt"]

    def test_wire_input_has_alert_sensor(self) -> None:
        assert "wire_input_alert" in _DEVICE_TYPE_SENSORS["wire_input"]

    def test_wire_input_mt_keeps_tamper(self) -> None:
        # Backwards compatibility: wire_input_mt used to fall back to the
        # default ["tamper"] bucket. Keep the tamper entity so existing users
        # don't see orphaned "unavailable" entries after upgrade.
        assert "tamper" in _DEVICE_TYPE_SENSORS["wire_input_mt"]

    def test_wire_input_keeps_tamper(self) -> None:
        assert "tamper" in _DEVICE_TYPE_SENSORS["wire_input"]

    def test_transmitter_has_wire_input_alert_sensor(self) -> None:
        # Issue #65: Transmitter Jeweller exposes only tamper, not the
        # intrusion line carried by the wired sensor it bridges.
        assert "wire_input_alert" in _DEVICE_TYPE_SENSORS["transmitter"]

    def test_transmitter_keeps_tamper(self) -> None:
        assert "tamper" in _DEVICE_TYPE_SENSORS["transmitter"]


class TestWireInputAlertSensor:
    """Binary sensor behaviour for wired-input alerts (MultiTransmitter children)."""

    def _make_device(self, statuses: dict) -> Device:
        return Device(
            id="wi-1",
            hub_id="hub-1",
            name="Kitchen window",
            device_type="wire_input_mt",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses=statuses,
            battery=None,
        )

    def test_is_on_true(self) -> None:
        device = self._make_device({"wire_input_alert": True})
        coordinator = MagicMock()
        coordinator.devices = {"wi-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="wi-1", status_key="wire_input_alert"
        )
        assert sensor.is_on is True

    def test_is_on_false(self) -> None:
        device = self._make_device({"wire_input_alert": False})
        coordinator = MagicMock()
        coordinator.devices = {"wi-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="wi-1", status_key="wire_input_alert"
        )
        assert sensor.is_on is False

    def test_alarm_type_attribute(self) -> None:
        device = self._make_device({"wire_input_alert": True, "wire_input_alarm_type": "intrusion"})
        coordinator = MagicMock()
        coordinator.devices = {"wi-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="wi-1", status_key="wire_input_alert"
        )
        assert sensor.extra_state_attributes == {"alarm_type": "intrusion"}

    def test_alarm_type_absent_no_attributes(self) -> None:
        device = self._make_device({"wire_input_alert": True})
        coordinator = MagicMock()
        coordinator.devices = {"wi-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="wi-1", status_key="wire_input_alert"
        )
        assert sensor.extra_state_attributes == {}

    def test_is_on_via_external_contact_broken(self) -> None:
        # Some hub firmwares emit state changes through external_contact_broken
        # rather than wire_input_status. The wire_input_alert entity on a
        # wire_input_mt device must reflect it.
        device = self._make_device({"external_contact_broken": True})
        coordinator = MagicMock()
        coordinator.devices = {"wi-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="wi-1", status_key="wire_input_alert"
        )
        assert sensor.is_on is True

    def test_is_on_via_external_contact_alert(self) -> None:
        device = self._make_device({"external_contact_alert": True})
        coordinator = MagicMock()
        coordinator.devices = {"wi-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="wi-1", status_key="wire_input_alert"
        )
        assert sensor.is_on is True

    def test_is_on_false_when_all_sources_clear(self) -> None:
        device = self._make_device({})
        coordinator = MagicMock()
        coordinator.devices = {"wi-1": device}
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="wi-1", status_key="wire_input_alert"
        )
        assert sensor.is_on is False

    def test_every_wire_input_alert_family_is_or_reduced(self) -> None:
        # wire_input_rs got the alert entity after the OR-reduce list was
        # written and was left out of it; keep the two in step.
        with_alert = {
            dtype for dtype in _DEVICE_HANDLERS if "wire_input_alert" in _sensor_keys_for(dtype)
        }
        assert with_alert == _WIRE_INPUT_DEVICE_TYPES

    @pytest.mark.parametrize("device_type", sorted(_WIRE_INPUT_DEVICE_TYPES))
    def test_wire_input_alert_or_reduces_external_contact(self, device_type: str) -> None:
        # Issue #65: the Transmitter Jeweller may surface the intrusion line
        # via any of wire_input_status / external_contact_broken /
        # external_contact_alert depending on hub firmware. The unified
        # entity must reflect any of them, on every wired-input family.
        for source in ("wire_input_alert", "external_contact_broken", "external_contact_alert"):
            device = Device(
                id="tr-1",
                hub_id="hub-1",
                name="Transmitter",
                device_type=device_type,
                room_id=None,
                group_id=None,
                state=DeviceState.ONLINE,
                malfunctions=0,
                bypassed=False,
                statuses={source: True},
                battery=None,
            )
            coordinator = MagicMock()
            coordinator.devices = {"tr-1": device}
            sensor = AjaxBinarySensor(
                coordinator=coordinator, device_id="tr-1", status_key="wire_input_alert"
            )
            assert sensor.is_on is True, f"OR-reduce missed {source} on {device_type}"

    def test_door_protect_external_contact_broken_not_routed_as_alert(self) -> None:
        # Sanity check: the composite OR must apply ONLY to wire_input devices,
        # not to DoorProtect (where external_contact_broken is a distinct fault
        # indicator and is exposed as its own entity with PROBLEM class).
        device = Device(
            id="dp-1",
            hub_id="hub-1",
            name="Front door",
            device_type="door_protect",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={"external_contact_broken": True},
            battery=None,
        )
        coordinator = MagicMock()
        coordinator.devices = {"dp-1": device}
        # A wire_input_alert entity should not exist on door_protect, but if it
        # somehow did, external_contact_broken must not be OR'd into it.
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id="dp-1", status_key="wire_input_alert"
        )
        assert sensor.is_on is False


class TestAjaxConnectivitySensor:
    def _make_device(self, state: DeviceState = DeviceState.ONLINE) -> Device:
        return Device(
            id="dev-1",
            hub_id="hub-1",
            name="Front Door",
            device_type="door_protect",
            room_id=None,
            group_id=None,
            state=state,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )

    def test_is_on_when_device_online(self) -> None:
        device = self._make_device(DeviceState.ONLINE)
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.is_on is True

    def test_is_off_when_device_offline(self) -> None:
        device = self._make_device(DeviceState.OFFLINE)
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.is_on is False

    def test_is_off_when_device_missing(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.is_on is False

    def test_unique_id(self) -> None:
        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.unique_id == "aegis_ajax_dev-1_connectivity"

    def test_entity_category_is_diagnostic(self) -> None:
        from homeassistant.const import EntityCategory

        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="dev-1")
        assert sensor._attr_entity_category == EntityCategory.DIAGNOSTIC

    def test_translation_key(self) -> None:
        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="dev-1")
        assert sensor._attr_translation_key == "connectivity"

    def test_device_info_set(self) -> None:
        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="dev-1")
        assert sensor._attr_device_info is not None
        assert ("aegis_ajax", "dev-1") in sensor._attr_device_info["identifiers"]

    def test_hub_device_no_via_device(self) -> None:
        hub_device = Device(
            id="hub-1",
            hub_id="hub-1",
            name="Hub",
            device_type="hub_two_4g",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub_device}
        sensor = AjaxConnectivitySensor(coordinator=coordinator, device_id="hub-1")
        assert "via_device" not in sensor._attr_device_info


class TestAjaxProblemSensor:
    def _make_device(
        self, malfunctions: int = 0, state: DeviceState = DeviceState.ONLINE
    ) -> Device:
        return Device(
            id="dev-1",
            hub_id="hub-1",
            name="Front Door",
            device_type="door_protect",
            room_id=None,
            group_id=None,
            state=state,
            malfunctions=malfunctions,
            bypassed=False,
            statuses={},
            battery=None,
        )

    def test_is_off_when_no_malfunctions(self) -> None:
        device = self._make_device(malfunctions=0)
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.is_on is False

    def test_is_on_when_malfunctions(self) -> None:
        device = self._make_device(malfunctions=2)
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.is_on is True

    def test_is_off_when_device_missing(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.is_on is False

    def test_available_when_online(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": self._make_device()}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.available is True

    def test_unavailable_when_offline(self) -> None:
        # #585: an offline device kept reporting a stale "OK".
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": self._make_device(state=DeviceState.OFFLINE)}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.available is False

    def test_unique_id(self) -> None:
        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.unique_id == "aegis_ajax_dev-1_problem"

    def test_entity_category_is_diagnostic(self) -> None:
        from homeassistant.const import EntityCategory

        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor._attr_entity_category == EntityCategory.DIAGNOSTIC

    def test_translation_key(self) -> None:
        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor._attr_translation_key == "problem"

    def test_extra_attributes_with_malfunctions(self) -> None:
        device = self._make_device(malfunctions=3)
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        attrs = sensor.extra_state_attributes
        assert attrs == {"malfunctions_count": 3}

    def test_extra_attributes_empty_when_device_missing(self) -> None:
        coordinator = MagicMock()
        coordinator.devices = {}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor.extra_state_attributes == {}

    def test_device_info_set(self) -> None:
        device = self._make_device()
        coordinator = MagicMock()
        coordinator.devices = {"dev-1": device}
        sensor = AjaxProblemSensor(coordinator=coordinator, device_id="dev-1")
        assert sensor._attr_device_info is not None
        assert ("aegis_ajax", "dev-1") in sensor._attr_device_info["identifiers"]


class TestAjaxHubWifiSensor:
    def _make_coordinator(self, wifi_connected: bool | None = True) -> MagicMock:
        hub_device = Device(
            id="hub-1",
            hub_id="hub-1",
            name="Hub Two Plus",
            device_type="hub_two_plus",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub_device}
        coordinator.hub_network = {"hub-1": HubNetworkState(wifi_connected=wifi_connected)}
        return coordinator

    def test_is_on_when_wifi_connected(self) -> None:
        sensor = AjaxHubWifiSensor(self._make_coordinator(True), "hub-1")
        assert sensor.is_on is True

    def test_is_off_when_wifi_not_connected(self) -> None:
        sensor = AjaxHubWifiSensor(self._make_coordinator(False), "hub-1")
        assert sensor.is_on is False

    def test_unknown_until_hub_reports_active_channels(self) -> None:
        """#594 — a startup row without the key renders unknown, not off."""
        coordinator = self._make_coordinator(None)
        sensor = AjaxHubWifiSensor(coordinator, "hub-1")
        assert sensor.available is True
        assert sensor.is_on is None
        coordinator.hub_network["hub-1"] = parse_hub_params(
            {KEY_ACTIVE_CHANNELS: bytes([0b010])}, coordinator.hub_network["hub-1"]
        )
        assert sensor.is_on is True

    def test_available_when_hub_network_exists(self) -> None:
        sensor = AjaxHubWifiSensor(self._make_coordinator(True), "hub-1")
        assert sensor.available is True

    def test_translation_key(self) -> None:
        sensor = AjaxHubWifiSensor(self._make_coordinator(True), "hub-1")
        assert sensor._attr_translation_key == "wifi"

    def test_diagnostic_sensor_stays_available_when_hts_dead(self) -> None:
        """#146 — diagnostic hub-network sensors render cached value during dropouts."""
        coordinator = self._make_coordinator(wifi_connected=True)
        coordinator.is_hts_alive = False
        sensor = AjaxHubWifiSensor(coordinator, "hub-1")
        assert sensor.available is True
        assert sensor.is_on is True


class TestAjaxHubSirenSettingSensors:
    """#438 — hub siren settings ride the SETTINGS_BODY hub row.

    None means the hub's firmware never reported the sub-key, and the
    entity must be `unavailable` rather than a misleading `off` — the
    whole point of #438 is stopping guesswork about siren behaviour.
    """

    def _make_coordinator(
        self,
        siren_on_panic_button: bool | None = True,
        siren_on_any_tamper: bool | None = False,
    ) -> MagicMock:
        hub_device = Device(
            id="hub-1",
            hub_id="hub-1",
            name="Hub Two Plus",
            device_type="hub_two_plus",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub_device}
        coordinator.hub_network = {
            "hub-1": HubNetworkState(
                siren_on_panic_button=siren_on_panic_button,
                siren_on_any_tamper=siren_on_any_tamper,
            )
        }
        return coordinator

    def test_panic_button_setting_on(self) -> None:
        sensor = AjaxHubNetworkBinarySensor(
            self._make_coordinator(siren_on_panic_button=True), "hub-1", "siren_on_panic_button"
        )
        assert sensor.is_on is True
        assert sensor.available is True

    def test_panic_button_setting_off(self) -> None:
        sensor = AjaxHubNetworkBinarySensor(
            self._make_coordinator(siren_on_panic_button=False), "hub-1", "siren_on_panic_button"
        )
        assert sensor.is_on is False
        assert sensor.available is True

    def test_tamper_setting_reads_its_own_attr(self) -> None:
        sensor = AjaxHubNetworkBinarySensor(
            self._make_coordinator(siren_on_any_tamper=True), "hub-1", "siren_on_any_tamper"
        )
        assert sensor.is_on is True

    def test_unavailable_when_hub_never_reported_the_key(self) -> None:
        sensor = AjaxHubNetworkBinarySensor(
            self._make_coordinator(siren_on_panic_button=None), "hub-1", "siren_on_panic_button"
        )
        assert sensor.available is False

    def test_stays_available_on_cached_value_when_hts_dead(self) -> None:
        # Settings don't change at runtime; the cached value through an
        # HTS dropout is still correct, unlike mains_power (#146).
        coordinator = self._make_coordinator(siren_on_panic_button=True)
        coordinator.is_hts_alive = False
        sensor = AjaxHubNetworkBinarySensor(coordinator, "hub-1", "siren_on_panic_button")
        assert sensor.available is True
        assert sensor.is_on is True

    def test_unique_ids_and_translation_keys(self) -> None:
        coordinator = self._make_coordinator()
        panic = AjaxHubNetworkBinarySensor(coordinator, "hub-1", "siren_on_panic_button")
        tamper = AjaxHubNetworkBinarySensor(coordinator, "hub-1", "siren_on_any_tamper")
        assert panic._attr_unique_id == "aegis_ajax_hub-1_siren_on_panic_button"
        assert tamper._attr_unique_id == "aegis_ajax_hub-1_siren_on_any_tamper"
        assert panic._attr_translation_key == "siren_on_panic_button"
        assert tamper._attr_translation_key == "siren_on_any_tamper"

    def test_no_device_class(self) -> None:
        # Neither CONNECTIVITY nor PLUG fits an "is this behaviour
        # enabled" setting; a device class would mislabel the states.
        sensor = AjaxHubNetworkBinarySensor(
            self._make_coordinator(), "hub-1", "siren_on_panic_button"
        )
        assert sensor._attr_device_class is None


class TestAjaxHubRestoreRequiredSensor:
    """#634 — on while the hub blocks arming until a restore after alarm."""

    def _make_coordinator(self, restore_pending: bool | None = True) -> MagicMock:
        hub_device = Device(
            id="hub-1",
            hub_id="hub-1",
            name="Hub Two Plus",
            device_type="hub_two_plus",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub_device}
        coordinator.is_hts_alive = True
        coordinator.hub_network = {"hub-1": HubNetworkState(restore_pending=restore_pending)}
        return coordinator

    def _sensor(self, coordinator: MagicMock) -> AjaxHubNetworkBinarySensor:
        return AjaxHubNetworkBinarySensor(coordinator, "hub-1", "restore_required")

    def test_on_while_pending(self) -> None:
        sensor = self._sensor(self._make_coordinator(True))
        assert sensor.available is True
        assert sensor.is_on is True

    def test_off_when_nothing_pending(self) -> None:
        sensor = self._sensor(self._make_coordinator(False))
        assert sensor.available is True
        assert sensor.is_on is False

    def test_unavailable_until_the_hub_reports_it(self) -> None:
        assert self._sensor(self._make_coordinator(None)).available is False

    def test_unavailable_when_hts_dead(self) -> None:
        # A cached "off" through an outage would hide a pending restore.
        coordinator = self._make_coordinator(False)
        coordinator.is_hts_alive = False
        assert self._sensor(coordinator).available is False

    def test_problem_class_enabled_and_not_diagnostic(self) -> None:
        # Meant for automations and dashboards, unlike the diagnostic hub
        # sensors that are disabled by default.
        from homeassistant.components.binary_sensor import BinarySensorDeviceClass

        sensor = self._sensor(self._make_coordinator())
        assert sensor._attr_device_class == BinarySensorDeviceClass.PROBLEM
        assert sensor.entity_category is None
        assert sensor.entity_registry_enabled_default is True
        assert sensor._attr_unique_id == "aegis_ajax_hub-1_restore_required"
        assert sensor._attr_translation_key == "restore_required"

    def test_other_hub_sensors_stay_diagnostic(self) -> None:
        from homeassistant.const import EntityCategory

        sensor = AjaxHubNetworkBinarySensor(
            self._make_coordinator(), "hub-1", "siren_on_any_tamper"
        )
        assert sensor.entity_category == EntityCategory.DIAGNOSTIC
        assert sensor.entity_registry_enabled_default is False


class TestAjaxHubPowerSensor:
    """`mains_power` is the operational alert exception (#146).

    Unlike other hub-network sensors it MUST go `unavailable` while
    HTS is down — otherwise a real hub power loss during the outage
    would be silenced by the cached `externally_powered=True` snapshot.
    """

    def _make_coordinator(
        self, externally_powered: bool = True, hts_alive: bool = True
    ) -> MagicMock:
        hub_device = Device(
            id="hub-1",
            hub_id="hub-1",
            name="Hub Two Plus",
            device_type="hub_two_plus",
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )
        coordinator = MagicMock()
        coordinator.devices = {"hub-1": hub_device}
        coordinator.hub_network = {"hub-1": HubNetworkState(externally_powered=externally_powered)}
        coordinator.is_hts_alive = hts_alive
        return coordinator

    def test_is_on_when_externally_powered(self) -> None:
        sensor = AjaxHubPowerSensor(self._make_coordinator(externally_powered=True), "hub-1")
        assert sensor.is_on is True

    def test_is_off_when_running_on_battery(self) -> None:
        sensor = AjaxHubPowerSensor(self._make_coordinator(externally_powered=False), "hub-1")
        assert sensor.is_on is False

    def test_available_when_hts_alive(self) -> None:
        sensor = AjaxHubPowerSensor(self._make_coordinator(hts_alive=True), "hub-1")
        assert sensor.available is True

    def test_unavailable_when_hts_dead(self) -> None:
        """HTS down → mains_power refuses to fall back to the cached snapshot."""
        sensor = AjaxHubPowerSensor(self._make_coordinator(hts_alive=False), "hub-1")
        assert sensor.available is False

    def test_unavailable_when_no_hub_network_yet(self) -> None:
        coordinator = self._make_coordinator()
        coordinator.hub_network = {}
        sensor = AjaxHubPowerSensor(coordinator, "hub-1")
        assert sensor.available is False


def _reg_entry(entity_id: str, unique_id: str, domain: str = "binary_sensor") -> MagicMock:
    e = MagicMock()
    e.entity_id = entity_id
    e.unique_id = unique_id
    e.domain = domain
    return e


class TestOrphanCoSensorEviction:
    """#231: phantom CO sensors on no-CO FireProtect 2 units are evicted."""

    def _make_device(self, device_id: str, device_type: str) -> Device:
        return Device(
            id=device_id,
            hub_id="hub-1",
            name="FireProtect 2 RB",
            device_type=device_type,
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses={},
            battery=None,
        )

    async def _run(self, *, devices: dict[str, Device], registry_entries: list) -> list[str]:
        coordinator = MagicMock()
        coordinator.devices = devices
        coordinator.spaces = {}
        coordinator.rooms = {}

        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.runtime_data = coordinator

        removed: list[str] = []
        entity_reg = MagicMock()
        entity_reg.async_remove.side_effect = removed.append

        def _add(entities: list, *a: object, **k: object) -> None:
            pass

        with (
            patch(
                "custom_components.aegis_ajax.binary_sensor.er.async_get",
                return_value=entity_reg,
            ),
            patch(
                "custom_components.aegis_ajax.binary_sensor.er.async_entries_for_config_entry",
                return_value=registry_entries,
            ),
        ):
            await async_setup_entry(MagicMock(), entry, _add)
        return removed

    @pytest.mark.asyncio
    async def test_evicts_co_on_generic_no_co_device(self) -> None:
        removed = await self._run(
            devices={"d1": self._make_device("d1", "fire_protect_two")},
            registry_entries=[_reg_entry("binary_sensor.d1_co", "aegis_ajax_d1_co_detected")],
        )
        assert removed == ["binary_sensor.d1_co"]

    @pytest.mark.asyncio
    async def test_keeps_co_on_co_equipped_device(self) -> None:
        removed = await self._run(
            devices={"d1": self._make_device("d1", "fire_protect_two_hcrb")},
            registry_entries=[_reg_entry("binary_sensor.d1_co", "aegis_ajax_d1_co_detected")],
        )
        assert removed == []

    @pytest.mark.asyncio
    async def test_does_not_touch_other_binary_sensors(self) -> None:
        removed = await self._run(
            devices={"d1": self._make_device("d1", "fire_protect_two")},
            registry_entries=[
                _reg_entry("binary_sensor.d1_smoke", "aegis_ajax_d1_smoke_detected"),
                _reg_entry("binary_sensor.d1_co", "aegis_ajax_d1_co_detected"),
            ],
        )
        assert removed == ["binary_sensor.d1_co"]

    @pytest.mark.asyncio
    async def test_skips_eviction_when_no_devices_loaded(self) -> None:
        # A transient empty snapshot must NOT wipe a legitimate CO entity.
        removed = await self._run(
            devices={},
            registry_entries=[_reg_entry("binary_sensor.d1_co", "aegis_ajax_d1_co_detected")],
        )
        assert removed == []


class TestKeyfobActiveSensor:
    """Experimental SpaceControl keyfob 'Active' diagnostic sensor."""

    @staticmethod
    def _keyfob():  # noqa: ANN205
        from custom_components.aegis_ajax.api.hts.keyfobs import Keyfob

        return Keyfob(
            id="2ACCB91C",
            hub_id="002B1A51",
            name="ALICE",
            index=751,
            active=True,
            flags_hex="01:01:01:01",
        )

    def test_entity_reflects_keyfob_state(self) -> None:
        from custom_components.aegis_ajax.binary_sensor import AjaxKeyfobActiveSensor

        coordinator = MagicMock()
        coordinator.keyfobs = {"2ACCB91C": self._keyfob()}
        sensor = AjaxKeyfobActiveSensor(coordinator, "2ACCB91C")

        assert sensor.unique_id == "aegis_ajax_2ACCB91C_active"
        assert sensor.available is True
        assert sensor.is_on is True
        assert sensor.extra_state_attributes == {
            "index": 751,
            "flags_hex": "01:01:01:01",
            "experimental": True,
        }
        # Grouped under a single virtual "Keyfobs" device per hub; the entity
        # itself is named after the keyfob.
        assert sensor.name == "ALICE"
        assert sensor.device_info["identifiers"] == {("aegis_ajax", "002B1A51_keyfobs")}
        assert sensor.device_info["translation_key"] == "keyfobs"  # translated name (#607)

    def test_keyfob_device_links_to_hub_by_registry_id_on_new_ha(self) -> None:
        # #444: the virtual Keyfobs device builds its own DeviceInfo and must
        # follow the same via_device → via_device_id migration as the rest.
        from custom_components.aegis_ajax.binary_sensor import AjaxKeyfobActiveSensor

        coordinator = MagicMock()
        coordinator.keyfobs = {"2ACCB91C": self._keyfob()}
        coordinator.hub_registry_id.return_value = "reg-hub"
        with patch("custom_components.aegis_ajax.entity._VIA_DEVICE_ID_SUPPORTED", True):
            sensor = AjaxKeyfobActiveSensor(coordinator, "2ACCB91C")
        assert sensor.device_info["via_device_id"] == "reg-hub"
        assert "via_device" not in sensor.device_info
        coordinator.hub_registry_id.assert_called_once_with("002B1A51")

    def test_keyfob_device_keeps_identifier_link_on_old_ha(self) -> None:
        from custom_components.aegis_ajax.binary_sensor import AjaxKeyfobActiveSensor

        coordinator = MagicMock()
        coordinator.keyfobs = {"2ACCB91C": self._keyfob()}
        with patch("custom_components.aegis_ajax.entity._VIA_DEVICE_ID_SUPPORTED", False):
            sensor = AjaxKeyfobActiveSensor(coordinator, "2ACCB91C")
        assert sensor.device_info["via_device"] == ("aegis_ajax", "002B1A51")
        assert "via_device_id" not in sensor.device_info

    def test_unavailable_when_keyfob_gone(self) -> None:
        from custom_components.aegis_ajax.binary_sensor import AjaxKeyfobActiveSensor

        coordinator = MagicMock()
        coordinator.keyfobs = {"2ACCB91C": self._keyfob()}
        sensor = AjaxKeyfobActiveSensor(coordinator, "2ACCB91C")
        coordinator.keyfobs = {}

        assert sensor.available is False
        assert sensor.is_on is False
        assert sensor.extra_state_attributes == {}

    @pytest.mark.asyncio
    async def test_dynamic_add_via_dispatcher(self) -> None:
        from custom_components.aegis_ajax.binary_sensor import AjaxKeyfobActiveSensor

        coordinator = MagicMock()
        coordinator.devices = {}
        coordinator.spaces = {}
        coordinator.rooms = {}
        coordinator.keyfobs = {}  # none known at setup

        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.runtime_data = coordinator

        added: list = []

        def _add(entities: list, *a: object, **k: object) -> None:
            added.extend(entities)

        captured: dict = {}

        def _fake_connect(hass: object, signal: str, cb: object):  # noqa: ANN202
            captured["signal"] = signal
            captured["cb"] = cb
            return lambda: None

        with patch(
            "custom_components.aegis_ajax.binary_sensor.async_dispatcher_connect",
            side_effect=_fake_connect,
        ):
            await async_setup_entry(MagicMock(), entry, _add)

        # No keyfobs at setup → none added yet, but the dispatcher is wired.
        assert not [e for e in added if isinstance(e, AjaxKeyfobActiveSensor)]
        assert captured["signal"].endswith("_new_device")

        # The dispatcher target MUST be a HA @callback: a plain function is
        # classified as HassJobType.Executor and runs on a SyncWorker thread,
        # where async_add_entities' eager task creation raises "RuntimeError:
        # loop is not the running loop" and the entity is silently lost.
        # Bites on every config-entry reload (boot escapes it only because
        # platform setup usually finishes after HTS discovery). #284 report.
        from homeassistant.core import is_callback

        assert is_callback(captured["cb"])

        # Keyfob discovered at runtime → dispatcher callback adds exactly one.
        coordinator.keyfobs = {"2ACCB91C": self._keyfob()}
        captured["cb"]("2ACCB91C")
        kf_entities = [e for e in added if isinstance(e, AjaxKeyfobActiveSensor)]
        assert len(kf_entities) == 1
        assert kf_entities[0].unique_id == "aegis_ajax_2ACCB91C_active"

        # Idempotent: a duplicate signal for the same id does not double-add.
        captured["cb"]("2ACCB91C")
        assert len([e for e in added if isinstance(e, AjaxKeyfobActiveSensor)]) == 1
