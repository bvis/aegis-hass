"""Tests for hub network state parser (TLV key-value → HubNetworkState)."""

import dataclasses

import pytest

from custom_components.aegis_ajax.api.hts.hub_state import (
    KEY_ACTIVE_CHANNELS,
    KEY_ALARM_HAPPENED,
    KEY_ETH_DHCP,
    KEY_ETH_DNS,
    KEY_ETH_GATE,
    KEY_ETH_IP,
    KEY_ETH_MASK,
    KEY_GSM_NETWORK_STATUS,
    KEY_GSM_SIGNAL_LVL,
    KEY_HUB_FIRMWARE,
    KEY_HUB_POWERED,
    KEY_RESTORE_REQUIRED,
    KEY_SIREN_ON_ANY_TAMPER,
    KEY_SIREN_ON_PANIC_BUTTON,
    KEY_WIFI_SSID,
    HubNetworkState,
    _bool_val,
    _byte_val,
    _int_to_ip,
    _ip_val,
    _str_val,
    parse_hub_params,
)

# ---------------------------------------------------------------------------
# HubNetworkState defaults
# ---------------------------------------------------------------------------


class TestHubNetworkStateDefaults:
    def test_connections_default_unknown(self) -> None:
        # #594: a hub row without the active-channels key must not read
        # as "disconnected".
        s = HubNetworkState()
        assert s.ethernet_connected is None
        assert s.wifi_connected is None
        assert s.gsm_connected is None
        assert s.primary_connection is None

    def test_signal_levels_default_unknown(self) -> None:
        s = HubNetworkState()
        assert s.gsm_signal_level == "unknown"
        assert s.gsm_network_type == "unknown"
        assert s.wifi_signal_level == "unknown"

    def test_externally_powered_default_false(self) -> None:
        assert HubNetworkState().externally_powered is False

    def test_is_frozen(self) -> None:
        s = HubNetworkState()
        with pytest.raises(dataclasses.FrozenInstanceError):
            s.ethernet_connected = True  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Hub siren settings (#438) — legacy proto fields 101/102 on the hub's
# SETTINGS_BODY row, confirmed present on real hardware 2026-08-29.
# ---------------------------------------------------------------------------


class TestHubSirenSettings:
    def test_defaults_are_none(self) -> None:
        s = HubNetworkState()
        assert s.siren_on_panic_button is None
        assert s.siren_on_any_tamper is None
        assert s.siren_on_panic_button_raw is None
        assert s.siren_on_any_tamper_raw is None

    def test_one_byte_values(self) -> None:
        state = parse_hub_params(
            {
                KEY_SIREN_ON_PANIC_BUTTON: b"\x01",
                KEY_SIREN_ON_ANY_TAMPER: b"\x00",
            }
        )
        assert state.siren_on_panic_button is True
        assert state.siren_on_any_tamper is False

    def test_wider_values_decode_by_magnitude_not_first_byte(self) -> None:
        # The declared proto type is bool but the HTS wire width is
        # unobserved for these keys — a 4-byte 00000001 must read as
        # enabled, so first-byte decoding would be wrong.
        state = parse_hub_params(
            {
                KEY_SIREN_ON_PANIC_BUTTON: b"\x00\x00\x00\x01",
                KEY_SIREN_ON_ANY_TAMPER: b"\x00\x00\x00\x00",
            }
        )
        assert state.siren_on_panic_button is True
        assert state.siren_on_any_tamper is False

    def test_raw_values_kept_for_diagnostics(self) -> None:
        state = parse_hub_params(
            {
                KEY_SIREN_ON_PANIC_BUTTON: b"\x00\x02",
                KEY_SIREN_ON_ANY_TAMPER: b"\x01",
            }
        )
        assert state.siren_on_panic_button_raw == 2
        assert state.siren_on_any_tamper_raw == 1

    def test_absent_keys_preserve_existing(self) -> None:
        existing = parse_hub_params(
            {
                KEY_SIREN_ON_PANIC_BUTTON: b"\x01",
                KEY_SIREN_ON_ANY_TAMPER: b"\x00",
            }
        )
        updated = parse_hub_params({KEY_HUB_POWERED: b"\x01"}, existing)
        assert updated.siren_on_panic_button is True
        assert updated.siren_on_any_tamper is False

    def test_empty_value_stays_unknown(self) -> None:
        state = parse_hub_params({KEY_SIREN_ON_PANIC_BUTTON: b""})
        assert state.siren_on_panic_button is None
        assert state.siren_on_panic_button_raw is None

    def test_key_numbers_are_the_legacy_proto_field_numbers(self) -> None:
        assert KEY_SIREN_ON_ANY_TAMPER == 0x65  # field 101
        assert KEY_SIREN_ON_PANIC_BUTTON == 0x66  # field 102


# ---------------------------------------------------------------------------
# Restoration after alarm (#634) — legacy proto fields 187/188, one byte each.
# Byte values are the reporter's trace on a Hub 2 Plus, 2026-10-24.
# ---------------------------------------------------------------------------


class TestHubRestoreAfterAlarm:
    def test_defaults_are_none(self) -> None:
        s = HubNetworkState()
        assert s.restore_pending is None
        assert s.alarm_happened_raw is None
        assert s.restore_required_raw is None

    def test_trace_from_a_real_hub(self) -> None:
        # SETTINGS_BODY at connect, then STATUS_BODY refreshes.
        state = parse_hub_params({KEY_RESTORE_REQUIRED: b"\x98", KEY_ALARM_HAPPENED: b"\x00"})
        assert state.restore_pending is False
        assert state.restore_required_raw == 0x98
        # A detector lost connection: restore pending.
        state = parse_hub_params({KEY_ALARM_HAPPENED: b"\x80"}, state)
        assert state.restore_pending is True
        assert state.alarm_happened_raw == 0x80
        # Restore accepted.
        state = parse_hub_params({KEY_ALARM_HAPPENED: b"\x00"}, state)
        assert state.restore_pending is False
        assert state.restore_required_raw == 0x98

    def test_any_bit_means_pending(self) -> None:
        # Only "non-zero = pending" is established, not what each bit means.
        for raw in (b"\x01", b"\x40", b"\x00\x01"):
            assert parse_hub_params({KEY_ALARM_HAPPENED: raw}).restore_pending is True

    def test_absent_key_preserves_existing(self) -> None:
        existing = parse_hub_params({KEY_ALARM_HAPPENED: b"\x80"})
        updated = parse_hub_params({KEY_HUB_POWERED: b"\x01"}, existing)
        assert updated.restore_pending is True

    def test_empty_value_stays_unknown(self) -> None:
        state = parse_hub_params({KEY_ALARM_HAPPENED: b""})
        assert state.restore_pending is None
        assert state.alarm_happened_raw is None

    def test_setting_alone_does_not_decide_pending(self) -> None:
        state = parse_hub_params({KEY_RESTORE_REQUIRED: b"\x98"})
        assert state.restore_pending is None

    def test_key_numbers_are_the_legacy_proto_field_numbers(self) -> None:
        assert KEY_RESTORE_REQUIRED == 0xBB  # field 187
        assert KEY_ALARM_HAPPENED == 0xBC  # field 188


# ---------------------------------------------------------------------------
# primary_connection priority
# ---------------------------------------------------------------------------


class TestPrimaryConnection:
    def test_ethernet_wins_over_all(self) -> None:
        s = HubNetworkState(ethernet_connected=True, wifi_connected=True, gsm_connected=True)
        assert s.primary_connection == "ethernet"

    def test_wifi_wins_over_gsm(self) -> None:
        s = HubNetworkState(wifi_connected=True, gsm_connected=True)
        assert s.primary_connection == "wifi"

    def test_gsm_only(self) -> None:
        s = HubNetworkState(gsm_connected=True)
        assert s.primary_connection == "gsm"

    def test_none_when_all_false(self) -> None:
        s = HubNetworkState(ethernet_connected=False, wifi_connected=False, gsm_connected=False)
        assert s.primary_connection == "none"


# ---------------------------------------------------------------------------
# active_channels bitmask (bit0=eth, bit1=wifi, bit2=gsm)
# ---------------------------------------------------------------------------


class TestActiveChannelsBitmask:
    def test_bit0_sets_ethernet(self) -> None:
        state = parse_hub_params({KEY_ACTIVE_CHANNELS: bytes([0b001])})
        assert state.ethernet_connected is True
        assert state.wifi_connected is False
        assert state.gsm_connected is False

    def test_bit1_sets_wifi(self) -> None:
        state = parse_hub_params({KEY_ACTIVE_CHANNELS: bytes([0b010])})
        assert state.wifi_connected is True
        assert state.ethernet_connected is False
        assert state.gsm_connected is False

    def test_bit2_sets_gsm(self) -> None:
        state = parse_hub_params({KEY_ACTIVE_CHANNELS: bytes([0b100])})
        assert state.gsm_connected is True
        assert state.ethernet_connected is False
        assert state.wifi_connected is False

    def test_all_bits_set(self) -> None:
        state = parse_hub_params({KEY_ACTIVE_CHANNELS: bytes([0b111])})
        assert state.ethernet_connected is True
        assert state.wifi_connected is True
        assert state.gsm_connected is True

    def test_zero_clears_all(self) -> None:
        state = parse_hub_params({KEY_ACTIVE_CHANNELS: bytes([0x00])})
        assert state.ethernet_connected is False
        assert state.wifi_connected is False
        assert state.gsm_connected is False


# ---------------------------------------------------------------------------
# Ethernet IP parsing
# ---------------------------------------------------------------------------


class TestEthernetIP:
    def test_parse_ip_192_168_1_1(self) -> None:
        ip_bytes = bytes([192, 168, 1, 1])
        state = parse_hub_params({KEY_ETH_IP: ip_bytes})
        assert state.ethernet_ip == "192.168.1.1"

    def test_parse_ip_10_0_0_1(self) -> None:
        ip_bytes = bytes([10, 0, 0, 1])
        state = parse_hub_params({KEY_ETH_IP: ip_bytes})
        assert state.ethernet_ip == "10.0.0.1"

    def test_parse_mask(self) -> None:
        mask_bytes = bytes([255, 255, 255, 0])
        state = parse_hub_params({KEY_ETH_MASK: mask_bytes})
        assert state.ethernet_mask == "255.255.255.0"

    def test_parse_gateway(self) -> None:
        gw_bytes = bytes([10, 0, 0, 254])
        state = parse_hub_params({KEY_ETH_GATE: gw_bytes})
        assert state.ethernet_gateway == "10.0.0.254"

    def test_parse_dns(self) -> None:
        dns_bytes = bytes([8, 8, 8, 8])
        state = parse_hub_params({KEY_ETH_DNS: dns_bytes})
        assert state.ethernet_dns == "8.8.8.8"


# ---------------------------------------------------------------------------
# hub_powered
# ---------------------------------------------------------------------------


class TestHubPowered:
    def test_powered_on(self) -> None:
        state = parse_hub_params({KEY_HUB_POWERED: bytes([1])})
        assert state.externally_powered is True

    def test_powered_off(self) -> None:
        state = parse_hub_params({KEY_HUB_POWERED: bytes([0])})
        assert state.externally_powered is False

    def test_nonzero_is_true(self) -> None:
        state = parse_hub_params({KEY_HUB_POWERED: bytes([0xFF])})
        assert state.externally_powered is True


# ---------------------------------------------------------------------------
# GSM signal
# ---------------------------------------------------------------------------


class TestGsmSignal:
    @pytest.mark.parametrize(
        "code, expected",
        [(0, "unknown"), (1, "weak"), (2, "normal"), (3, "strong")],
    )
    def test_gsm_signal_map(self, code: int, expected: str) -> None:
        state = parse_hub_params({KEY_GSM_SIGNAL_LVL: bytes([code])})
        assert state.gsm_signal_level == expected

    def test_unknown_code_returns_unknown(self) -> None:
        state = parse_hub_params({KEY_GSM_SIGNAL_LVL: bytes([99])})
        assert state.gsm_signal_level == "unknown"


# ---------------------------------------------------------------------------
# GSM network type
# ---------------------------------------------------------------------------


class TestGsmNetwork:
    @pytest.mark.parametrize(
        "code, expected",
        [(0, "unknown"), (1, "gsm"), (2, "2g"), (3, "3g"), (4, "4g")],
    )
    def test_gsm_network_map(self, code: int, expected: str) -> None:
        state = parse_hub_params({KEY_GSM_NETWORK_STATUS: bytes([code])})
        assert state.gsm_network_type == expected

    def test_unknown_code_returns_unknown(self) -> None:
        state = parse_hub_params({KEY_GSM_NETWORK_STATUS: bytes([99])})
        assert state.gsm_network_type == "unknown"


# ---------------------------------------------------------------------------
# Wi-Fi SSID
# ---------------------------------------------------------------------------


class TestWifiSsid:
    def test_plain_ssid(self) -> None:
        state = parse_hub_params({KEY_WIFI_SSID: b"MyNetwork"})
        assert state.wifi_ssid == "MyNetwork"

    def test_null_terminated_ssid(self) -> None:
        state = parse_hub_params({KEY_WIFI_SSID: b"MyNetwork\x00garbage"})
        assert state.wifi_ssid == "MyNetwork"

    def test_empty_ssid(self) -> None:
        state = parse_hub_params({KEY_WIFI_SSID: b""})
        assert state.wifi_ssid == ""


# ---------------------------------------------------------------------------
# Installed firmware version (#388)
# ---------------------------------------------------------------------------


class TestHubFirmwareVersion:
    """#388: the hub's *installed* firmware version.

    The gRPC snapshot only carries a **queued** update, so the update entity
    had no installed side to compare against. `hub_device.proto` declares
    `HubDevice.Firmware.version = 0x37`, and that numbering is the same one
    the HTS hub row uses — all 15 hub keys already decoded match this file,
    including the whole Ethernet and Wi-Fi blocks, and `0x37` appears exactly
    once so nothing else can claim it.

    The proto types it `string`, but the wire carries four binary bytes: a
    big-endian integer whose decimal digits are the version components. The
    bytes below are the real ones captured from a Hub 2 (4G) Jeweller whose
    app screen read 2.40.121 — the app screen is the ground truth here, not
    the declared type.
    """

    def test_key_is_the_proto_field_number(self) -> None:
        # Pinning the constant: a wrong number here silently reads some other
        # field's bytes as a version, which is worse than reading none.
        assert KEY_HUB_FIRMWARE == 0x37

    def test_captured_bytes_decode_to_the_version_the_app_showed(self) -> None:
        # Verbatim capture: hub 2.40.121 sent 0003a9f9 (= 240121).
        state = parse_hub_params({KEY_HUB_FIRMWARE: bytes.fromhex("0003a9f9")})
        assert state.firmware_version == "2.40.121"

    def test_three_digit_patch_and_two_digit_minor(self) -> None:
        # 2.41.116 -> 241116. Second sample from a different hub (#379), so
        # the rule is not fitted to one observation.
        state = parse_hub_params({KEY_HUB_FIRMWARE: (241116).to_bytes(4, "big")})
        assert state.firmware_version == "2.41.116"

    def test_unset_sentinel_reads_as_unknown(self) -> None:
        # INT32_MIN is Ajax's "no value" marker on these numeric version
        # fields — observed on `latest_available_version` with no update
        # available. Rendering it as a version would invent one.
        state = parse_hub_params({KEY_HUB_FIRMWARE: bytes.fromhex("80000000")})
        assert state.firmware_version == ""

    def test_arbitrary_payload_reads_as_unknown_not_as_a_plausible_version(self) -> None:
        # Without a range check every 4-byte value decodes to something that
        # looks like a version: `deadbeef` becomes "37359.28.559". Showing a
        # wrong version is worse than showing none.
        state = parse_hub_params({KEY_HUB_FIRMWARE: bytes.fromhex("deadbeef")})
        assert state.firmware_version == ""

    def test_unexpected_width_reads_as_unknown(self) -> None:
        # A hub that packs this differently must degrade to "no version",
        # never to a wrong one.
        state = parse_hub_params({KEY_HUB_FIRMWARE: b"2.40.121"})
        assert state.firmware_version == ""

    def test_absent_key_leaves_previous_value(self) -> None:
        # Firmwares differ in which sub-keys they put in each body, so a
        # frame without the key must not wipe a version we already read.
        # Observed: this hub sends 0x37 in SETTINGS_BODY but not STATUS_BODY.
        existing = HubNetworkState(firmware_version="2.40.121")
        updated = parse_hub_params({KEY_WIFI_SSID: b"Home"}, existing=existing)
        assert updated.firmware_version == "2.40.121"

    def test_default_is_empty(self) -> None:
        # A hub that never reports it must stay empty rather than inventing
        # a version — the update entity keys its behaviour on this.
        assert HubNetworkState().firmware_version == ""

    def test_raw_packed_value_is_kept(self) -> None:
        # The decode rule rests on two samples. Keeping the raw integer is
        # what makes a hub that packs it differently diagnosable from a
        # diagnostics download instead of needing another capture session.
        state = parse_hub_params({KEY_HUB_FIRMWARE: bytes.fromhex("0003a9f9")})
        assert state.firmware_version_raw == 240121

    def test_raw_kept_even_when_decode_fails(self) -> None:
        state = parse_hub_params({KEY_HUB_FIRMWARE: bytes.fromhex("deadbeef")})
        assert state.firmware_version == ""
        assert state.firmware_version_raw == 0xDEADBEEF


# ---------------------------------------------------------------------------
# Ethernet DHCP
# ---------------------------------------------------------------------------


class TestEthernetDhcp:
    def test_dhcp_enabled(self) -> None:
        state = parse_hub_params({KEY_ETH_DHCP: bytes([1])})
        assert state.ethernet_dhcp is True

    def test_dhcp_disabled(self) -> None:
        state = parse_hub_params({KEY_ETH_DHCP: bytes([0])})
        assert state.ethernet_dhcp is False


# ---------------------------------------------------------------------------
# Merge with existing state (incremental updates)
# ---------------------------------------------------------------------------


class TestMergeWithExisting:
    def test_unmentioned_fields_preserved(self) -> None:
        existing = HubNetworkState(
            ethernet_connected=True,
            ethernet_ip="10.0.0.1",
            gsm_signal_level="strong",
        )
        # Only update hub_powered; all other fields must stay
        updated = parse_hub_params({KEY_HUB_POWERED: bytes([1])}, existing=existing)
        assert updated.ethernet_connected is True
        assert updated.ethernet_ip == "10.0.0.1"
        assert updated.gsm_signal_level == "strong"
        assert updated.externally_powered is True

    def test_updated_field_overwrites(self) -> None:
        existing = HubNetworkState(ethernet_ip="192.168.0.1")
        updated = parse_hub_params({KEY_ETH_IP: bytes([10, 0, 0, 2])}, existing=existing)
        assert updated.ethernet_ip == "10.0.0.2"

    def test_empty_params_returns_clone_of_existing(self) -> None:
        existing = HubNetworkState(wifi_connected=True, wifi_ssid="Home")
        updated = parse_hub_params({}, existing=existing)
        assert updated == existing

    def test_none_existing_uses_defaults(self) -> None:
        state = parse_hub_params({KEY_HUB_POWERED: bytes([1])}, existing=None)
        assert state.externally_powered is True
        assert state.ethernet_connected is None  # default: unreported (#594)

    def test_multiple_keys_merged(self) -> None:
        existing = HubNetworkState(gsm_connected=True)
        params = {
            KEY_ACTIVE_CHANNELS: bytes([0b011]),  # eth + wifi, clear gsm
            KEY_WIFI_SSID: b"Office",
            KEY_HUB_POWERED: bytes([1]),
        }
        updated = parse_hub_params(params, existing=existing)
        assert updated.ethernet_connected is True
        assert updated.wifi_connected is True
        assert updated.gsm_connected is False
        assert updated.wifi_ssid == "Office"
        assert updated.externally_powered is True


# ---------------------------------------------------------------------------
# Helper function unit tests
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_int_to_ip(self) -> None:
        assert _int_to_ip(0xC0A80101) == "192.168.1.1"
        assert _int_to_ip(0x00000000) == "0.0.0.0"
        assert _int_to_ip(0xFFFFFFFF) == "255.255.255.255"

    def test_byte_val(self) -> None:
        assert _byte_val(b"\x05") == 5
        assert _byte_val(b"\x00") == 0
        assert _byte_val(b"\xff\x01") == 255

    def test_bool_val(self) -> None:
        assert _bool_val(b"\x01") is True
        assert _bool_val(b"\x00") is False
        assert _bool_val(b"\xff") is True

    def test_str_val_plain(self) -> None:
        assert _str_val(b"hello") == "hello"

    def test_str_val_null_terminated(self) -> None:
        assert _str_val(b"hello\x00world") == "hello"

    def test_ip_val_four_bytes(self) -> None:
        assert _ip_val(bytes([192, 168, 0, 1])) == "192.168.0.1"

    def test_ip_val_too_short_returns_empty(self) -> None:
        assert _ip_val(bytes([192, 168])) == ""


# ---------------------------------------------------------------------------
# Per-device readings (WallSwitch / Socket family, #123)
# ---------------------------------------------------------------------------

from custom_components.aegis_ajax.api.hts.hub_state import (  # noqa: E402
    DEVICE_KEY_CURRENT_MA,
    DEVICE_KEY_OUTLET_CURRENT_10MA,
    DEVICE_KEY_OUTLET_ENERGY_WH,
    DEVICE_KEY_OUTLET_POWER_W,
    DEVICE_KEY_OUTLET_VOLTAGE_V,
    DEVICE_KEY_POWER_CONSUMED_WH,
    DEVICE_KEY_TEMPERATURE_C,
    DEVICE_KEY_VOLTAGE_V,
    DIRECT_POWER_DEVICE_TYPES,
    ELECTRICAL_DEVICE_TYPES,
    HTS_TEMPERATURE_DEVICE_TYPES,
    DeviceReadings,
    _int_be_val,
    parse_device_readings,
    parse_device_temperature_c,
)


class TestIntBeVal:
    def test_returns_none_for_none_or_empty(self) -> None:
        assert _int_be_val(None) is None
        assert _int_be_val(b"") is None

    def test_single_byte(self) -> None:
        assert _int_be_val(b"\x28") == 40

    def test_two_bytes_be(self) -> None:
        assert _int_be_val(b"\x01\x00") == 256

    def test_four_bytes_be(self) -> None:
        assert _int_be_val(b"\x00\x00\x09\x69") == 0x969  # 2409


class TestDeviceReadingsDefaults:
    def test_defaults_none(self) -> None:
        r = DeviceReadings()
        assert r.current_ma is None
        assert r.power_consumed_wh is None

    def test_is_frozen(self) -> None:
        r = DeviceReadings(current_ma=40, power_consumed_wh=2411)
        with pytest.raises(dataclasses.FrozenInstanceError):
            r.current_ma = 99  # type: ignore[misc]


class TestParseDeviceReadings:
    def test_non_electrical_type_returns_none(self) -> None:
        # MotionProtect-family detectors don't emit current_ma / power_wh.
        assert (
            parse_device_readings(
                "motion_protect",
                {DEVICE_KEY_CURRENT_MA: b"\x28", DEVICE_KEY_POWER_CONSUMED_WH: b"\x09"},
            )
            is None
        )

    def test_wall_switch_full(self) -> None:
        r = parse_device_readings(
            "wall_switch",
            {
                DEVICE_KEY_CURRENT_MA: b"\x00\x00\x00\x28",  # 40 mA
                DEVICE_KEY_POWER_CONSUMED_WH: b"\x00\x00\x09\x69",  # 2409 Wh
                DEVICE_KEY_VOLTAGE_V: b"\x00\xe6",  # 230 V
            },
        )
        assert r == DeviceReadings(current_ma=40, power_consumed_wh=2409, voltage_v=230)

    def test_voltage_parsed_when_other_keys_absent(self) -> None:
        # Voltage updates can land on their own — current and energy
        # must stay absent rather than zeroed.
        r = parse_device_readings(
            "wall_switch",
            {DEVICE_KEY_VOLTAGE_V: b"\x00\xe7"},  # 231 V
        )
        assert r == DeviceReadings(current_ma=None, power_consumed_wh=None, voltage_v=231)

    def test_partial_update_with_only_voltage_keeps_current_and_energy(self) -> None:
        prior = DeviceReadings(current_ma=40, power_consumed_wh=2409, voltage_v=228)
        r = parse_device_readings(
            "wall_switch",
            {DEVICE_KEY_VOLTAGE_V: b"\x00\xe7"},  # 231 V
            existing=prior,
        )
        assert r == DeviceReadings(current_ma=40, power_consumed_wh=2409, voltage_v=231)

    def test_relay_voltage_is_millivolts(self) -> None:
        """A Relay reports 0x35 in millivolts, not volts (#325).

        `relay.proto` declares `voltage_milli_volts = 0x35` while
        `wall_switch.proto` / `socket.proto` declare `voltage_volts` at the
        very same sub-key. 11671 is the raw value from the reporter's
        12 V⎓-fed Relay, which the integration used to surface as
        "11,671 V".
        """
        r = parse_device_readings(
            "relay",
            {DEVICE_KEY_VOLTAGE_V: b"\x2d\x97"},  # 11671 mV
        )
        assert r is not None
        assert r.voltage_v == pytest.approx(11.671)

    def test_relay_voltage_millivolts_on_mains_supply_too(self) -> None:
        """The Relay's unit does not depend on how it is powered (#325).

        The Ajax Relay accepts 7-24 V⎓ *or* 110-230 V~, which is why a
        per-family rescale looked unsafe at first. The proto field name is
        unconditional, so a mains-fed unit simply reports a larger number of
        millivolts — 230 V arrives as 230000, not as 230.
        """
        r = parse_device_readings(
            "relay",
            {DEVICE_KEY_VOLTAGE_V: b"\x03\x82\x70"},  # 230000 mV
        )
        assert r is not None
        assert r.voltage_v == pytest.approx(230.0)

    def test_wall_switch_voltage_still_volts_after_relay_fix(self) -> None:
        """Guard: the mV conversion must stay scoped to `relay` (#325).

        Rescaling the shared WallSwitch/Socket map would turn 230 V into
        0.23 V for every metering device out there.
        """
        for device_type in ("wall_switch", "socket", "socket_g"):
            r = parse_device_readings(device_type, {DEVICE_KEY_VOLTAGE_V: b"\x00\xe6"})
            assert r is not None, device_type
            assert r.voltage_v == 230, device_type

    def test_relay_fibra_base_voltage_left_unscaled(self) -> None:
        """`relay_fibra_base` is deliberately NOT rescaled (#325).

        There is no `relay_fibra*.proto` in `proto_src`, so its unit is
        unobserved. Assuming it matches the Jeweller Relay would be a guess;
        this test pins the decision so a future change is deliberate.
        """
        r = parse_device_readings("relay_fibra_base", {DEVICE_KEY_VOLTAGE_V: b"\x00\xe6"})
        assert r is not None
        assert r.voltage_v == 230

    def test_socket_partial_only_current(self) -> None:
        # Power-consumed sub-key may be absent on a freshly-installed device.
        r = parse_device_readings(
            "socket",
            {DEVICE_KEY_CURRENT_MA: b"\x05"},
        )
        assert r == DeviceReadings(current_ma=5, power_consumed_wh=None)

    def test_electrical_type_with_empty_kv(self) -> None:
        # The device's row was in the body but it carried no readings —
        # returns a DeviceReadings with both fields None, not None.
        r = parse_device_readings("relay_fibra_base", {})
        assert r == DeviceReadings(current_ma=None, power_consumed_wh=None)

    def test_partial_update_without_keys_preserves_existing(self) -> None:
        """STATUS_UPDATE deltas often omit 0x42/0x43; cached readings must survive (#123)."""
        prior = DeviceReadings(current_ma=40, power_consumed_wh=2409)
        # kv carries an unrelated sub-key (the relay state byte) — neither
        # electrical sub-key is present.
        r = parse_device_readings("wall_switch", {0x05: b"\x01"}, existing=prior)
        assert r == prior

    def test_partial_update_with_only_current_keeps_energy(self) -> None:
        prior = DeviceReadings(current_ma=10, power_consumed_wh=2409)
        r = parse_device_readings(
            "wall_switch",
            {DEVICE_KEY_CURRENT_MA: b"\x00\x00\x00\x28"},
            existing=prior,
        )
        assert r == DeviceReadings(current_ma=40, power_consumed_wh=2409)

    def test_partial_update_with_only_energy_keeps_current(self) -> None:
        prior = DeviceReadings(current_ma=40, power_consumed_wh=1000)
        r = parse_device_readings(
            "socket",
            {DEVICE_KEY_POWER_CONSUMED_WH: b"\x00\x00\x09\x69"},
            existing=prior,
        )
        assert r == DeviceReadings(current_ma=40, power_consumed_wh=2409)

    def test_no_existing_passed_falls_back_to_overwrite(self) -> None:
        # Boot-time snapshot path: no prior cache, fresh DeviceReadings built
        # straight from the kv block.
        r = parse_device_readings(
            "wall_switch",
            {DEVICE_KEY_CURRENT_MA: b"\x28"},
        )
        assert r == DeviceReadings(current_ma=40, power_consumed_wh=None)

    def test_known_electrical_types(self) -> None:
        # Sanity-check: every type the switch platform treats as a
        # power-controllable relay is in ELECTRICAL_DEVICE_TYPES.
        for dt in (
            "wall_switch",
            "relay",
            "relay_fibra_base",
            "socket",
            "socket_b",
            "socket_g",
            "socket_type_g_plus",
            "socket_outlet_type_e",
            "socket_outlet_type_f",
        ):
            assert dt in ELECTRICAL_DEVICE_TYPES, dt

    def test_direct_power_device_types_subset(self) -> None:
        # Only Outlet Type E / F report instantaneous power directly;
        # the WallSwitch family derives it from current × voltage.
        assert frozenset({"socket_outlet_type_e", "socket_outlet_type_f"}) == (
            DIRECT_POWER_DEVICE_TYPES
        )
        assert DIRECT_POWER_DEVICE_TYPES <= ELECTRICAL_DEVICE_TYPES

    def test_socket_outlet_type_e_full(self) -> None:
        # Calibrated 2026-05-25 from SaetanSaDiablo's four-load capture
        # (#179). 2 080 W / 230 V load row: power=0x0820=2080 W,
        # current=0x037d=893 raw → ×10 mA = 8930 mA, energy=0x18c2e
        # Wh cumulative, voltage=0xe7=231 V.
        r = parse_device_readings(
            "socket_outlet_type_e",
            {
                DEVICE_KEY_OUTLET_POWER_W: b"\x08\x20",
                DEVICE_KEY_OUTLET_ENERGY_WH: b"\x00\x01\x8c\x2e",
                DEVICE_KEY_OUTLET_CURRENT_10MA: b"\x03\x7d",
                DEVICE_KEY_OUTLET_VOLTAGE_V: b"\x00\xe7",
            },
        )
        assert r == DeviceReadings(
            current_ma=8930,
            power_consumed_wh=101422,
            voltage_v=231,
            power_w=2080,
        )

    def test_socket_outlet_idle_keeps_energy_counter(self) -> None:
        # Off / idle row: power and current zero, voltage and energy
        # still reported. Voltage 0xea = 234 V; energy 0x18c0f Wh.
        r = parse_device_readings(
            "socket_outlet_type_e",
            {
                DEVICE_KEY_OUTLET_POWER_W: b"\x00\x00",
                DEVICE_KEY_OUTLET_ENERGY_WH: b"\x00\x01\x8c\x0f",
                DEVICE_KEY_OUTLET_CURRENT_10MA: b"\x00\x00",
                DEVICE_KEY_OUTLET_VOLTAGE_V: b"\x00\xea",
            },
        )
        assert r == DeviceReadings(
            current_ma=0,
            power_consumed_wh=101391,
            voltage_v=234,
            power_w=0,
        )

    def test_socket_outlet_partial_keeps_existing(self) -> None:
        # STATUS_UPDATE deltas on Outlet only carry the readings that
        # actually changed. A power-only delta must not blank the
        # cached energy / voltage / current values.
        prior = DeviceReadings(
            current_ma=8930, power_consumed_wh=101422, voltage_v=231, power_w=2080
        )
        r = parse_device_readings(
            "socket_outlet_type_e",
            {DEVICE_KEY_OUTLET_POWER_W: b"\x00\x0f"},  # 15 W
            existing=prior,
        )
        assert r == DeviceReadings(
            current_ma=8930, power_consumed_wh=101422, voltage_v=231, power_w=15
        )

    def test_socket_outlet_current_scaled_by_ten(self) -> None:
        # 60 mA at 15 W / 230 V: raw 0x06 × 10 mA scale = 60 mA.
        r = parse_device_readings(
            "socket_outlet_type_f",
            {DEVICE_KEY_OUTLET_CURRENT_10MA: b"\x00\x06"},
        )
        assert r is not None
        assert r.current_ma == 60

    def test_wall_switch_does_not_populate_power_w(self) -> None:
        # WallSwitch family doesn't report instantaneous power — the
        # derived sensor handles that. `power_w` stays None even when
        # the body carries every WallSwitch sub-key.
        r = parse_device_readings(
            "wall_switch",
            {
                DEVICE_KEY_CURRENT_MA: b"\x00\x28",
                DEVICE_KEY_POWER_CONSUMED_WH: b"\x00\x00\x09\x69",
                DEVICE_KEY_VOLTAGE_V: b"\x00\xe6",
            },
        )
        assert r is not None
        assert r.power_w is None


# Values actually OBSERVED on hardware, per family, with where each came from.
# These are evidence that the family reports 0x02 at all — not just that the
# decoder works, which is family-agnostic and covered once below.
_CONFIRMED_HTS_TEMPERATURE_SAMPLES: dict[str, tuple[bytes, float]] = {
    # 0x1b = 27 °C, matching the value the Ajax app showed for the Plus (#229).
    "motion_protect_curtain_outdoor_plus": (b"\x1b", 27.0),
    "motion_protect_curtain_outdoor_base": (b"\x17", 23.0),
    # #269: a reporter's STATUS_BODY capture showed 0x02 on every candidate row
    # with plausible ambient values (0x1d = 29 °C in July).
    "motion_protect_outdoor": (b"\x1d", 29.0),
    # #312/#269: sirens carry their internal temperature on 0x02 — the value the
    # app shows — not the gRPC board temperature, so it matches and updates live.
    "street_siren": (b"\x19", 25.0),
    "home_siren": (b"\x17", 23.0),
    # #375: 0x1f = 31 °C in August for street siren double deck.
    "street_siren_double_deck": (b"\x1f", 31.0),
    # #591: 0x10 = 16 °C outdoors at night.
    "street_siren_fibra": (b"\x10", 16.0),
    # #412: two units captured on the same hub, 0x1d = 29 °C (308CE402) and
    # 0x1e = 30 °C (308CB897), both matching the app. One entry per family —
    # this dict records that the family reports 0x02, and the byte-to-degrees
    # conversion is family-agnostic and covered once below.
    "motion_cam_outdoor_phod": (b"\x1d", 29.0),
    # #704: three Transmitter Jeweller on one hub, 0x04, 0x08 and 0x06, matching
    # the app in late November.
    "transmitter": (b"\x08", 8.0),
}

# Families in the production gate with no recorded byte-level sample. They are
# there by family membership rather than by capture, which is a legitimate basis
# (#375) but a weaker one — listing them here keeps that distinction visible.
# @Taknok confirmed the reading works on real Double Deck hardware (#375); the
# byte value was simply never written down. If anyone captures one, move the
# family up into the dict above.
_INFERRED_HTS_TEMPERATURE_FAMILIES: frozenset[str] = frozenset(
    {
        # Two DualCurtain Outdoor units matched the app at 9 °C. No raw capture.
        "dual_curtain_outdoor",
        "street_siren_double_deck",
        "street_siren_s_double_deck",
        "street_siren_double_deck_fibra",
        "street_siren_plus_g3",
        # #754: the app shows a temperature for it; no captured byte yet.
        "street_siren_s",
        "home_siren_g3",
        "home_siren_s",
        "home_siren_fibra",
    }
)


class TestParseDeviceTemperatureC:
    """HTS sub-key 0x02 → internal temperature for gRPC-temp-less devices (#229)."""

    @pytest.mark.parametrize(
        ("device_type", "raw", "expected"),
        [(dt, raw, exp) for dt, (raw, exp) in sorted(_CONFIRMED_HTS_TEMPERATURE_SAMPLES.items())],
    )
    def test_confirmed_sample_decodes_to_the_observed_value(
        self, device_type: str, raw: bytes, expected: float
    ) -> None:
        assert parse_device_temperature_c(device_type, {DEVICE_KEY_TEMPERATURE_C: raw}) == expected

    def test_every_gated_family_is_either_confirmed_or_declared_inferred(self) -> None:
        """Adding a family to the production gate must not be silent.

        This is the check @Taknok was after in #394: new HTS-sourced families
        should not slip in without the test suite noticing. Parametrising the
        *decoder* over the set cannot do that — past the membership gate,
        `parse_device_temperature_c` is identical for every family, so those
        assertions hold by construction whatever the set contains. Requiring
        each family to be declared as either observed or inferred does fail,
        and forces whoever adds one to say which it is.
        """
        accounted = set(_CONFIRMED_HTS_TEMPERATURE_SAMPLES) | _INFERRED_HTS_TEMPERATURE_FAMILIES
        assert accounted == set(HTS_TEMPERATURE_DEVICE_TYPES), (
            "a family was added to or removed from HTS_TEMPERATURE_DEVICE_TYPES without "
            "recording a captured sample or declaring it inferred"
        )

    def test_subzero_decodes_as_signed_int8(self) -> None:
        # Outdoor detector below freezing: 0xFB = -5 °C, not 251. The decode is
        # family-agnostic, so one family exercises it for all of them.
        assert (
            parse_device_temperature_c(
                "motion_protect_curtain_outdoor_plus", {DEVICE_KEY_TEMPERATURE_C: b"\xfb"}
            )
            == -5.0
        )

    def test_non_gated_type_returns_none(self) -> None:
        # Mini gets temperature over gRPC, so it's intentionally not read here;
        # neither are indoor sensors that already carry it in the light stream.
        assert (
            parse_device_temperature_c(
                "motion_protect_curtain_outdoor_mini", {DEVICE_KEY_TEMPERATURE_C: b"\x1b"}
            )
            is None
        )
        assert (
            parse_device_temperature_c("motion_protect", {DEVICE_KEY_TEMPERATURE_C: b"\x1b"})
            is None
        )

    def test_dual_curtain_outdoor_temperature(self) -> None:
        # Synthetic input for the reading observed on both detectors.
        kv = {DEVICE_KEY_TEMPERATURE_C: b"\x09"}
        assert parse_device_temperature_c("dual_curtain_outdoor", kv) == 9.0
        assert parse_device_temperature_c("dual_curtain_outdoor", {}) is None

    def test_missing_subkey_returns_none(self) -> None:
        assert parse_device_temperature_c("motion_protect_curtain_outdoor_plus", {}) is None

    def test_out_of_range_value_rejected(self) -> None:
        # 0x7f = 127 °C is outside the plausible window → declined, not surfaced.
        assert (
            parse_device_temperature_c(
                "motion_protect_curtain_outdoor_plus", {DEVICE_KEY_TEMPERATURE_C: b"\x7f"}
            )
            is None
        )

    def test_gated_device_types_present(self) -> None:
        for device_type in (
            "motion_protect_curtain_outdoor_plus",
            "motion_protect_curtain_outdoor_base",
            "dual_curtain_outdoor",
            "motion_protect_outdoor",
            "motion_cam_outdoor_phod",
            "street_siren",
            "street_siren_plus_g3",
            "street_siren_double_deck",
            "street_siren_s_double_deck",
            "street_siren_double_deck_fibra",
            "street_siren_fibra",
            "home_siren",
            "home_siren_g3",
            "home_siren_s",
            "home_siren_fibra",
        ):
            assert device_type in HTS_TEMPERATURE_DEVICE_TYPES

        # Mini stays gRPC-only — it carries device_temperature in its HubDevice
        # message and has no confirmed HTS 0x02 sample.
        for device_type in ("motion_protect_curtain_outdoor_mini",):
            assert device_type not in HTS_TEMPERATURE_DEVICE_TYPES

    def test_hts_set_is_subset_of_carry_forward_set(self) -> None:
        # Every HTS-sourced family must also be in the coordinator's
        # carry-forward set, or the merged temperature would be dropped on the
        # next gRPC device snapshot (see the hub_state / const.py comments).
        from custom_components.aegis_ajax.const import (
            HUB_DEVICE_TEMPERATURE_DEVICE_TYPES,
        )

        assert HTS_TEMPERATURE_DEVICE_TYPES <= HUB_DEVICE_TEMPERATURE_DEVICE_TYPES
