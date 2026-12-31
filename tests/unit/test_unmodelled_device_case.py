"""Tests for naming the `HubDevice.device` oneof cases we do not model (#408).

An unmodelled case is dropped into protobuf's unknown-field set, so
`WhichOneof("device")` returns `None` and nothing is logged at any level:
"this family is not in our definitions" and "this device reports nothing"
are indistinguishable. The retained wire field number tells them apart.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

# Wire up the proto search path before any `systems.*` import.
from custom_components.aegis_ajax.api import _proto_path as _proto_path  # noqa: E402, F401
from custom_components.aegis_ajax.api.devices import DevicesApi  # noqa: E402
from custom_components.aegis_ajax.api.devices_parser import (  # noqa: E402
    unmodelled_device_case_numbers,
)
from custom_components.aegis_ajax.binary_sensor import AjaxBinarySensor  # noqa: E402
from custom_components.aegis_ajax.device_handlers import is_tampered  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from google.protobuf.message import Message


def _hub_device_with_case(field_number: int) -> Message:
    """Parse a `HubDevice` off the wire carrying only `field_number` as a
    length-delimited (message) field, exactly as the hub would send a family
    we do not model."""
    from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels.device import hub_device_pb2

    tag = (field_number << 3) | 2  # wire type 2 = length-delimited
    raw = bytearray()
    while tag > 0x7F:
        raw.append((tag & 0x7F) | 0x80)
        tag >>= 7
    raw.append(tag)
    raw.append(0x00)  # zero-length body

    device = hub_device_pb2.HubDevice()
    device.ParseFromString(bytes(raw))
    return device


class TestUnmodelledDeviceCaseNumbers:
    # 81 and 113 are `life_quality` and `roller_shutter_ws`: real families that
    # hub_device.proto deliberately leaves out, because the app ships no
    # definition for the parts they embed. Being unmodelled by decision rather
    # than by accident is what makes them stable fixtures here.
    def test_reports_the_wire_number_of_an_unmodelled_case(self) -> None:
        device = _hub_device_with_case(81)

        assert device.WhichOneof("device") is None, "precondition: case must be unmodelled"
        assert unmodelled_device_case_numbers(device) == [81]

    def test_reports_a_case_number_above_one_byte_of_varint(self) -> None:
        """Numbers past 15 push the tag into a multi-byte varint, and every
        case worth reporting now sits well above that."""
        device = _hub_device_with_case(113)

        assert device.WhichOneof("device") is None
        assert unmodelled_device_case_numbers(device) == [113]

    def test_returns_empty_for_a_modelled_case(self) -> None:
        from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels.device import (
            hub_device_pb2,
            street_siren_pb2,
        )

        device = hub_device_pb2.HubDevice(street_siren=street_siren_pb2.StreetSiren())

        assert device.WhichOneof("device") == "street_siren"
        assert unmodelled_device_case_numbers(device) == []

    def test_returns_empty_for_an_empty_message(self) -> None:
        from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels.device import hub_device_pb2

        assert unmodelled_device_case_numbers(hub_device_pb2.HubDevice()) == []

    # The helper feeds a `_LOGGER.debug()` argument list, which Python
    # evaluates eagerly — so it must swallow every shape surprise rather than
    # take the calling path down with it.
    def test_never_raises_on_a_non_message(self) -> None:
        assert unmodelled_device_case_numbers(None) == []
        assert unmodelled_device_case_numbers(object()) == []
        assert unmodelled_device_case_numbers("not a proto") == []


class TestProbeReportsTheCaseNumber:
    """The number has to reach the log, not just the helper — the whole point
    of #408 is that the existing `case=None` line says nothing actionable."""

    @pytest.mark.asyncio
    async def test_temperature_probe_logs_the_unmodelled_case_number(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        api = DevicesApi(client)

        msg = MagicMock()
        msg.HasField.side_effect = lambda field: field == "success"
        msg.success.WhichOneof.return_value = "snapshot"
        msg.success.snapshot.hub_device = _hub_device_with_case(81)  # life_quality

        async def _aiter(*args: object, **kwargs: object) -> AsyncGenerator[MagicMock]:
            yield msg

        stub_instance = MagicMock()
        stub_instance.execute.return_value = _aiter()
        mock_request_pb2 = MagicMock()
        stub_class = MagicMock(return_value=stub_instance)
        mock_grpc_module = MagicMock(StreamHubDeviceServiceStub=stub_class)

        with (
            patch.dict(
                "sys.modules",
                {
                    "v3.mobilegwsvc.service.stream_hub_device.endpoint_pb2_grpc": mock_grpc_module,
                    "v3.mobilegwsvc.service.stream_hub_device.request_pb2": mock_request_pb2,
                    "v3.mobilegwsvc.service.stream_hub_device": MagicMock(
                        endpoint_pb2_grpc=mock_grpc_module,
                        request_pb2=mock_request_pb2,
                    ),
                },
            ),
            caplog.at_level(logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"),
        ):
            result = await api.get_hub_device_temperature("hub-1", "dev-1")

        assert result is None
        assert "unmodelled_case_numbers=[81]" in caplog.text


def _case_bytes(field_number: int) -> bytes:
    """An empty length-delimited field with this number, as it travels."""
    tag = (field_number << 3) | 2
    raw = bytearray()
    while tag > 0x7F:
        raw.append((tag & 0x7F) | 0x80)
        tag >>= 7
    raw.append(tag)
    raw.append(0x00)
    return bytes(raw)


class TestFamilyOrReadingNewerThanOurDefinitions:
    """#742: detectors showed up as "Unknown" with nothing in the diagnostics to
    tell which family they were. The wire numbers are kept for the diagnostics."""

    # No family or reading uses a number this high.
    NEW = 9001

    @staticmethod
    def _light_device(*, family: int | None = None, reading: int | None = None) -> Message:
        from v3.mobilegwsvc.commonmodels.space.device.light import light_device_pb2

        light = light_device_pb2.LightDevice()
        common = light.hub_device.common_device
        common.profile.id = "AABBCCDD"
        if family is None:
            common.object_type.door_protect.SetInParent()
        else:
            common.object_type.MergeFromString(_case_bytes(family))
        if reading is not None:
            common.profile.statuses.add().MergeFromString(_case_bytes(reading))
        return light

    def test_an_unknown_family_keeps_its_number(self) -> None:
        device = DevicesApi.parse_device(self._light_device(family=self.NEW))

        assert device is not None
        assert device.device_type == "unknown"
        assert device.statuses["object_type_fields"] == [self.NEW]

    def test_the_en54_heat_smoke_detector_is_a_known_family(self) -> None:
        # The number JPromi's 26 "Unknown" detectors carried in #742.
        device = DevicesApi.parse_device(self._light_device(family=256))

        assert device is not None
        assert device.device_type == "en54_hs"
        assert "object_type_fields" not in device.statuses

    @pytest.mark.parametrize(("reading", "in_alarm"), [(20, True), (None, None)])
    def test_an_en54_fire_alarm_is_read_from_a_full_device_read(
        self, reading: int | None, in_alarm: bool | None
    ) -> None:
        # #742: 20 is `fire_alarm_fp`. A restart or a new read during an alarm
        # must show it, and a read without it must clear it.
        device = DevicesApi.parse_device(self._light_device(family=256, reading=reading))

        assert device is not None
        assert device.statuses.get("fire_alarm_fp") is in_alarm

    @pytest.mark.parametrize("reading", [20, None])
    def test_a_manual_call_point_press_turns_its_fire_alarm_on(self, reading: int | None) -> None:
        # #760: 155 is the red call point; a press raises `fire_alarm_fp` (20).
        device = DevicesApi.parse_device(self._light_device(family=155, reading=reading))

        assert device is not None
        assert device.device_type == "switch_base_mcp_fire"
        coordinator = MagicMock(devices={device.id: device})
        sensor = AjaxBinarySensor(
            coordinator=coordinator, device_id=device.id, status_key="fire_alarm_fp"
        )
        assert sensor.is_on is (reading is not None)

    @pytest.mark.parametrize("family", [155, 256])
    def test_a_full_device_read_keeps_an_en54_tamper(self, family: int) -> None:
        # #766: 79 is `en54_fault`. A read that dropped it would clear the tamper
        # of a device still off its plate; one without it must clear it.
        off_plate = DevicesApi.parse_device(self._light_device(family=family, reading=79))
        back = DevicesApi.parse_device(self._light_device(family=family))

        assert off_plate is not None
        assert back is not None
        for device, tampered in ((off_plate, True), (back, False)):
            assert (
                is_tampered(replace(device, statuses={**device.statuses, "hts_case_tamper": True}))
                is tampered
            )

    def test_an_unknown_reading_keeps_its_number(self) -> None:
        device = DevicesApi.parse_device(self._light_device(reading=self.NEW))

        assert device is not None
        assert device.device_type == "door_protect"
        assert device.statuses["unmodelled_status_fields"] == [self.NEW]

    def test_a_device_known_in_full_carries_neither_key(self) -> None:
        device = DevicesApi.parse_device(self._light_device())

        assert device is not None
        assert "object_type_fields" not in device.statuses
        assert "unmodelled_status_fields" not in device.statuses
