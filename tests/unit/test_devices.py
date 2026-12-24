"""Tests for devices API."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

import grpc
import pytest
from v3.mobilegwsvc.service.stream_light_devices import endpoint_pb2_grpc, response_pb2

from custom_components.aegis_ajax.api.client import AjaxGrpcClient
from custom_components.aegis_ajax.api.devices import (
    DevicesApi,
    _decode_proto_wire_shape,
    _encode_string_field,
    _encode_varint_field,
    _redact_proto_bytes_to_hex,
)
from custom_components.aegis_ajax.api.models import Device, DeviceCommand
from custom_components.aegis_ajax.const import DeviceState


def _make_light_device_mock(device_id: str = "dev-1") -> MagicMock:
    mock_light_device = MagicMock()
    mock_light_device.WhichOneof.return_value = "hub_device"
    mock_light_device.hub_device.common_device.profile.id = device_id
    mock_light_device.hub_device.common_device.profile.name = "Sensor"
    mock_light_device.hub_device.common_device.profile.room_id = ""
    mock_light_device.hub_device.common_device.profile.group_id = ""
    mock_light_device.hub_device.common_device.profile.malfunctions = 0
    mock_light_device.hub_device.common_device.profile.bypassed = False
    mock_light_device.hub_device.common_device.profile.states = []
    mock_light_device.hub_device.common_device.profile.statuses = []
    mock_light_device.hub_device.common_device.hub_id = "hub-1"
    mock_light_device.hub_device.common_device.object_type.WhichOneof.return_value = "door_protect"
    return mock_light_device


class TestParseDevice:
    def test_parse_hub_device(self) -> None:
        proto_device = MagicMock()
        proto_device.hub_device.common_device.profile.id = "dev-1"
        proto_device.hub_device.common_device.profile.name = "Front Door"
        proto_device.hub_device.common_device.profile.room_id = "room-1"
        proto_device.hub_device.common_device.profile.group_id = ""
        proto_device.hub_device.common_device.profile.malfunctions = 0
        proto_device.hub_device.common_device.profile.bypassed = False
        proto_device.hub_device.common_device.profile.device_marketing_id = "DoorProtect"
        proto_device.hub_device.common_device.profile.states = []
        proto_device.hub_device.common_device.profile.statuses = []
        proto_device.hub_device.common_device.hub_id = "hub-1"
        proto_device.hub_device.common_device.object_type.WhichOneof.return_value = "door_protect"
        proto_device.WhichOneof.return_value = "hub_device"

        device = DevicesApi.parse_device(proto_device)
        assert isinstance(device, Device)
        assert device.id == "dev-1"
        assert device.name == "Front Door"
        assert device.hub_id == "hub-1"
        assert device.device_type == "door_protect"
        assert device.room_id == "room-1"
        assert device.state == DeviceState.ONLINE

    def test_parse_offline_device(self) -> None:
        proto_device = MagicMock()
        proto_device.hub_device.common_device.profile.id = "dev-2"
        proto_device.hub_device.common_device.profile.name = "Motion"
        proto_device.hub_device.common_device.profile.room_id = ""
        proto_device.hub_device.common_device.profile.group_id = ""
        proto_device.hub_device.common_device.profile.malfunctions = 0
        proto_device.hub_device.common_device.profile.bypassed = False
        proto_device.hub_device.common_device.profile.device_marketing_id = "MotionProtect"
        proto_device.hub_device.common_device.profile.states = [9]  # OFFLINE
        proto_device.hub_device.common_device.profile.statuses = []
        proto_device.hub_device.common_device.hub_id = "hub-1"
        proto_device.hub_device.common_device.object_type.WhichOneof.return_value = "motion_protect"
        proto_device.WhichOneof.return_value = "hub_device"

        device = DevicesApi.parse_device(proto_device)
        assert device is not None
        assert device.state == DeviceState.OFFLINE

    def test_parse_unsupported_oneof_returns_none(self) -> None:
        # `smart_lock` (the auxiliary smart-lock variant) and an unset
        # oneof fall through to None — `hub_device`, `video_edge_channel`
        # and (since #425) `video_edge` are the mapped cases.
        proto_device = MagicMock()
        proto_device.WhichOneof.return_value = "smart_lock"
        assert DevicesApi.parse_device(proto_device) is None

    def test_parse_unsupported_oneof_tiny_proto_logs_raw_hex(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Tiny protos (≤16 bytes total) bypass redaction so 3-char protocol
        codes come through (#179 follow-up).

        The original probe in beta.6 redacted any printable-ASCII run ≥3
        chars, which hid exactly the 3-char strings needed to tell whether
        the unsupported LightDevice events encoded state codes or just a
        reference. A 7-byte proto has no room for a user-set name / room /
        email anyway, so raw hex is privacy-safe at this size — and that
        threshold is what eventually answered #383.

        Uses **field 6**, not the field 5 this originally probed: field 5 is
        now identified as the space's access-card count and is recognised
        before this path, so a field-5 payload no longer reaches the probe.
        See `TestAccessCardsCountRecord`.
        """
        import logging as _logging  # noqa: PLC0415

        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_pb2,
        )

        # 7-byte proto in the same shape as a real capture: field=6
        # length-delimited (5 bytes) → field=2 length-delimited (3 ASCII
        # bytes 'O', 'F', 'F').
        unknown_field = bytes([0x32, 0x05, 0x12, 0x03, 0x4F, 0x46, 0x46])
        proto_device = light_device_pb2.LightDevice()
        proto_device.MergeFromString(unknown_field)
        assert proto_device.WhichOneof("device") is None

        with caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"):
            DevicesApi.parse_device(proto_device)

        bytes_line = next(record.message for record in caplog.records if "bytes:" in record.message)
        # Full raw hex must be visible — no `<text:Nb>` masking on a tiny
        # protocol-state envelope.
        assert "32051203" in bytes_line
        assert "4f4646" in bytes_line  # 'OFF' in ASCII bytes
        assert "<text:" not in bytes_line

    def test_parse_unsupported_oneof_with_unknown_field_logs_probe(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When `device_kind is None` and the proto has unknown-field bytes
        (a NEW oneof case the cloud emits but our `.proto` doesn't know),
        a DEBUG probe surfaces the wire-shape AND a PII-redacted hex dump
        so the new field number can be identified from a single capture.

        Hypothesis behind #179 (SaetanSaDiablo's Outlet Type E): the cloud
        is pushing live readings via a NEW `LightDevice.device` oneof
        case at e.g. field 5+, which protobuf silently drops because we
        only have fields 1-4 in the compiled proto. The probe stays at
        DEBUG so a default-level install pays nothing.
        """
        import logging as _logging  # noqa: PLC0415

        # A real LightDevice with a synthetic field-5 bytes payload that
        # carries the user's device name in ASCII to verify the redaction
        # path. Built via raw wire-format encoding so the proto class
        # doesn't need to know about field 5.
        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_pb2,
        )

        device_name = b"Living Room Outlet"
        # Tag for field=5, wire_type=2 (length-delimited) is (5<<3)|2 = 42 = 0x2A
        # Followed by varint length and the bytes.
        unknown_field = bytes([0x2A, len(device_name), *device_name])
        proto_device = light_device_pb2.LightDevice()
        proto_device.MergeFromString(unknown_field)
        # Confirm WhichOneof returns None even though raw bytes were merged.
        assert proto_device.WhichOneof("device") is None

        with caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"):
            result = DevicesApi.parse_device(proto_device)

        assert result is None
        # Wire-shape line names the new field number with no contents.
        assert any(
            "wire-shape" in record.message and "f5=bytes" in record.message
            for record in caplog.records
        )
        # Bytes line includes the redaction marker — the device name
        # MUST NOT appear in cleartext, only the length stays visible.
        bytes_line = next(record.message for record in caplog.records if "bytes:" in record.message)
        assert "Living Room Outlet" not in bytes_line
        assert f"<text:{len(device_name)}b>" in bytes_line

    def test_handle_update_unknown_status_oneof_logs_probe(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When `LightDeviceStatus.WhichOneof("status") is None` (the cloud
        emitted a status oneof case our compiled `.proto` doesn't know),
        a DEBUG probe surfaces device_id + wire-shape + bytes (#179
        follow-up). Same shape as the LightDevice-level probe added in
        beta.6, one level deeper — the suspect channel for the Outlet
        Type E live readings that doesn't ride any current `status.*`
        case (gsm_status, signal_strength, sim_status, etc.) we handle.
        """
        import logging as _logging  # noqa: PLC0415

        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_status_pb2,
        )
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        # Synthetic LightDeviceStatus carrying an unknown oneof case at
        # field=200 — well beyond the highest known field (95) and far
        # from any reserved range — with a 4-byte payload, mirroring
        # the small-envelope shape seen in the actual #179 capture.
        # Varint tag for (200<<3)|2 = 1602 encodes as 0xC2 0x0C; then
        # length 0x04; then the 4 payload bytes.
        unknown_status_bytes = bytes([0xC2, 0x0C, 0x04, 0xDE, 0xAD, 0xBE, 0xEF])
        unknown_status = light_device_status_pb2.LightDeviceStatus()
        unknown_status.MergeFromString(unknown_status_bytes)
        assert unknown_status.WhichOneof("status") is None

        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.device_id.hub_light_device_id.device_id = "30427616"
        update.status_update.status.CopyFrom(unknown_status)
        update.status_update.update_type = 2  # UPDATE

        api = DevicesApi(MagicMock())

        with caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"):
            api._handle_update(
                update,
                on_devices_snapshot=lambda _: None,
                on_status_update=lambda _d, _s, _p: None,
            )

        # The probe line names the device id, the field number, and the
        # bytes so a single capture identifies the new status oneof case.
        probe_lines = [
            r.message for r in caplog.records if "Unsupported LightDeviceStatus" in r.message
        ]
        assert len(probe_lines) == 1
        assert "30427616" in probe_lines[0]
        assert "deadbeef" in probe_lines[0]

    def test_handle_update_lock_control_status_v99(self) -> None:
        """Field-99 `lock_control_status` (#206) over the live stream maps to
        the `smart_lock_state` value the lock entity reads, using the real
        captured wire bytes from a Yale LockBridge."""
        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_status_pb2,
        )
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        status = light_device_status_pb2.LightDeviceStatus.FromString(bytes.fromhex("9a06020802"))
        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.device_id.hub_light_device_id.device_id = "31524B92"
        update.status_update.status.CopyFrom(status)
        update.status_update.update_type = 2  # UPDATE

        captured: dict[str, Any] = {}

        def _on_status(device_id: str, status_name: str, payload: dict[str, Any]) -> None:
            captured.update(device_id=device_id, status_name=status_name, payload=payload)

        api = DevicesApi(MagicMock())
        api._handle_update(update, on_devices_snapshot=lambda _: None, on_status_update=_on_status)

        assert captured["status_name"] == "lock_control_status"
        assert captured["payload"]["value"] == "unlocked"

    def test_handle_update_battery_forwards_level_and_alert_state(self) -> None:
        """#506: a `battery` delta must carry the reading, not collapse to `True`.

        Every other structured status has a parsing branch; battery had none,
        so it fell through to the generic `else` in the coordinator
        (`statuses["battery"] = True`) while the structured `device.battery`
        was carried over untouched. With a healthy stream the device snapshot
        is never re-fetched, so the stale level survived until a restart —
        HA showed 30% while Ajax showed 20% + BATTERY_STATE_ALERT.
        """
        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_status_pb2,
        )
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        lds = light_device_status_pb2.LightDeviceStatus
        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.device_id.hub_light_device_id.device_id = "3000AC9E"
        update.status_update.status.CopyFrom(
            lds(battery=lds.Battery(charge_level_percentage=20, battery_state=2))
        )
        update.status_update.update_type = 2  # UPDATE

        captured: dict[str, Any] = {}

        def _on_status(device_id: str, status_name: str, payload: dict[str, Any]) -> None:
            captured.update(device_id=device_id, status_name=status_name, payload=payload)

        api = DevicesApi(MagicMock())
        api._handle_update(update, on_devices_snapshot=lambda _: None, on_status_update=_on_status)

        assert captured["status_name"] == "battery"
        assert captured["payload"]["battery"] == {"level": 20, "is_low": True}

    def test_handle_update_battery_ok_state_is_not_low(self) -> None:
        """`is_low` follows the same rule as the snapshot parser: states
        0 (UNSPECIFIED) and 1 (OK) are not an alert. Pinned so the two
        readers of the same wire value can never drift apart."""
        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_status_pb2,
        )
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        lds = light_device_status_pb2.LightDeviceStatus
        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.device_id.hub_light_device_id.device_id = "3000AC9E"
        update.status_update.status.CopyFrom(
            lds(battery=lds.Battery(charge_level_percentage=97, battery_state=1))
        )
        update.status_update.update_type = 2

        captured: dict[str, Any] = {}

        def _on_status(device_id: str, status_name: str, payload: dict[str, Any]) -> None:
            captured.update(payload=payload)

        api = DevicesApi(MagicMock())
        api._handle_update(update, on_devices_snapshot=lambda _: None, on_status_update=_on_status)

        assert captured["payload"]["battery"] == {"level": 97, "is_low": False}

    def test_handle_update_battery_empty_submessage_carries_nothing(self) -> None:
        """`charge_level_percentage` is a plain proto3 `uint32`, so an unset
        field is indistinguishable from a real 0. If the hub ever sends a
        `battery` delta as a bare "something changed" ping, reading it
        literally would publish 0% on a healthy device — a worse regression
        than the stale reading this branch exists to fix. Carry nothing
        instead, and let the coordinator keep what it knows.
        """
        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_status_pb2,
        )
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        lds = light_device_status_pb2.LightDeviceStatus
        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.device_id.hub_light_device_id.device_id = "3000AC9E"
        update.status_update.status.CopyFrom(lds(battery=lds.Battery()))
        update.status_update.update_type = 2

        captured: dict[str, Any] = {}

        def _on_status(device_id: str, status_name: str, payload: dict[str, Any]) -> None:
            captured.update(status_name=status_name, payload=payload)

        api = DevicesApi(MagicMock())
        api._handle_update(update, on_devices_snapshot=lambda _: None, on_status_update=_on_status)

        assert captured["status_name"] == "battery"
        assert "battery" not in captured["payload"]

    def test_handle_update_battery_state_only_carries_no_level(self) -> None:
        """A delta that raises the alert without restating the level must
        carry the alert alone — inventing `level: 0` alongside it would blank
        the sensor at the exact moment the battery matters most."""
        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_status_pb2,
        )
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        lds = light_device_status_pb2.LightDeviceStatus
        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.device_id.hub_light_device_id.device_id = "3000AC9E"
        update.status_update.status.CopyFrom(
            lds(battery=lds.Battery(battery_state=4))  # ALERT, no level
        )
        update.status_update.update_type = 2

        captured: dict[str, Any] = {}

        def _on_status(device_id: str, status_name: str, payload: dict[str, Any]) -> None:
            captured.update(payload=payload)

        api = DevicesApi(MagicMock())
        api._handle_update(update, on_devices_snapshot=lambda _: None, on_status_update=_on_status)

        assert captured["payload"]["battery"] == {"is_low": True}

    def test_handle_update_snapshot_remove_routes_to_on_device_removed(self) -> None:
        """A `snapshot_update` with `update_type=REMOVE` is a device deletion
        (#422), not a refresh. The residual record must NOT be merged back —
        it arrives stripped server-side, and merging it is what wiped device
        names into "Unnamed device" — and the removal handler gets the id.
        """
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.device_id.hub_light_device_id.device_id = "30427616"
        update.snapshot_update.update_type = 3  # UPDATE_TYPE_REMOVE
        # `light_device` deliberately left unset — the tombstone shape.

        snapshots: list[list[Any]] = []
        removed: list[str] = []

        api = DevicesApi(MagicMock())
        api._handle_update(
            update,
            on_devices_snapshot=lambda devices, **_kw: snapshots.append(devices),
            on_status_update=lambda _d, _s, _p: None,
            on_device_removed=removed.append,
        )

        assert removed == ["30427616"]
        assert snapshots == []

    def test_handle_update_snapshot_remove_falls_back_to_record_id(self) -> None:
        """A REMOVE whose envelope `device_id` is empty still resolves the
        device through the residual record's own id."""
        update = MagicMock()
        update.WhichOneof.return_value = "snapshot_update"
        update.device_id.hub_light_device_id.device_id = ""
        update.snapshot_update.update_type = 3  # UPDATE_TYPE_REMOVE
        update.snapshot_update.light_device = _make_light_device_mock("dev-55")

        removed: list[str] = []
        api = DevicesApi(MagicMock())
        api._handle_update(
            update,
            on_devices_snapshot=lambda _devices, **_kw: pytest.fail("REMOVE must not merge"),
            on_status_update=lambda _d, _s, _p: None,
            on_device_removed=removed.append,
        )

        assert removed == ["dev-55"]

    def test_handle_update_snapshot_remove_without_any_id_is_dropped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No envelope id and an unparseable residual record: the update is
        dropped without merging, leaving a DEBUG trace."""
        import logging as _logging  # noqa: PLC0415

        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        update = response_pb2.StreamLightDevicesResponse.Success.Update()
        update.snapshot_update.update_type = 3  # oneof selected, all else unset

        calls: list[Any] = []
        api = DevicesApi(MagicMock())
        with caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"):
            api._handle_update(
                update,
                on_devices_snapshot=lambda devices, **_kw: calls.append(devices),
                on_status_update=lambda _d, _s, _p: None,
                on_device_removed=calls.append,
            )

        assert calls == []
        assert any("REMOVE" in record.message for record in caplog.records)

    def test_handle_update_snapshot_add_and_update_still_merge(self) -> None:
        """`update_type` ADD/UPDATE keeps today's merge path untouched."""
        for update_type in (1, 2):
            self._assert_snapshot_update_merges(update_type)

    def _assert_snapshot_update_merges(self, update_type: int) -> None:
        update = MagicMock()
        update.WhichOneof.return_value = "snapshot_update"
        update.snapshot_update.update_type = update_type
        update.snapshot_update.light_device = _make_light_device_mock("dev-77")

        snapshots: list[list[Any]] = []
        api = DevicesApi(MagicMock())
        api._handle_update(
            update,
            on_devices_snapshot=lambda devices, **_kw: snapshots.append(devices),
            on_status_update=lambda _d, _s, _p: None,
            on_device_removed=lambda _id: pytest.fail("ADD/UPDATE must not remove"),
        )

        assert len(snapshots) == 1, f"update_type={update_type}"
        assert snapshots[0][0].id == "dev-77"

    def test_parse_unsupported_oneof_with_empty_proto_logs_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An empty `LightDevice` (oneof unset, no unknown fields either)
        skips the byte probe — there's nothing to surface and we don't
        want to clutter DEBUG with `<empty>` lines for genuine heartbeats.
        """
        import logging as _logging  # noqa: PLC0415

        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_pb2,
        )

        proto_device = light_device_pb2.LightDevice()
        with caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"):
            result = DevicesApi.parse_device(proto_device)

        assert result is None
        # The "Skipping unsupported" line is always emitted; the byte
        # probe lines are not, because the serialized form is empty.
        assert any("Skipping unsupported device type" in r.message for r in caplog.records)
        assert not any("wire-shape" in r.message for r in caplog.records)
        assert not any("bytes:" in r.message for r in caplog.records)


class TestAccessCardsCountRecord:
    """The 5th `LightDevice` oneof case is the space's access-card count (#383).

    It is not a device and must not be reported as an unrecognised one: the
    stream carries exactly one per full device-list fetch, on every install.
    Both byte strings below are real captures, unmodified.
    """

    # @wip3out3r's hub: f5={f2:"5_0"} — no count field at all, i.e. 0 cards,
    # which matches his inventory (no keypad, no access cards).
    NO_CARDS = bytes.fromhex("2a051203355f30")
    # bvis-home: f5={f1:6, f2:"5_0"} — six access cards on that account.
    SIX_CARDS = bytes.fromhex("2a0708061203355f30")

    def _parse(self, raw: bytes, caplog: pytest.LogCaptureFixture) -> Device | None:
        import logging as _logging  # noqa: PLC0415

        from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
            light_device_pb2,
        )

        # Field 5 is absent from our compiled proto, so it lands in unknown
        # fields — exactly as it does live.
        proto_device = light_device_pb2.LightDevice.FromString(raw)
        with caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"):
            return DevicesApi.parse_device(proto_device)

    def test_zero_cards_is_recognised_and_not_called_unsupported(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert self._parse(self.NO_CARDS, caplog) is None
        assert "access-card count" in caplog.text
        assert "count=0" in caplog.text
        assert "Unsupported LightDevice" not in caplog.text
        assert "Skipping unsupported device type" not in caplog.text

    def test_the_count_is_reported(self, caplog: pytest.LogCaptureFixture) -> None:
        assert self._parse(self.SIX_CARDS, caplog) is None
        assert "count=6" in caplog.text
        assert "Unsupported LightDevice" not in caplog.text

    def test_a_genuinely_unknown_case_still_hits_the_probe(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Field 6 — a real new oneof case would look like this, and must keep
        # surfacing its shape and bytes.
        assert self._parse(bytes.fromhex("32020801"), caplog) is None
        assert "Unsupported LightDevice" in caplog.text
        assert "f6=bytes(2)" in caplog.text

    def test_field_5_with_an_unexpected_member_falls_through_to_the_probe(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # f5={f3:1} — same field number, different contents. Recognising it as
        # the access-card count would hide a change in the record, so the probe
        # must still fire.
        assert self._parse(bytes.fromhex("2a021801"), caplog) is None
        assert "Unsupported LightDevice" in caplog.text
        assert "access-card count" not in caplog.text

    def test_field_5_alongside_another_field_falls_through_to_the_probe(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The recogniser requires field 5 to be the *only* top-level field, so
        # a record that merely includes it is not mistaken for the count.
        # `+ 3001` appends a field 6 varint.
        assert self._parse(self.NO_CARDS + bytes.fromhex("3001"), caplog) is None
        assert "Unsupported LightDevice" in caplog.text
        assert "access-card count" not in caplog.text


class TestDecodeProtoWireShape:
    """Structural decoder used by the `parse_device` probe (#179)."""

    def test_single_length_delimited_field(self) -> None:
        # field=5, wire_type=2 (length-delimited), 4-byte payload.
        # Tag byte = (5<<3)|2 = 0x2A.
        assert _decode_proto_wire_shape(bytes([0x2A, 0x04, 0xDE, 0xAD, 0xBE, 0xEF])) == (
            "f5=bytes(4)"
        )

    def test_varint_field(self) -> None:
        # field=1, wire_type=0 (varint), value=42 (single byte).
        assert _decode_proto_wire_shape(bytes([0x08, 0x2A])) == "f1=varint"

    def test_i32_field(self) -> None:
        # field=2, wire_type=5 (i32), 4 bytes payload.
        assert _decode_proto_wire_shape(bytes([0x15, 0x00, 0x00, 0x00, 0x00])) == "f2=i32"

    def test_i64_field(self) -> None:
        # field=3, wire_type=1 (i64), 8 bytes payload.
        assert _decode_proto_wire_shape(bytes([0x19] + [0x00] * 8)) == "f3=i64"

    def test_multiple_fields(self) -> None:
        # field=1 varint=1, then field=5 length-delimited 2-byte payload.
        # Used to discriminate a known-oneof message (e.g. hub_device=1)
        # from a brand-new oneof case (field=5+) appearing alongside it.
        encoded = bytes([0x08, 0x01, 0x2A, 0x02, 0xAA, 0xBB])
        assert _decode_proto_wire_shape(encoded) == "f1=varint,f5=bytes(2)"

    def test_truncated_input_does_not_raise(self) -> None:
        # Truncation in the middle of a varint length must surface as a
        # marker rather than blowing up the DEBUG log line.
        # 0x2A = tag (field=5, wire=2); next varint length missing.
        assert "truncated" in _decode_proto_wire_shape(bytes([0x2A])).lower()

    def test_empty_input(self) -> None:
        assert _decode_proto_wire_shape(b"") == "<empty>"


class TestRedactProtoBytesToHex:
    """ASCII-aware hex renderer used by the `parse_device` probe (#179)."""

    def test_short_ascii_run_stays_hex(self) -> None:
        # 2-byte ASCII ("AB") is below the redaction threshold (3) and
        # comes through as hex — the 3-byte threshold mirrors the HTS
        # probe so incidental ASCII bytes (a single 0x41 inside a numeric
        # field) don't get masked.
        assert _redact_proto_bytes_to_hex(b"\x01AB\x00") == "014142" + "00"

    def test_long_ascii_run_is_masked_with_length(self) -> None:
        # A device-name field "Living Room Outlet" (18 chars printable
        # ASCII) is replaced by a length-preserving marker. The byte
        # offset of the surrounding bytes (here: an empty surround) stays
        # readable so the redaction doesn't break structural analysis.
        assert _redact_proto_bytes_to_hex(b"Living Room Outlet") == "<text:18b>"

    def test_mixed_binary_and_ascii(self) -> None:
        # 4-byte numeric prefix (one printable byte, three non-printable)
        # + protobuf string header (`\n` + length) + 5-byte ASCII tail.
        # The numeric prefix stays hex, the ASCII tail gets redacted.
        data = b"\xde\xad\xbe\xef\n\x05Hello"
        result = _redact_proto_bytes_to_hex(data)
        assert "<text:5b>" in result
        assert "deadbeef" in result
        assert "Hello" not in result

    def test_all_non_printable(self) -> None:
        assert _redact_proto_bytes_to_hex(bytes([0x00, 0x01, 0xFF])) == "0001ff"

    def test_empty(self) -> None:
        assert _redact_proto_bytes_to_hex(b"") == ""

    def test_a_non_ascii_name_is_masked(self) -> None:
        raw = "Кухня".encode()
        assert _redact_proto_bytes_to_hex(b"\x0a" + raw + b"\x00") == f"0a<text:{len(raw)}b>00"

    def test_parse_video_edge_channel_doorbell(self) -> None:
        # @Permudious in #119: MotionCam Video Doorbell arrives as a
        # `video_edge_channel` LightDevice oneof case, not `hub_device`,
        # so it was being skipped entirely. The fix parses the channel
        # and emits a `video_edge_doorbell` device_type so the existing
        # `_DEVICE_TYPE_SENSORS` map surfaces motion + tamper entities
        # and HA renders a device card.
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        about_type_doorbell = 5  # About.Type.DOORBELL
        light_device = light_device_pb2.LightDevice(
            video_edge_channel=light_video_edge_pb2.LightVideoEdgeChannel(
                profile=light_device_profile_pb2.LightDeviceProfile(
                    id="cam-front-door",
                    name="Front Door Doorbell",
                ),
                video_edge_channel_properties=(
                    light_video_edge_pb2.LightVideoEdgeChannel.VideoEdgeChannelProperties(
                        video_edge_type=about_type_doorbell,
                    )
                ),
            )
        )

        device = DevicesApi.parse_device(light_device)
        assert device is not None
        assert device.id == "cam-front-door"
        assert device.name == "Front Door Doorbell"
        assert device.device_type == "video_edge_doorbell"
        assert device.state == DeviceState.ONLINE

    def test_parse_video_edge_channel_indoor_camera(self) -> None:
        # INDOOR=6 is the indoor variant of the MotionCam Video family;
        # parser shouldn't pretend it's a doorbell.
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        light_device = light_device_pb2.LightDevice(
            video_edge_channel=light_video_edge_pb2.LightVideoEdgeChannel(
                profile=light_device_profile_pb2.LightDeviceProfile(
                    id="cam-living",
                    name="Living Room",
                ),
                video_edge_channel_properties=(
                    light_video_edge_pb2.LightVideoEdgeChannel.VideoEdgeChannelProperties(
                        video_edge_type=6,  # INDOOR
                    )
                ),
            )
        )

        device = DevicesApi.parse_device(light_device)
        assert device is not None
        assert device.device_type == "video_edge_indoor"

    # --- #425: the recorder/bridge box itself rides the `video_edge` oneof ---

    def test_parse_video_edge_box_nvr(self) -> None:
        """@pvangorp in #425: with a Hub + NVR the recorder's own row arrives
        as the `video_edge` LightDevice oneof case — distinct from the
        `video_edge_channel` rows of its cameras — and was skipped as
        'unsupported', so the NVR never appeared as a device."""
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        about_type_nvr_h_ac = 7  # About.Type.NVR_H_AC (#290's recorder)
        light_device = light_device_pb2.LightDevice(
            video_edge=light_video_edge_pb2.LightVideoEdge(
                profile=light_device_profile_pb2.LightDeviceProfile(
                    id="310B121D",
                    name="NVR",
                ),
                video_edge_properties=light_video_edge_pb2.LightVideoEdge.VideoEdgeProperties(
                    video_edge_type=about_type_nvr_h_ac,
                ),
                spread_properties=[
                    light_video_edge_pb2.LightVideoEdge.SpreadProperties(
                        channels=light_video_edge_pb2.LightVideoEdge.SpreadProperties.Channels(
                            total_count=8,
                            online_count=6,
                        ),
                    )
                ],
            )
        )

        device = DevicesApi.parse_device(light_device)
        assert device is not None
        assert device.id == "310B121D"
        assert device.name == "NVR"
        assert device.device_type == "video_edge_nvr"
        assert device.state == DeviceState.ONLINE
        assert device.statuses["channels_total"] == 8
        assert device.statuses["channels_online"] == 6
        # Provenance marker: this is the box, not an NVR-republished channel,
        # so the #290 dedupe must never eat it.
        assert device.statuses["video_edge_box"] is True

    def test_parse_video_edge_box_without_properties_is_unknown(self) -> None:
        """A box row without `video_edge_properties` still surfaces — the
        oneof case itself is the identity; only the sub-type is unknown."""
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        light_device = light_device_pb2.LightDevice(
            video_edge=light_video_edge_pb2.LightVideoEdge(
                profile=light_device_profile_pb2.LightDeviceProfile(id="ve-1", name="Bridge"),
            )
        )

        device = DevicesApi.parse_device(light_device)
        assert device is not None
        assert device.device_type == "video_edge_unknown"

    def test_parse_video_edge_box_without_profile_is_skipped(self) -> None:
        from v3.mobilegwsvc.commonmodels.space.device.light import light_device_pb2
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        light_device = light_device_pb2.LightDevice(
            video_edge=light_video_edge_pb2.LightVideoEdge()
        )

        assert DevicesApi.parse_device(light_device) is None

    def test_parse_video_edge_channel_unknown_type(self, caplog: pytest.LogCaptureFixture) -> None:
        # `About.Type` is open-ended; new firmwares can introduce
        # values we don't know yet. Emit a generic `video_edge_unknown`
        # so the device still surfaces as a HA card with at least the
        # device-agnostic sensors (battery, signal_strength). Beats
        # silently dropping the device. The raw enum value is kept in
        # `statuses` (and surfaced via diagnostics) and a WARNING names
        # it, so a reporter's default-level log already identifies the
        # missing mapping without a debug-log round-trip (#290).
        import logging

        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        light_device = light_device_pb2.LightDevice(
            video_edge_channel=light_video_edge_pb2.LightVideoEdgeChannel(
                profile=light_device_profile_pb2.LightDeviceProfile(
                    id="cam-mystery", name="Mystery"
                ),
                video_edge_channel_properties=(
                    light_video_edge_pb2.LightVideoEdgeChannel.VideoEdgeChannelProperties(
                        video_edge_type=999,
                    )
                ),
            )
        )

        with caplog.at_level(logging.WARNING):
            device = DevicesApi.parse_device(light_device)
        assert device is not None
        assert device.device_type == "video_edge_unknown"
        assert device.statuses["video_edge_type"] == 999
        warning = next(
            (r for r in caplog.records if r.levelno == logging.WARNING and "999" in r.message),
            None,
        )
        assert warning is not None
        assert "cam-mystery" in warning.message

    def test_parse_video_edge_channel_nvr_types_collapse(self) -> None:
        # #290: an NVR HAC re-publishes bridged cameras as channels typed
        # with the NVR's own `About.Type` variant (NVR=1, NVR_H_AC=7,
        # NVR_H_DC=8, NVR_H_2D_*=9..16). None of those were in
        # `_VIDEO_EDGE_TYPE_MAP`, so every one fell through to
        # `video_edge_unknown` — despite the map's comment promising they
        # collapse to `video_edge_nvr`. Make the comment true.
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        for type_value in (1, 7, 8, 9, 11, 12, 13, 15, 16):
            light_device = light_device_pb2.LightDevice(
                video_edge_channel=light_video_edge_pb2.LightVideoEdgeChannel(
                    profile=light_device_profile_pb2.LightDeviceProfile(
                        id="nvr-ch", name="NVR Channel"
                    ),
                    video_edge_channel_properties=(
                        light_video_edge_pb2.LightVideoEdgeChannel.VideoEdgeChannelProperties(
                            video_edge_type=type_value,
                        )
                    ),
                )
            )

            device = DevicesApi.parse_device(light_device)
            assert device is not None
            assert device.device_type == "video_edge_nvr", f"type {type_value}"
            assert device.statuses["video_edge_type"] == type_value

    def test_parse_video_edge_channel_records_source_aliases(self) -> None:
        # #282/#290: `source_aliases` says HOW a channel is reachable —
        # `primary` (the camera itself), `nvr` (bridged through a
        # recorder), `cloud_archive`. Recording kind + ids in `statuses`
        # (dumped via diagnostics) is what lets us link a duplicated
        # doorbell card to the NVR channel re-publishing it, without a
        # debug capture.
        from systems.ajax.api.mobile.v2.common.video.videoedge.channel import (
            channel_pb2,
        )
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        light_device = light_device_pb2.LightDevice(
            video_edge_channel=light_video_edge_pb2.LightVideoEdgeChannel(
                profile=light_device_profile_pb2.LightDeviceProfile(
                    id="cam-front-door", name="Front Door Doorbell"
                ),
                video_edge_channel_properties=(
                    light_video_edge_pb2.LightVideoEdgeChannel.VideoEdgeChannelProperties(
                        video_edge_type=5,  # DOORBELL
                        source_aliases=channel_pb2.SourceAliases(
                            sources=[
                                channel_pb2.VideoSource(
                                    primary_source=channel_pb2.PrimarySource(
                                        video_edge_id="ve-doorbell",
                                        channel_id="0",
                                        type=5,
                                    )
                                ),
                                channel_pb2.VideoSource(
                                    nvr_source=channel_pb2.NvrSource(
                                        video_edge_id="ve-nvr",
                                        channel_id="3",
                                        type=7,  # NVR_H_AC
                                    )
                                ),
                            ]
                        ),
                    )
                ),
            )
        )

        device = DevicesApi.parse_device(light_device)
        assert device is not None
        assert device.statuses["video_sources"] == [
            {"kind": "primary", "video_edge_id": "ve-doorbell", "channel_id": "0", "type": 5},
            {"kind": "nvr", "video_edge_id": "ve-nvr", "channel_id": "3", "type": 7},
        ]

    def test_parse_video_edge_channel_no_source_aliases_no_key(self) -> None:
        # Channels without `source_aliases` (every pre-NVR capture) must
        # not grow an empty `video_sources` key — absent key means "the
        # cloud didn't send it", same convention as the rest of statuses.
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        light_device = light_device_pb2.LightDevice(
            video_edge_channel=light_video_edge_pb2.LightVideoEdgeChannel(
                profile=light_device_profile_pb2.LightDeviceProfile(id="cam", name="Cam"),
                video_edge_channel_properties=(
                    light_video_edge_pb2.LightVideoEdgeChannel.VideoEdgeChannelProperties(
                        video_edge_type=5,
                    )
                ),
            )
        )

        device = DevicesApi.parse_device(light_device)
        assert device is not None
        assert "video_sources" not in device.statuses
        assert device.statuses["video_edge_type"] == 5

    def test_parse_video_edge_channel_no_properties_returns_none(self) -> None:
        # If the channel comes without `video_edge_channel_properties`,
        # we have no type signal at all. Falling back to None is fine —
        # it's the same behaviour as today and Ajax has never sent us
        # such a payload in observed snapshots.
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_pb2,
            light_device_profile_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.light import (
            light_video_edge_pb2,
        )

        light_device = light_device_pb2.LightDevice(
            video_edge_channel=light_video_edge_pb2.LightVideoEdgeChannel(
                profile=light_device_profile_pb2.LightDeviceProfile(id="x", name="x"),
            )
        )

        assert DevicesApi.parse_device(light_device) is None


class TestSpreadPropertiesParser:
    """Cover the `LightHubDevice.spread_properties` walk for switch state.

    Built around real proto messages — `MagicMock` would silently
    accept attribute reads and let the tests pass even if the parser
    grabbed the wrong field name (the same MagicMock-hides-bug pattern
    that masked the System Health regression in #106).
    """

    def test_relay_channel_on_populates_switch_ch1(self) -> None:
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            relay_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.channel.CopyFrom(
            relay_channel_pb2.RelayChannel(
                channel_id=1,
                is_channel_on=True,
                is_transitioning=False,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"switch_ch1": True}

    def test_relay_channel_off_populates_switch_ch1_false(self) -> None:
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            relay_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.channel.CopyFrom(relay_channel_pb2.RelayChannel(channel_id=1, is_channel_on=False))

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"switch_ch1": False}

    def test_light_switch_two_gang_populates_both_channels(self) -> None:
        # `light_switch_two_gang` exposes 2 channels via 2 entries in
        # spread_properties — the only place per-channel state lives.
        # Regression for the symptom @EpicManeuver hit in #104.
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            light_switch_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        e1 = hub_dev.spread_properties.add()
        e1.light_switch_channel.CopyFrom(
            light_switch_channel_pb2.LightSwitchChannel(
                id=light_switch_channel_pb2.LightSwitchChannel.CHANNEL_ID_1,
                state=light_switch_channel_pb2.LightSwitchChannel.STATE_ON,
            )
        )
        e2 = hub_dev.spread_properties.add()
        e2.light_switch_channel.CopyFrom(
            light_switch_channel_pb2.LightSwitchChannel(
                id=light_switch_channel_pb2.LightSwitchChannel.CHANNEL_ID_2,
                state=light_switch_channel_pb2.LightSwitchChannel.STATE_OFF,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"switch_ch1": True, "switch_ch2": False}

    def test_light_switch_dimmer_brightness_extracted(self) -> None:
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            light_switch_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.light_switch_channel.CopyFrom(
            light_switch_channel_pb2.LightSwitchChannel(
                id=light_switch_channel_pb2.LightSwitchChannel.CHANNEL_ID_1,
                state=light_switch_channel_pb2.LightSwitchChannel.STATE_ON,
                brightness=light_switch_channel_pb2.LightSwitchChannel.Brightness(level=42),
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"switch_ch1": True, "brightness_ch1": 42}

    def test_socket_base_channel_on(self) -> None:
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            socket_base_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.socket_base_channel.CopyFrom(
            socket_base_channel_pb2.SocketBaseChannel(
                id=socket_base_channel_pb2.SocketBaseChannel.CHANNEL_ID_1,
                state=socket_base_channel_pb2.SocketBaseChannel.STATE_ON,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"switch_ch1": True}

    def test_unrelated_spread_properties_ignored(self) -> None:
        # billing_company, fire_zones, etc. share the same oneof but
        # aren't channel-bearing — the parser should leave them alone
        # instead of throwing.
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.fire_zones.SetInParent()

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {}

    def test_photo_on_demand_entry_marks_the_detector(self) -> None:
        """Its presence is the hub saying a photo can be asked of this detector."""
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2

        hub_dev = light_hub_device_pb2.LightHubDevice()
        hub_dev.spread_properties.add().photo_on_demand.SetInParent()

        assert DevicesApi._parse_spread_properties(hub_dev) == {"photo_on_demand": True}

    def test_no_spread_properties_returns_empty(self) -> None:
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2

        hub_dev = light_hub_device_pb2.LightHubDevice()
        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {}

    def test_life_quality_info_values_extracted(self) -> None:
        # #302: LifeQuality's environmental readings ride in spread_properties
        # (same lite stream as the switch channels), under the
        # `life_quality_info` oneof case. mroleh-confirmed units against the
        # Ajax app: temperature °C (float), humidity % (float), CO₂ ppm (int).
        # Surfaced under the canonical `temperature`/`humidity`/`co2` keys so
        # the device-agnostic sensors in sensor.py create the entities.
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            life_quality_info_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.life_quality_info.CopyFrom(
            life_quality_info_pb2.LifeQualityInfo(
                actual_temperature=23.9,
                actual_humidity=55.4,
                actual_co2=2215,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"temperature": 23.9, "humidity": 55.4, "co2": 2215}

    def test_life_quality_info_unset_fields_omitted(self) -> None:
        # The three measurements are `optional` (explicit presence) — an unset
        # one must leave its key absent, never report a phantom 0.
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            life_quality_info_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.life_quality_info.CopyFrom(
            life_quality_info_pb2.LifeQualityInfo(actual_temperature=19.0)
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"temperature": 19.0}

    def test_water_stop_channel_state_on_populates_valve_ch1_open(self) -> None:
        # Read-only valve path (#117). `STATE_ON` means the channel is
        # energised — water flowing — so the entity should report `open`.
        # If real-hardware testing later proves the WaterStop firmware
        # uses the inverted convention, this is the line to flip.
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            water_stop_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.water_stop_channel.CopyFrom(
            water_stop_channel_pb2.WaterStopChannel(
                id=water_stop_channel_pb2.WaterStopChannel.CHANNEL_ID_1,
                state=water_stop_channel_pb2.WaterStopChannel.STATE_ON,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"valve_ch1": True}

    def test_water_stop_channel_state_off_populates_valve_ch1_closed(self) -> None:
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            water_stop_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.water_stop_channel.CopyFrom(
            water_stop_channel_pb2.WaterStopChannel(
                id=water_stop_channel_pb2.WaterStopChannel.CHANNEL_ID_1,
                state=water_stop_channel_pb2.WaterStopChannel.STATE_OFF,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result == {"valve_ch1": False}

    def test_water_stop_unknown_state_omits_valve_key(self) -> None:
        # `STATE_UNKNOWN` / `STATE_UNSPECIFIED` mean the hub didn't report
        # state (sensor reset, comms hiccup) — better to leave the key
        # absent than to fabricate a closed/open reading. The valve entity
        # then renders as `unknown` rather than wrong.
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            water_stop_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.water_stop_channel.CopyFrom(
            water_stop_channel_pb2.WaterStopChannel(
                id=water_stop_channel_pb2.WaterStopChannel.CHANNEL_ID_1,
                state=water_stop_channel_pb2.WaterStopChannel.STATE_UNKNOWN,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert "valve_ch1" not in result

    def test_water_stop_is_transitioning_flag(self) -> None:
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            water_stop_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.water_stop_channel.CopyFrom(
            water_stop_channel_pb2.WaterStopChannel(
                id=water_stop_channel_pb2.WaterStopChannel.CHANNEL_ID_1,
                state=water_stop_channel_pb2.WaterStopChannel.STATE_OFF,
                is_transitioning=True,
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result["valve_ch1_transitioning"] is True

    def test_water_stop_malfunction_is_stuck_exposed(self) -> None:
        # Distinct from the existing `water_stop_valve_stuck` Simple-flag
        # binary sensor parsed off `LightDeviceStatus.statuses`: this one
        # comes from the channel-level `malfunctions` repeated enum, which
        # is what the WaterStop firmware actually sets when the motor
        # can't seat the valve. The entity surfaces it as an attribute.
        from v3.mobilegwsvc.commonmodels.hub.device.light import light_hub_device_pb2
        from v3.mobilegwsvc.commonmodels.hub.device.light.properties import (
            water_stop_channel_pb2,
        )

        hub_dev = light_hub_device_pb2.LightHubDevice()
        spread = hub_dev.spread_properties.add()
        spread.water_stop_channel.CopyFrom(
            water_stop_channel_pb2.WaterStopChannel(
                id=water_stop_channel_pb2.WaterStopChannel.CHANNEL_ID_1,
                state=water_stop_channel_pb2.WaterStopChannel.STATE_ON,
                malfunctions=[
                    water_stop_channel_pb2.WaterStopChannel.MALFUNCTION_BATTERY_LOW_ERROR,
                    water_stop_channel_pb2.WaterStopChannel.MALFUNCTION_IS_STUCK,
                ],
            )
        )

        result = DevicesApi._parse_spread_properties(hub_dev)
        assert result["valve_ch1_stuck"] is True


class TestDeviceStateParser:
    def test_empty_states_returns_online(self) -> None:
        result = DevicesApi._parse_device_state([])
        assert result == DeviceState.ONLINE

    def test_none_states_returns_online(self) -> None:
        result = DevicesApi._parse_device_state(None)
        assert result == DeviceState.ONLINE

    def test_offline_state(self) -> None:
        result = DevicesApi._parse_device_state([9])
        assert result == DeviceState.OFFLINE

    def test_worst_state_wins(self) -> None:
        # Mix of battery_saving (60) and offline (100) -> offline
        result = DevicesApi._parse_device_state([7, 9])
        assert result == DeviceState.OFFLINE

    def test_unknown_state_code(self) -> None:
        result = DevicesApi._parse_device_state([99])
        assert result == DeviceState.UNKNOWN


def _LDS() -> type:  # noqa: N802
    """Shorthand to import the LightDeviceStatus proto module on demand.

    Real-proto tests use this instead of `MagicMock` so that any wrong-
    shape access (`int(sub_message)` on a sub-message, accessing a leaf
    that doesn't exist, etc.) blows up the same way it would on the
    wire — that's the lesson from #119. The proto import is hoisted into
    a helper rather than module-top so tests fail fast with a clear name
    if the import path moves rather than at collection time.
    """
    from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
        light_device_status_pb2,
    )

    return light_device_status_pb2.LightDeviceStatus


class TestBatteryParser:
    def test_parse_battery_found(self) -> None:
        lds = _LDS()
        status = lds(
            battery=lds.Battery(charge_level_percentage=75, battery_state=1)  # OK
        )

        result = DevicesApi._parse_battery([status])
        assert result is not None
        assert result.level == 75
        assert result.is_low is False

    def test_parse_battery_low(self) -> None:
        lds = _LDS()
        status = lds(
            battery=lds.Battery(charge_level_percentage=10, battery_state=2)  # ERROR
        )

        result = DevicesApi._parse_battery([status])
        assert result is not None
        assert result.is_low is True

    def test_parse_battery_not_found(self) -> None:
        lds = _LDS()
        status = lds(door_opened=lds.Simple())
        result = DevicesApi._parse_battery([status])
        assert result is None

    def test_parse_battery_empty(self) -> None:
        result = DevicesApi._parse_battery([])
        assert result is None


class TestStatusParser:
    def test_door_opened_status(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "door_opened"
        result = DevicesApi._parse_statuses([status])
        assert result.get("door_opened") is True

    def test_motion_detected_status(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "motion_detected"
        result = DevicesApi._parse_statuses([status])
        assert result.get("motion_detected") is True

    def test_smoke_detected(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "smoke_detected"
        result = DevicesApi._parse_statuses([status])
        assert result.get("smoke_detected") is True

    def test_co_detected(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "co_level_detected"
        result = DevicesApi._parse_statuses([status])
        assert result.get("co_detected") is True

    def test_temperature_status(self) -> None:
        # `ValueStatus.value` is a proto int; Ajax sends whole-degree
        # Celsius. MagicMock previously let the test set `22.5`
        # (impossible on the wire) — real proto would have truncated.
        lds = _LDS()
        status = lds(temperature=lds.ValueStatus(value=22))
        result = DevicesApi._parse_statuses([status])
        assert result.get("temperature") == 22

    def test_leak_detected(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "leak_detected"
        result = DevicesApi._parse_statuses([status])
        assert result.get("leak_detected") is True

    def test_delay_when_leaving_status(self) -> None:
        # #443: the per-detector "Delay when leaving" setting rides the light
        # stream as a presence-only status. Pinned because the new binary
        # sensor reads exactly this key.
        status = MagicMock()
        status.WhichOneof.return_value = "delay_when_leaving"
        result = DevicesApi._parse_statuses([status])
        assert result.get("delay_when_leaving") is True

    def test_delay_when_leaving_absent_leaves_no_key(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "door_opened"
        result = DevicesApi._parse_statuses([status])
        assert "delay_when_leaving" not in result

    def test_tamper_status(self) -> None:
        # NOTE: the current proto has NO plain `tamper` oneof case — this
        # exercises the defensive forward-compat branch only, which is why it
        # must stay a MagicMock (#339). The real case-tampering signals are
        # the granular ones covered by the real-proto tests below.
        status = MagicMock()
        status.WhichOneof.return_value = "tamper"
        result = DevicesApi._parse_statuses([status])
        assert result.get("tamper") is True

    def test_lid_opened_real_proto_folds_into_tamper(self) -> None:
        # #339: the tamper binary_sensor binds to the shared `tamper` key,
        # which the wire never carries as its own case — the granular signals
        # must fold into it or the sensor can never turn on.
        lds = _LDS()
        status = lds(lid_opened=lds.Simple())
        result = DevicesApi._parse_statuses([status])
        assert result.get("lid_opened") is True
        assert result.get("tamper") is True

    def test_smart_bracket_unlocked_real_proto_folds_into_tamper(self) -> None:
        # The most common physical tamper: device pulled off its SmartBracket
        # (confirmed live on a Door Protect, #339).
        lds = _LDS()
        status = lds(smart_bracket_unlocked=lds.Simple())
        result = DevicesApi._parse_statuses([status])
        assert result.get("smart_bracket_unlocked") is True
        assert result.get("tamper") is True

    def test_case_drilling_real_proto_folds_into_tamper(self) -> None:
        lds = _LDS()
        status = lds(case_drilling_detected=lds.Simple())
        result = DevicesApi._parse_statuses([status])
        assert result.get("case_drilling") is True
        assert result.get("tamper") is True

    def test_door_opened_real_proto_does_not_set_tamper(self) -> None:
        # Negative control for the fold: a plain opening must not flag tamper.
        lds = _LDS()
        status = lds(door_opened=lds.Simple())
        result = DevicesApi._parse_statuses([status])
        assert result.get("door_opened") is True
        assert "tamper" not in result

    # --- #338: deactivation (bypass) statuses --------------------------------
    # A device deactivated from the Ajax app reports one of these; the
    # snapshot's `profile.bypassed` flag stays False, so before #338 the
    # integration showed a panel-disabled sensor as live protection.

    @pytest.mark.parametrize(
        "case",
        [
            "temporary_deactivation_whole",
            "temporary_deactivation_tamper",
            "one_time_deactivation_whole",
            "one_time_deactivation_tamper",
            "temporary_deactivation_alarms",
            "temporary_deactivation_timer",
            "temporary_deactivation",
            "one_time_deactivation",
        ],
    )
    def test_deactivation_real_proto_folds_into_deactivated(self, case: str) -> None:
        lds = _LDS()
        status = lds(**{case: lds.Simple()})
        result = DevicesApi._parse_statuses([status])
        assert result.get(case) is True
        assert result.get("deactivated") is True

    def test_door_opened_real_proto_does_not_set_deactivated(self) -> None:
        # Negative control for the deactivation fold.
        lds = _LDS()
        status = lds(door_opened=lds.Simple())
        result = DevicesApi._parse_statuses([status])
        assert "deactivated" not in result

    def test_deactivation_tamper_is_not_a_tamper_alarm(self) -> None:
        # `*_deactivation_tamper` means the tamper protection is DISABLED —
        # it must never feed the `tamper` key the tamper sensor binds to
        # (#338 vs the #339/#340 fold in the same function).
        lds = _LDS()
        status = lds(temporary_deactivation_tamper=lds.Simple())
        result = DevicesApi._parse_statuses([status])
        assert "tamper" not in result

    def test_high_temperature(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "high_temperature_detected"
        result = DevicesApi._parse_statuses([status])
        assert result.get("high_temperature") is True

    def test_life_quality_status_unset_field_omitted(self) -> None:
        # The actual_* fields are `optional` ints — an unset one must be
        # omitted, not reported as a phantom 0 (the prior `hasattr` guard,
        # always true for a defined proto field, did exactly that).
        lds = _LDS()
        status = lds(life_quality=lds.LifeQualityStatus(actual_temperature=21))
        result = DevicesApi._parse_statuses([status])
        assert result["temperature"] == 21
        assert "humidity" not in result
        assert "co2" not in result

    def test_life_quality_status_threshold_enums_captured(self) -> None:
        # Sensor fault / out-of-range threshold flags are diagnostically
        # useful (e.g. CO₂ lightly polluted, CO₂ sensor malfunction). Kept as
        # diagnostic-only `lq_*` keys (no sensor entity).
        lds = _LDS()
        status = lds(
            life_quality=lds.LifeQualityStatus(
                co2_statuses=[3],  # CO2_STATUS_LIGHTLY_POLLUTED
                hardware_malfunctions=[2],  # HARDWARE_MALFUNCTION_CO2_SENSOR
            )
        )
        result = DevicesApi._parse_statuses([status])
        assert result["lq_co2_statuses"] == [3]
        assert result["lq_hardware_malfunctions"] == [2]

    @pytest.mark.parametrize(
        "value,expected",
        [(0, "unknown"), (1, "unlocked"), (2, "locked"), (3, "unlatched")],
    )
    def test_smart_lock_status(self, value: int, expected: str) -> None:
        # `smart_lock` is the SmartLockStatus.LockStatus enum carried
        # directly on the LightDeviceStatus oneof (not a sub-message).
        # The proto enum is the integer value, so `int(status.smart_lock)`
        # is correct as-is. Real-proto regression guard for #119: confirm
        # we don't accidentally start treating it as a sub-message.
        lds = _LDS()
        status = lds(smart_lock=value)
        result = DevicesApi._parse_statuses([status])
        assert result.get("smart_lock_state") == expected

    @pytest.mark.parametrize(
        "raw_hex,expected",
        [("9a06020801", "locked"), ("9a06020802", "unlocked")],
    )
    def test_smart_lock_status_v99(self, raw_hex: str, expected: str) -> None:
        # Real wire bytes captured from a Yale LockBridge (#206). Current
        # firmware stopped emitting the bare-enum `smart_lock` (field 66) and
        # now pushes the lock state as a sub-message on field 99. The inner
        # int is mapped empirically (1=locked, 2=open) — the value is inverted
        # relative to the field-66 LockStatus, cross-confirmed against the
        # device's local HTS signal and the reporter's lock/unlock timestamps.
        lds = _LDS()
        status = lds.FromString(bytes.fromhex(raw_hex))
        result = DevicesApi._parse_statuses([status])
        assert result.get("smart_lock_state") == expected

    def test_signal_strength(self) -> None:
        lds = _LDS()
        status = lds(signal_strength=lds.SignalStrength(device_signal_level=3))
        result = DevicesApi._parse_statuses([status])
        assert result.get("signal_strength") == "Normal"

    def test_life_quality_status(self) -> None:
        # `actual_temperature/humidity/co2` are proto3-optional ints. The
        # MagicMock version of this test let us set floats and pretend
        # they round-tripped — real proto rejects floats and truncates,
        # and only emits the values that were explicitly populated.
        lds = _LDS()
        status = lds(
            life_quality=lds.LifeQualityStatus(
                actual_temperature=21,
                actual_humidity=55,
                actual_co2=400,
            )
        )
        result = DevicesApi._parse_statuses([status])
        assert result.get("temperature") == 21
        assert result.get("humidity") == 55
        assert result.get("co2") == 400

    def test_none_which_oneof_skipped(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = None
        result = DevicesApi._parse_statuses([status])
        assert result == {}

    def test_no_whichoneof_attr(self) -> None:
        # status without WhichOneof method
        class SimpleStatus:
            pass

        result = DevicesApi._parse_statuses([SimpleStatus()])
        assert result == {}

    def test_motion_detected_with_timestamp(self) -> None:
        from google.protobuf import timestamp_pb2  # noqa: PLC0415

        lds = _LDS()
        status = lds(
            motion_detected=lds.MotionDetected(
                detected_at=timestamp_pb2.Timestamp(seconds=1700000000)
            )
        )
        result = DevicesApi._parse_statuses([status])
        assert result.get("motion_detected") is True
        assert result.get("motion_detected_at") == 1700000000

    def test_gsm_status_connected(self) -> None:
        lds = _LDS()
        status = lds(
            gsm_status=lds.GsmStatus(type=3, status=2)  # 4G, CONNECTED
        )
        result = DevicesApi._parse_statuses([status])
        assert result.get("mobile_network_type") == "4G"
        assert result.get("gsm_connected") is True

    def test_gsm_status_not_connected(self) -> None:
        lds = _LDS()
        status = lds(
            gsm_status=lds.GsmStatus(type=1, status=0)  # 2G, UNSPECIFIED
        )
        result = DevicesApi._parse_statuses([status])
        assert result.get("gsm_connected") is False

    def test_monitoring_active(self) -> None:
        lds = _LDS()
        status = lds(monitoring=lds.Monitoring(cms_active=True))
        result = DevicesApi._parse_statuses([status])
        assert result.get("monitoring_active") is True

    def test_monitoring_inactive(self) -> None:
        lds = _LDS()
        status = lds(monitoring=lds.Monitoring(cms_active=False))
        result = DevicesApi._parse_statuses([status])
        assert result.get("monitoring_active") is False

    def test_sim_status(self) -> None:
        lds = _LDS()
        status = lds(sim_status=lds.SimStatus(sim_card_status=1))  # OK
        result = DevicesApi._parse_statuses([status])
        assert result.get("sim_status") == "OK"

    def test_always_active(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "always_active"
        result = DevicesApi._parse_statuses([status])
        assert result.get("always_active") is True

    def test_armed_in_night_mode(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "armed_in_night_mode"
        result = DevicesApi._parse_statuses([status])
        assert result.get("armed_in_night_mode") is True

    def test_delay_when_leaving(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "delay_when_leaving"
        result = DevicesApi._parse_statuses([status])
        assert result.get("delay_when_leaving") is True

    def test_lid_opened(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "lid_opened"
        result = DevicesApi._parse_statuses([status])
        assert result.get("lid_opened") is True

    def test_external_contact_broken(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "external_contact_broken"
        result = DevicesApi._parse_statuses([status])
        assert result.get("external_contact_broken") is True

    def test_external_contact_alert(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "external_contact_alert"
        result = DevicesApi._parse_statuses([status])
        assert result.get("external_contact_alert") is True

    def test_wire_input_status_alerting(self) -> None:
        lds = _LDS()
        status = lds(
            wire_input_status=lds.WireInputStatus(is_alert=True, type=1)  # INTRUSION
        )
        result = DevicesApi._parse_statuses([status])
        assert result.get("wire_input_alert") is True
        assert result.get("wire_input_alarm_type") == "intrusion"

    def test_wire_input_status_not_alerting(self) -> None:
        lds = _LDS()
        status = lds(
            wire_input_status=lds.WireInputStatus(is_alert=False, type=11)  # GLASS_BREAK
        )
        result = DevicesApi._parse_statuses([status])
        assert result.get("wire_input_alert") is False
        assert result.get("wire_input_alarm_type") == "glass_break"

    def test_wire_input_status_unspecified_type(self) -> None:
        lds = _LDS()
        status = lds(
            wire_input_status=lds.WireInputStatus(is_alert=True, type=0)  # UNSPECIFIED
        )
        result = DevicesApi._parse_statuses([status])
        assert result.get("wire_input_alert") is True
        assert result.get("wire_input_alarm_type") == "unspecified"

    def test_transmitter_status_alerting(self) -> None:
        # Issue #65 follow-up: the Transmitter Jeweller emits its own oneof
        # `transmitter_status` (proto field 75) with the same shape as
        # `wire_input_status`. It must populate the same wire_input_alert
        # key so the unified safety entity reflects the bridged sensor.
        lds = _LDS()
        status = lds(transmitter_status=lds.TransmitterStatus(is_alert=True, type=1))
        result = DevicesApi._parse_statuses([status])
        assert result.get("wire_input_alert") is True
        assert result.get("wire_input_alarm_type") == "intrusion"

    def test_transmitter_status_not_alerting(self) -> None:
        lds = _LDS()
        status = lds(transmitter_status=lds.TransmitterStatus(is_alert=False, type=0))
        result = DevicesApi._parse_statuses([status])
        assert result.get("wire_input_alert") is False

    def test_case_drilling_detected(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "case_drilling_detected"
        result = DevicesApi._parse_statuses([status])
        assert result.get("case_drilling") is True

    def test_anti_masking_alert(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "anti_masking_alert"
        result = DevicesApi._parse_statuses([status])
        assert result.get("anti_masking") is True

    def test_malfunction(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "malfunction"
        result = DevicesApi._parse_statuses([status])
        assert result.get("malfunction") is True

    def test_relay_stuck(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "relay_stuck"
        result = DevicesApi._parse_statuses([status])
        assert result.get("relay_stuck") is True

    def test_interference_detected(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "interference_detected"
        result = DevicesApi._parse_statuses([status])
        assert result.get("interference") is True

    def test_wifi_signal_level_status_real_proto(self) -> None:
        # Regression for the TypeError @Permudious hit on beta.5 (#119): the
        # MagicMock version above silently allowed `int(status.wifi_signal_
        # level_status)` to pass even though the real proto field is a
        # sub-message (`WifiSignalLevelStatus`) with a nested
        # `wifi_signal_level` enum — the actual int lives one level deeper.
        # Use a real proto instance so the parser exercises the same shape
        # the wire delivers.
        from v3.mobilegwsvc.commonmodels.space.device.light import (
            light_device_status_pb2,
        )

        status = light_device_status_pb2.LightDeviceStatus(
            wifi_signal_level_status=(
                light_device_status_pb2.LightDeviceStatus.WifiSignalLevelStatus(wifi_signal_level=4)
            )
        )

        result = DevicesApi._parse_statuses([status])
        assert result.get("wifi_signal_level") == 4

    def test_smart_bracket_unlocked(self) -> None:
        status = MagicMock()
        status.WhichOneof.return_value = "smart_bracket_unlocked"
        result = DevicesApi._parse_statuses([status])
        assert result.get("smart_bracket_unlocked") is True

    def test_nfc_enabled(self) -> None:
        lds = _LDS()
        status = lds(nfc=lds.Nfc(enabled=True))
        result = DevicesApi._parse_statuses([status])
        assert result.get("nfc_enabled") is True

    def test_nfc_disabled(self) -> None:
        # New coverage uncovered by the real-proto sweep: the parser only
        # honoured `hasattr(...)` which always succeeds on a proto message,
        # so the False branch was never exercised before.
        lds = _LDS()
        status = lds(nfc=lds.Nfc(enabled=False))
        result = DevicesApi._parse_statuses([status])
        assert result.get("nfc_enabled") is False


class TestDeduplicateVideoDoorbells:
    """Issue #173: Ajax cloud delivers some MotionCam Video Doorbell hardware
    as BOTH a `hub_device` (`motion_cam_video_doorbell` ObjectType) AND a
    `video_edge_channel` (`video_edge_doorbell` About.Type) in the same
    snapshot. The `video_edge_channel` branch is the richer one (wifi_signal,
    channel id, no malfunctions noise) and is the canonical surface; the
    `hub_device` ghost shows up as a duplicate HA device card carrying a
    spurious `malfunctions=1` that bubbles up to the space-level malfunction
    counter. Drop the hub_device twin when its `video_edge_*` sibling is in
    the same snapshot. Permudious's setup (#119) — only the hub_device
    branch present — is unchanged."""

    @staticmethod
    def _make(
        device_id: str,
        name: str,
        device_type: str,
        *,
        malfunctions: int = 0,
    ) -> Device:
        return Device(
            id=device_id,
            hub_id="hub-1",
            name=name,
            device_type=device_type,
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=malfunctions,
            bypassed=False,
            statuses={},
            battery=None,
        )

    def test_drops_hub_device_when_video_edge_twin_present(self) -> None:
        """Same-name pair → hub_device representation gets dropped."""
        twin_video_edge = self._make("9c756e2bca39-0", "Deurbel", "video_edge_doorbell")
        twin_hub_device = self._make(
            "310A8DF4", "Deurbel", "motion_cam_video_doorbell", malfunctions=1
        )
        deduped = DevicesApi._dedupe_video_doorbells([twin_video_edge, twin_hub_device])
        assert [d.id for d in deduped] == ["9c756e2bca39-0"]

    def test_keeps_hub_device_when_no_video_edge_present(self) -> None:
        """Permudious's case: only the hub_device representation arrives — keep it.
        Removing it would make the doorbell disappear from HA entirely (#119)."""
        only_hub_device = self._make("310A8DF4", "Deurbel", "motion_cam_video_doorbell")
        deduped = DevicesApi._dedupe_video_doorbells([only_hub_device])
        assert [d.id for d in deduped] == ["310A8DF4"]

    def test_keeps_video_edge_when_no_hub_device_present(self) -> None:
        only_video_edge = self._make("9c756e2bca39-0", "Deurbel", "video_edge_doorbell")
        deduped = DevicesApi._dedupe_video_doorbells([only_video_edge])
        assert [d.id for d in deduped] == ["9c756e2bca39-0"]

    def test_different_names_keep_both(self) -> None:
        """A standalone hub_device with a different name is a different
        physical product — never dedupe across names."""
        hallway = self._make("9c756e2bca39-0", "Hallway", "video_edge_doorbell")
        garage = self._make("310A8DF4", "Garage", "motion_cam_video_doorbell")
        deduped = DevicesApi._dedupe_video_doorbells([hallway, garage])
        assert {d.id for d in deduped} == {"9c756e2bca39-0", "310A8DF4"}

    def test_name_match_is_case_insensitive(self) -> None:
        """Ajax sometimes stores the same product with differing case across
        the two oneofs (`Deurbel` vs `deurbel`). Treat them as the same."""
        video = self._make("9c756e2bca39-0", "Deurbel", "video_edge_doorbell")
        hub = self._make("310A8DF4", "deurbel", "motion_cam_video_doorbell")
        deduped = DevicesApi._dedupe_video_doorbells([video, hub])
        assert [d.id for d in deduped] == ["9c756e2bca39-0"]

    def test_indoor_and_base_siblings_also_deduped(self) -> None:
        """`motion_cam_video_indoor` and `motion_cam_video_base` are the
        other two members of the streaming-camera family (#121); they also
        appear on the video_edge_channel side as `video_edge_indoor` etc."""
        video_indoor = self._make("9c-ind-0", "Salon Cam", "video_edge_indoor")
        hub_indoor = self._make("31AABB01", "Salon Cam", "motion_cam_video_indoor")
        deduped = DevicesApi._dedupe_video_doorbells([video_indoor, hub_indoor])
        assert [d.id for d in deduped] == ["9c-ind-0"]

    def test_dedup_records_twin_to_sibling_alias(self) -> None:
        """The dropped Jeweller twin id is aliased to the surviving video_edge
        id so doorbell/motion pushes (which carry the twin id) still resolve
        to the real device — the motion-attribution miss in #173."""
        video_edge = self._make("9c756e2bca39-0", "Deurbel", "video_edge_doorbell")
        hub_twin = self._make("310A8DF4", "Deurbel", "motion_cam_video_doorbell", malfunctions=1)
        api = DevicesApi(MagicMock())

        deduped = api._dedupe_and_track_aliases([video_edge, hub_twin])

        assert [d.id for d in deduped] == ["9c756e2bca39-0"]
        assert api.doorbell_twin_aliases == {"310A8DF4": "9c756e2bca39-0"}

    def test_dedup_no_twin_records_no_alias(self) -> None:
        only_video_edge = self._make("9c756e2bca39-0", "Deurbel", "video_edge_doorbell")
        api = DevicesApi(MagicMock())

        api._dedupe_and_track_aliases([only_video_edge])

        assert api.doorbell_twin_aliases == {}


class TestDeduplicateNvrRepublishedChannels:
    """Issue #290: adding an Ajax NVR makes it re-publish an existing
    camera/doorbell channel as its own `video_edge_nvr` device, so the one
    physical device appears twice. The republished `video_edge_nvr` twin
    carries no sensors and no doorbell `event` entity, yet the doorbell/motion
    pushes attribute to it — so after the #291 type-mapping the activity
    vanished entirely (brunovdw68). Drop the NVR republish and alias its id to
    the primary channel (the one with the sensors) so pushes land there.

    The linkage is the primary channel's `video_sources`: it lists an `nvr`
    source whose `channel_id` equals the NVR twin's device id."""

    @staticmethod
    def _make(
        device_id: str,
        name: str,
        device_type: str,
        *,
        video_sources: list[dict[str, object]] | None = None,
    ) -> Device:
        statuses: dict[str, object] = {}
        if video_sources is not None:
            statuses["video_sources"] = video_sources
        return Device(
            id=device_id,
            hub_id="hub-1",
            name=name,
            device_type=device_type,
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses=statuses,
            battery=None,
        )

    # The exact shape from brunovdw68's diagnostics (#290): one doorbell, both
    # the primary channel and the NVR republish carry the same source list.
    _SOURCES = [
        {"kind": "primary", "video_edge_id": "310A8DF4", "channel_id": "9c756e2bca39-0", "type": 5},
        {
            "kind": "nvr",
            "video_edge_id": "310B121D",
            "channel_id": "gRdWkZna2l-9c756e2bca39-0",
            "type": 7,
        },
    ]

    def test_drops_nvr_channel_republishing_a_primary(self) -> None:
        primary = self._make(
            "9c756e2bca39-0", "Deurbel", "video_edge_doorbell", video_sources=self._SOURCES
        )
        nvr_twin = self._make(
            "gRdWkZna2l-9c756e2bca39-0", "Deurbel", "video_edge_nvr", video_sources=self._SOURCES
        )
        deduped = DevicesApi._dedupe_video_doorbells([primary, nvr_twin])
        assert [d.id for d in deduped] == ["9c756e2bca39-0"]

    def test_aliases_nvr_channel_id_to_primary(self) -> None:
        """The dropped NVR twin's id is aliased to the surviving primary so the
        doorbell/motion push (which lands on the NVR twin id) resolves to the
        device that actually owns the sensors."""
        primary = self._make(
            "9c756e2bca39-0", "Deurbel", "video_edge_doorbell", video_sources=self._SOURCES
        )
        nvr_twin = self._make(
            "gRdWkZna2l-9c756e2bca39-0", "Deurbel", "video_edge_nvr", video_sources=self._SOURCES
        )
        api = DevicesApi(MagicMock())

        deduped = api._dedupe_and_track_aliases([primary, nvr_twin])

        assert [d.id for d in deduped] == ["9c756e2bca39-0"]
        # The dropped NVR channel id aliases to the primary, AND the primary's
        # own video_edge_id aliases to its channel-id key (#290 motion fix).
        assert api.doorbell_twin_aliases == {
            "gRdWkZna2l-9c756e2bca39-0": "9c756e2bca39-0",
            "310A8DF4": "9c756e2bca39-0",
        }

    def test_keeps_standalone_nvr_channel_not_republishing(self) -> None:
        """A genuine NVR-native channel (no primary lists it as an `nvr`
        source) must be kept — only republished duplicates get dropped."""
        native = self._make("nvr-cam-7", "Garage Cam", "video_edge_nvr")
        deduped = DevicesApi._dedupe_video_doorbells([native])
        assert [d.id for d in deduped] == ["nvr-cam-7"]

    def test_keeps_the_nvr_box_even_on_id_collision(self) -> None:
        """The recorder's own device row (#425) is `video_edge_nvr`-typed but
        is not a republished channel — even if a firmware ever keyed it by an
        id some primary references as its `nvr` source, dropping the box
        would silently delete the device this issue is about surfacing.
        `video_edge_box` is the provenance that exempts it."""
        primary = self._make(
            "9c756e2bca39-0", "Deurbel", "video_edge_doorbell", video_sources=self._SOURCES
        )
        box = self._make("gRdWkZna2l-9c756e2bca39-0", "NVR", "video_edge_nvr")
        box.statuses["video_edge_box"] = True

        deduped = DevicesApi._dedupe_video_doorbells([primary, box])

        assert {d.id for d in deduped} == {"9c756e2bca39-0", "gRdWkZna2l-9c756e2bca39-0"}

    def test_bullet_and_doorbell_both_deduped(self) -> None:
        """One NVR republishes several channels; each republish is matched to
        its own primary and dropped."""
        door_sources = self._SOURCES
        bullet_sources = [
            {"kind": "primary", "video_edge_id": "310C0001", "channel_id": "bullet-0", "type": 4},
            {"kind": "nvr", "video_edge_id": "310B121D", "channel_id": "nvr-bullet-0", "type": 7},
        ]
        door = self._make(
            "9c756e2bca39-0", "Deurbel", "video_edge_doorbell", video_sources=door_sources
        )
        door_nvr = self._make(
            "gRdWkZna2l-9c756e2bca39-0", "Deurbel", "video_edge_nvr", video_sources=door_sources
        )
        bullet = self._make(
            "bullet-0", "BulletCam", "video_edge_bullet", video_sources=bullet_sources
        )
        bullet_nvr = self._make(
            "nvr-bullet-0", "BulletCam", "video_edge_nvr", video_sources=bullet_sources
        )
        deduped = DevicesApi._dedupe_video_doorbells([door, door_nvr, bullet, bullet_nvr])
        assert {d.id for d in deduped} == {"9c756e2bca39-0", "bullet-0"}


class TestVideoEdgePushAliases:
    """Issue #290 (motion): a doorbell/motion push carries the source's
    Jeweller hardware id, which for a video_edge device is its *primary*
    `video_edge_id` — NOT the MAC-style `channel_id` the device is keyed on.
    On an NVR-bridged camera there's no `hub_device` twin, so the #173 dedup
    alias never gets created and the push id resolves to nothing. The doorbell
    ring survives on the single-doorbell fallback, but motion (no fallback)
    is lost. Alias every video_edge device's primary `video_edge_id` to its
    device id so both resolve directly."""

    @staticmethod
    def _make(
        device_id: str,
        device_type: str,
        video_sources: list[dict[str, object]] | None = None,
    ) -> Device:
        statuses: dict[str, object] = {}
        if video_sources is not None:
            statuses["video_sources"] = video_sources
        return Device(
            id=device_id,
            hub_id="hub-1",
            name="Deurbel",
            device_type=device_type,
            room_id=None,
            group_id=None,
            state=DeviceState.ONLINE,
            malfunctions=0,
            bypassed=False,
            statuses=statuses,
            battery=None,
        )

    def test_primary_video_edge_id_aliased_to_device_id(self) -> None:
        doorbell = self._make(
            "9c756e2bca39-0",
            "video_edge_doorbell",
            video_sources=[
                {"kind": "primary", "video_edge_id": "310A8DF4", "channel_id": "9c756e2bca39-0"},
                {"kind": "nvr", "video_edge_id": "310B121D", "channel_id": "gRdWk-9c756e2bca39-0"},
            ],
        )
        api = DevicesApi(MagicMock())

        api._dedupe_and_track_aliases([doorbell])

        assert api.doorbell_twin_aliases.get("310A8DF4") == "9c756e2bca39-0"

    def test_nvr_source_video_edge_id_not_aliased(self) -> None:
        """The `nvr` source's video_edge_id is the recorder's, shared across all
        its republished channels — it must not alias to one camera."""
        doorbell = self._make(
            "9c756e2bca39-0",
            "video_edge_doorbell",
            video_sources=[
                {"kind": "primary", "video_edge_id": "310A8DF4", "channel_id": "9c756e2bca39-0"},
                {"kind": "nvr", "video_edge_id": "310B121D", "channel_id": "gRdWk-9c756e2bca39-0"},
            ],
        )
        api = DevicesApi(MagicMock())

        api._dedupe_and_track_aliases([doorbell])

        assert "310B121D" not in api.doorbell_twin_aliases

    def test_no_alias_when_video_edge_id_equals_device_id(self) -> None:
        doorbell = self._make(
            "310A8DF4",
            "video_edge_doorbell",
            video_sources=[
                {"kind": "primary", "video_edge_id": "310A8DF4", "channel_id": "310A8DF4"},
            ],
        )
        api = DevicesApi(MagicMock())

        api._dedupe_and_track_aliases([doorbell])

        assert "310A8DF4" not in api.doorbell_twin_aliases

    def test_non_video_device_gets_no_alias(self) -> None:
        door_sensor = self._make("dp-1", "door_protect_plus")
        api = DevicesApi(MagicMock())

        api._dedupe_and_track_aliases([door_sensor])

        assert api.doorbell_twin_aliases == {}


class TestVideoEdgeNetworkProbe:
    """Issue #282: read a VideoEdge's LAN IP (+ MAC) via stream_video_edge, the
    last piece needed to point Home Assistant's native ONVIF integration at the
    camera. `IpAddressV4.data` is an int in network byte order. Never raises —
    a probe failure is reported as `{"error": …}`."""

    @staticmethod
    def _make_api() -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        return DevicesApi(client)

    @pytest.mark.asyncio
    async def test_success_returns_interface_ip_and_mac(self) -> None:
        from systems.ajax.api.mobile.v2.common.video import types_pb2
        from systems.ajax.api.mobile.v2.common.video.videoedge import video_edge_pb2
        from systems.ajax.api.mobile.v2.common.video.videoedge.network import (
            network_interface_pb2,
        )
        from v3.mobilegwsvc.service.stream_video_edge import (
            endpoint_pb2_grpc,
            request_pb2,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        ve = video_edge_pb2.VideoEdge(
            network_interfaces=[
                network_interface_pb2.NetworkInterface(
                    name="eth0",
                    mac_address=types_pb2.MacAddress(
                        data=bytes([0x9C, 0x75, 0x6E, 0x81, 0x0C, 0x6E])
                    ),
                    configuration=network_interface_pb2.NetworkConfiguration(
                        # Despite the proto comment ("network byte order"),
                        # real devices store the int little-endian: 0x6E00A8C0
                        # = 192.168.0.110 (mroleh #282, not 110.0.168.192).
                        v4=network_interface_pb2.NetworkConfigurationIPv4(
                            address=types_pb2.IpAddressV4(data=0x6E00A8C0),
                        )
                    ),
                )
            ]
        )
        msg = response_pb2.StreamVideoEdgeResponse(
            success=response_pb2.StreamVideoEdgeResponse.Success(
                initial_state=response_pb2.StreamVideoEdgeResponse.Success.InitialState(
                    video_edge=ve
                )
            )
        )

        async def _aiter(*_a: object, **_k: object) -> AsyncGenerator[object]:
            yield msg

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return _aiter()

                self.execute = _execute

        with patch.object(endpoint_pb2_grpc, "StreamVideoEdgeServiceStub", _StubFactory):
            result = await api.get_video_edge_network("space-1", "30BE4400")

        assert isinstance(captured[0], request_pb2.StreamVideoEdgeRequest)
        assert captured[0].space_id == "space-1"
        assert captured[0].video_edge_id == "30BE4400"
        assert result == {
            "interfaces": [{"name": "eth0", "mac": "9c:75:6e:81:0c:6e", "ip": "192.168.0.110"}]
        }

    @pytest.mark.asyncio
    async def test_interface_without_ipv4_is_skipped(self) -> None:
        from systems.ajax.api.mobile.v2.common.video.videoedge import video_edge_pb2
        from systems.ajax.api.mobile.v2.common.video.videoedge.network import (
            network_interface_pb2,
        )
        from v3.mobilegwsvc.service.stream_video_edge import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        api = self._make_api()
        ve = video_edge_pb2.VideoEdge(
            network_interfaces=[network_interface_pb2.NetworkInterface(name="wlan0")]
        )
        msg = response_pb2.StreamVideoEdgeResponse(
            success=response_pb2.StreamVideoEdgeResponse.Success(
                initial_state=response_pb2.StreamVideoEdgeResponse.Success.InitialState(
                    video_edge=ve
                )
            )
        )

        async def _aiter(*_a: object, **_k: object) -> AsyncGenerator[object]:
            yield msg

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = lambda *a, **k: _aiter()

        with patch.object(endpoint_pb2_grpc, "StreamVideoEdgeServiceStub", _StubFactory):
            result = await api.get_video_edge_network("space-1", "30BE4400")

        assert result == {"interfaces": []}

    @pytest.mark.asyncio
    async def test_failure_response_reports_error(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.stream_video_edge import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        api = self._make_api()
        msg = response_pb2.StreamVideoEdgeResponse(
            failure=response_pb2.StreamVideoEdgeResponse.Failure(
                video_edge_not_found=common_response_pb2.Error(),
            )
        )

        async def _aiter(*_a: object, **_k: object) -> AsyncGenerator[object]:
            yield msg

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = lambda *a, **k: _aiter()

        with patch.object(endpoint_pb2_grpc, "StreamVideoEdgeServiceStub", _StubFactory):
            result = await api.get_video_edge_network("space-1", "bad")

        assert result == {"error": "video_edge_not_found"}

    @pytest.mark.asyncio
    async def test_rpc_exception_reports_error(self) -> None:
        from v3.mobilegwsvc.service.stream_video_edge import endpoint_pb2_grpc

        api = self._make_api()

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                def _execute(*_a: object, **_k: object) -> object:
                    raise RuntimeError("boom")

                self.execute = _execute

        with patch.object(endpoint_pb2_grpc, "StreamVideoEdgeServiceStub", _StubFactory):
            result = await api.get_video_edge_network("space-1", "30BE4400")

        assert result == {"error": "rpc_error"}


class TestVideoEdgeOnvifRtspProbe:
    """Issue #282: a diagnostic read of the VideoEdge ONVIF/RTSP settings, so
    we can map what's available towards a real camera entity. Returns a flat,
    PII-free dict (ports, auth flag, user *count*) for the diagnostics dump —
    never raises, so a probe failure can't break diagnostics generation."""

    @staticmethod
    def _make_api() -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        return DevicesApi(client)

    @pytest.mark.asyncio
    async def test_success_returns_flat_settings(self) -> None:
        from v3.mobilegwsvc.commonmodels.video.videoedge.onvif import (
            onvif_settings_pb2,
            onvif_user_pb2,
        )
        from v3.mobilegwsvc.commonmodels.video.videoedge.rtsp import rtsp_settings_pb2
        from v3.mobilegwsvc.service.get_video_edge_onvif_and_rtsp_settings import (
            endpoint_pb2_grpc,
            request_pb2,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        ok = response_pb2.GetVideoEdgeOnvifAndRtspSettingsResponse(
            success=response_pb2.GetVideoEdgeOnvifAndRtspSettingsResponse.Success(
                onvif_settings=onvif_settings_pb2.OnvifSettings(
                    user_auth_enabled=True,
                    http_port=8000,
                    max_users_number=8,
                    users=[onvif_user_pb2.OnvifUser(), onvif_user_pb2.OnvifUser()],
                ),
                rtsp_settings=rtsp_settings_pb2.RtspSettings(http_port=554),
            )
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return ok

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(
            endpoint_pb2_grpc, "GetVideoEdgeOnvifAndRtspSettingsServiceStub", _StubFactory
        ):
            result = await api.get_video_edge_onvif_rtsp_settings("space-1", "310A8DF4")

        assert isinstance(captured[0], request_pb2.GetVideoEdgeOnvifAndRtspSettingsRequest)
        assert captured[0].space_id == "space-1"
        assert captured[0].video_edge_id == "310A8DF4"
        assert result == {
            "onvif": {
                "user_auth_enabled": True,
                "http_port": 8000,
                "max_users_number": 8,
                "users_count": 2,
            },
            "rtsp": {"http_port": 554},
        }

    @pytest.mark.asyncio
    async def test_failure_response_reports_error_reason(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.get_video_edge_onvif_and_rtsp_settings import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        api = self._make_api()
        failure = response_pb2.GetVideoEdgeOnvifAndRtspSettingsResponse(
            failure=response_pb2.GetVideoEdgeOnvifAndRtspSettingsResponse.Failure(
                video_edge_is_offline=common_response_pb2.Error(),
            )
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = AsyncMock(return_value=failure)

        with patch.object(
            endpoint_pb2_grpc, "GetVideoEdgeOnvifAndRtspSettingsServiceStub", _StubFactory
        ):
            result = await api.get_video_edge_onvif_rtsp_settings("space-1", "310B121D")

        assert result == {"error": "video_edge_is_offline"}

    @pytest.mark.asyncio
    async def test_rpc_exception_reports_error_not_raises(self) -> None:
        from v3.mobilegwsvc.service.get_video_edge_onvif_and_rtsp_settings import (
            endpoint_pb2_grpc,
        )

        api = self._make_api()

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = AsyncMock(side_effect=RuntimeError("boom"))

        with patch.object(
            endpoint_pb2_grpc, "GetVideoEdgeOnvifAndRtspSettingsServiceStub", _StubFactory
        ):
            result = await api.get_video_edge_onvif_rtsp_settings("space-1", "310A8DF4")

        assert result == {"error": "rpc_error"}


class TestWebRtcInitiateProbe:
    """Issue #322: a read-only WebRTC signalling probe. The Ajax app pulls
    remote live video only over WebRTC, so before building a camera entity we
    need to know whether a normal account is authorised to start that session
    or whether it is permission-walled server-side (like photo v3). The probe
    reads only the first `initiate` message and never sends an SDP offer, so no
    media is negotiated. Returns a PII-free summary — never credentials, URLs
    or SDP — and never raises."""

    @staticmethod
    def _make_api() -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        return DevicesApi(client)

    @pytest.mark.asyncio
    async def test_success_init_reports_authorized_and_ice_summary(self) -> None:
        from systems.ajax.api.mobile.v2.common.video.webrtc import (
            ice_server_pb2,
            stream_pb2,
        )
        from systems.ajax.api.mobile.v2.video.webrtc import (
            initiate_request_pb2,
            webrtc_endpoints_pb2_grpc,
        )

        api = self._make_api()
        captured: list = []
        init = initiate_request_pb2.InitiateWebRtcResponse.Success.WebRtcInit(
            session_id="sess-1",
            ice_servers=[
                ice_server_pb2.IceServer(urls=["stun:stun.example:3478"]),
                ice_server_pb2.IceServer(
                    urls=["turn:turn.example:3478"],
                    username="secret-user",
                    credential="secret-cred",
                ),
            ],
            streams=[stream_pb2.Stream(id="s1"), stream_pb2.Stream(id="s2")],
        )
        msg = initiate_request_pb2.InitiateWebRtcResponse(
            success=initiate_request_pb2.InitiateWebRtcResponse.Success(init=init)
        )

        async def _aiter(*_a: object, **_k: object) -> AsyncGenerator[object]:
            yield msg

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                def _initiate(req: object, **_: object) -> object:
                    captured.append(req)
                    return _aiter()

                self.initiate = _initiate

        with patch.object(webrtc_endpoints_pb2_grpc, "WebrtcServiceStub", _StubFactory):
            result = await api.probe_webrtc_initiate("space-1", "30BE4400")

        assert isinstance(captured[0], initiate_request_pb2.InitiateWebRtcRequest)
        assert captured[0].video_edge_id == "30BE4400"
        assert captured[0].space_locator.space_id == "space-1"
        assert result == {
            "authorized": True,
            "first_message": "init",
            "ice_servers_count": 2,
            "ice_schemes": ["stun", "turn"],
            "streams_count": 2,
        }
        # PII guard: TURN credentials must never reach the diagnostics dump.
        assert "secret-user" not in str(result)
        assert "secret-cred" not in str(result)

    @pytest.mark.asyncio
    async def test_permission_denied_reports_unauthorized(self) -> None:
        from systems.ajax.api.mobile.v2.common.response import response_pb2 as webrtc_err_pb2
        from systems.ajax.api.mobile.v2.video.webrtc import (
            initiate_request_pb2,
            webrtc_endpoints_pb2_grpc,
        )

        api = self._make_api()
        msg = initiate_request_pb2.InitiateWebRtcResponse(
            failure=initiate_request_pb2.InitiateWebRtcResponse.Failure(
                permission_denied=webrtc_err_pb2.DefaultError(),
            )
        )

        async def _aiter(*_a: object, **_k: object) -> AsyncGenerator[object]:
            yield msg

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.initiate = lambda *a, **k: _aiter()

        with patch.object(webrtc_endpoints_pb2_grpc, "WebrtcServiceStub", _StubFactory):
            result = await api.probe_webrtc_initiate("space-1", "30BE4400")

        assert result == {"authorized": False, "error": "permission_denied"}

    @pytest.mark.asyncio
    async def test_offline_edge_is_authorized_but_reports_error(self) -> None:
        # A non-permission failure means we passed the permission gate; the
        # camera is just unreachable right now. authorized stays True so the
        # go/no-go signal isn't a false negative.
        from systems.ajax.api.mobile.v2.common.response import response_pb2 as webrtc_err_pb2
        from systems.ajax.api.mobile.v2.video.webrtc import (
            initiate_request_pb2,
            webrtc_endpoints_pb2_grpc,
        )

        api = self._make_api()
        msg = initiate_request_pb2.InitiateWebRtcResponse(
            failure=initiate_request_pb2.InitiateWebRtcResponse.Failure(
                video_edge_is_offline=webrtc_err_pb2.DefaultError(),
            )
        )

        async def _aiter(*_a: object, **_k: object) -> AsyncGenerator[object]:
            yield msg

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.initiate = lambda *a, **k: _aiter()

        with patch.object(webrtc_endpoints_pb2_grpc, "WebrtcServiceStub", _StubFactory):
            result = await api.probe_webrtc_initiate("space-1", "30BE4400")

        assert result == {"authorized": True, "error": "video_edge_is_offline"}

    @pytest.mark.asyncio
    async def test_rpc_exception_reports_error(self) -> None:
        from systems.ajax.api.mobile.v2.video.webrtc import webrtc_endpoints_pb2_grpc

        api = self._make_api()

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                def _initiate(*_a: object, **_k: object) -> object:
                    raise RuntimeError("boom")

                self.initiate = _initiate

        with patch.object(webrtc_endpoints_pb2_grpc, "WebrtcServiceStub", _StubFactory):
            result = await api.probe_webrtc_initiate("space-1", "30BE4400")

        assert result == {"error": "rpc_error"}

    @pytest.mark.asyncio
    async def test_empty_stream_reports_error(self) -> None:
        from systems.ajax.api.mobile.v2.video.webrtc import webrtc_endpoints_pb2_grpc

        api = self._make_api()

        async def _aiter(*_a: object, **_k: object) -> AsyncGenerator[object]:
            return
            yield  # pragma: no cover

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.initiate = lambda *a, **k: _aiter()

        with patch.object(webrtc_endpoints_pb2_grpc, "WebrtcServiceStub", _StubFactory):
            result = await api.probe_webrtc_initiate("space-1", "30BE4400")

        assert result == {"error": "empty_stream"}


class TestDevicesApiInit:
    def test_init(self) -> None:
        client = MagicMock()
        api = DevicesApi(client)
        assert api._client is client


class TestSendCommand:
    """Dispatcher behaviour for `DevicesApi.send_command`.

    These tests mock out the per-action coroutines on the instance so we
    only assert the action-string → method routing. The actual gRPC
    serialisation is covered by the dedicated tests below.
    """

    @pytest.mark.asyncio
    async def test_send_command_dispatches_on(self) -> None:
        api = DevicesApi(MagicMock())
        api._device_on = AsyncMock()
        api._device_off = AsyncMock()
        api._device_brightness = AsyncMock()
        cmd = DeviceCommand.on(hub_id="h1", device_id="d1", device_type="relay", channels=[1])

        await api.send_command(cmd)

        api._device_on.assert_awaited_once_with(cmd)
        api._device_off.assert_not_called()
        api._device_brightness.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_command_dispatches_off(self) -> None:
        api = DevicesApi(MagicMock())
        api._device_on = AsyncMock()
        api._device_off = AsyncMock()
        api._device_brightness = AsyncMock()
        cmd = DeviceCommand.off(hub_id="h1", device_id="d1", device_type="relay", channels=[1])

        await api.send_command(cmd)

        api._device_off.assert_awaited_once_with(cmd)

    @pytest.mark.asyncio
    async def test_send_command_dispatches_brightness(self) -> None:
        api = DevicesApi(MagicMock())
        api._device_on = AsyncMock()
        api._device_off = AsyncMock()
        api._device_brightness = AsyncMock()
        cmd = DeviceCommand.set_brightness(
            hub_id="h1",
            device_id="d1",
            device_type="light_switch_dimmer",
            brightness=50,
            channels=[1],
        )

        await api.send_command(cmd)

        api._device_brightness.assert_awaited_once_with(cmd)

    @pytest.mark.asyncio
    async def test_send_command_unknown_action_raises(self) -> None:
        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = DevicesApi(MagicMock())
        cmd = DeviceCommand(
            action="bogus",
            hub_id="h1",
            device_id="d1",
            device_type="relay",
            channels=[1],
        )
        with pytest.raises(DeviceCommandError):
            await api.send_command(cmd)

    @pytest.mark.asyncio
    async def test_send_command_dispatches_bypass(self) -> None:
        api = DevicesApi(MagicMock())
        api._device_on = AsyncMock()
        api._device_bypass = AsyncMock()
        cmd = DeviceCommand.bypass(
            hub_id="h1", device_id="d1", device_type="door_protect", enable=True
        )

        await api.send_command(cmd)

        api._device_bypass.assert_awaited_once_with(cmd)
        api._device_on.assert_not_called()


class TestDeviceBypassCommand:
    """`device_command_device_bypass` — deactivate/reactivate a device (#bypass)."""

    def test_bypass_factory_enable(self) -> None:
        cmd = DeviceCommand.bypass(
            hub_id="h1", device_id="d1", device_type="motion_protect", enable=True
        )
        assert cmd.action == "bypass"
        assert cmd.bypass_enable is True

    def test_bypass_factory_disable(self) -> None:
        cmd = DeviceCommand.bypass(
            hub_id="h1", device_id="d1", device_type="motion_protect", enable=False
        )
        assert cmd.action == "bypass"
        assert cmd.bypass_enable is False

    def _make_api(self) -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        return DevicesApi(client)

    @pytest.mark.asyncio
    async def test_enable_sends_engineering_sensor(self) -> None:
        """Deactivating sends `BYPASS_ENGINEERING_SENSOR`, not `..._DISABLE` (#338).

        The enum names read backwards: `BYPASS_ENGINEERING_DISABLE` disables the
        *bypass* (i.e. reactivates the device), it does not engineering-disable
        the device. Sending it to deactivate is why every write was accepted and
        did nothing — the hub was being asked to clear a bypass that was not
        there, which is a legitimate no-op it correctly reports as success.
        """
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_device_bypass import (
            endpoint_pb2_grpc,
            request_pb2,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        ok = response_pb2.DeviceCommandDeviceBypassResponse(success=common_response_pb2.Success())

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return ok

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(endpoint_pb2_grpc, "DeviceCommandDeviceBypassServiceStub", _StubFactory):
            await api.send_command(
                DeviceCommand.bypass(
                    hub_id="hub-1", device_id="dev-1", device_type="door_protect", enable=True
                )
            )

        assert len(captured) == 1
        req = captured[0]
        assert req.hub_id == "hub-1"
        assert req.device_id == "dev-1"
        assert req.object_type.WhichOneof("type") == "door_protect"
        assert (
            req.bypass_type
            == request_pb2.DeviceCommandDeviceBypassRequest.BYPASS_ENGINEERING_SENSOR
        )

    @pytest.mark.asyncio
    async def test_disable_sends_engineering_disable(self) -> None:
        """Reactivating sends `BYPASS_ENGINEERING_DISABLE` — the clear lever (#338).

        `1.16.0-beta.8` refused this locally on the reading that the enum had no
        clear value. That was backwards: value 1 *is* the clear, and refusing it
        left reactivation impossible from Home Assistant for no reason.
        """
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_device_bypass import (
            endpoint_pb2_grpc,
            request_pb2,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        ok = response_pb2.DeviceCommandDeviceBypassResponse(success=common_response_pb2.Success())

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return ok

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(endpoint_pb2_grpc, "DeviceCommandDeviceBypassServiceStub", _StubFactory):
            await api.send_command(
                DeviceCommand.bypass(
                    hub_id="hub-1", device_id="dev-1", device_type="door_protect", enable=False
                )
            )

        assert len(captured) == 1
        assert (
            captured[0].bypass_type
            == request_pb2.DeviceCommandDeviceBypassRequest.BYPASS_ENGINEERING_DISABLE
        )

    @pytest.mark.asyncio
    async def test_the_two_directions_send_different_values(self) -> None:
        """The whole bug in one assertion: on and off must not be the same value.

        Before the fix both directions resolved to `BYPASS_ENGINEERING_DISABLE`
        (one by sending it, one by refusing to send anything), so no pair of
        per-direction assertions could catch a mapping that collapsed them again.
        """
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_device_bypass import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        ok = response_pb2.DeviceCommandDeviceBypassResponse(success=common_response_pb2.Success())

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return ok

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(endpoint_pb2_grpc, "DeviceCommandDeviceBypassServiceStub", _StubFactory):
            for enable in (True, False):
                await api.send_command(
                    DeviceCommand.bypass(
                        hub_id="hub-1",
                        device_id="dev-1",
                        device_type="door_protect",
                        enable=enable,
                    )
                )

        assert len(captured) == 2
        assert captured[0].bypass_type != captured[1].bypass_type

    @pytest.mark.asyncio
    async def test_bypass_failure_raises(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_device_bypass import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = self._make_api()
        failure = response_pb2.DeviceCommandDeviceBypassResponse(
            failure=response_pb2.DeviceCommandDeviceBypassResponse.Failure(
                permission_denied=common_response_pb2.Error(),
            )
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = AsyncMock(return_value=failure)

        with (
            patch.object(endpoint_pb2_grpc, "DeviceCommandDeviceBypassServiceStub", _StubFactory),
            pytest.raises(DeviceCommandError, match="permission_denied"),
        ):
            await api.send_command(
                DeviceCommand.bypass(
                    hub_id="hub-1", device_id="dev-1", device_type="door_protect", enable=True
                )
            )


class TestBuildObjectType:
    """`_build_object_type` must mark the right ObjectType.type oneof case."""

    @pytest.mark.parametrize(
        "device_type",
        [
            "relay",
            "relay_fibra_base",
            "wall_switch",
            "socket",
            "socket_b",
            "socket_g",
            "socket_outlet_type_e",
            "socket_outlet_type_f",
            "socket_type_g_plus",
            "light_switch",
            "light_switch_one_gang",
            "light_switch_two_gang",
            "light_switch_dimmer",
        ],
    )
    def test_known_device_type_sets_oneof(self, device_type: str) -> None:
        from custom_components.aegis_ajax.api.devices import _build_object_type

        obj = _build_object_type(device_type)

        assert obj.WhichOneof("type") == device_type

    def test_unknown_device_type_raises(self) -> None:
        from custom_components.aegis_ajax.api.devices import (
            DeviceCommandError,
            _build_object_type,
        )

        with pytest.raises(DeviceCommandError):
            _build_object_type("not_a_real_device")


class TestDeviceCommandRoundTrip:
    """Cover the gRPC stub interaction for the three command actions.

    We patch the lazy-imported `endpoint_pb2_grpc` module's stub class so
    each call returns a controllable response message. The test then
    asserts on the actual request that hit the stub, catching any drift
    between `DeviceCommand` and the proto wire format.
    """

    def _make_api(self) -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        return DevicesApi(client)

    @pytest.mark.asyncio
    async def test_device_on_sends_correct_request(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_device_on import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        success_response = response_pb2.DeviceCommandDeviceOnResponse(
            success=common_response_pb2.Success()
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return success_response

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(endpoint_pb2_grpc, "DeviceCommandDeviceOnServiceStub", _StubFactory):
            await api.send_command(
                DeviceCommand.on(
                    hub_id="hub-1",
                    device_id="dev-1",
                    device_type="relay",
                    channels=[1],
                )
            )

        assert len(captured) == 1
        request = captured[0]
        assert request.hub_id == "hub-1"
        assert request.device_id == "dev-1"
        assert request.device_type.WhichOneof("type") == "relay"
        assert list(request.channels) == [1]

    @pytest.mark.asyncio
    async def test_device_off_failure_raises(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_device_off import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = self._make_api()
        failure_response = response_pb2.DeviceCommandDeviceOffResponse(
            failure=response_pb2.DeviceCommandDeviceOffResponse.Failure(
                hub_offline=common_response_pb2.Error(),
            )
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = AsyncMock(return_value=failure_response)

        with (
            patch.object(endpoint_pb2_grpc, "DeviceCommandDeviceOffServiceStub", _StubFactory),
            pytest.raises(DeviceCommandError, match="hub_offline"),
        ):
            await api.send_command(
                DeviceCommand.off(
                    hub_id="hub-1",
                    device_id="dev-1",
                    device_type="socket",
                    channels=[1],
                )
            )

    @pytest.mark.asyncio
    async def test_brightness_sends_absolute_percentage(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_brightness import (
            endpoint_pb2_grpc,
            request_pb2,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        success_response = response_pb2.DeviceCommandBrightnessResponse(
            success=common_response_pb2.Success()
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return success_response

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(endpoint_pb2_grpc, "DeviceCommandBrightnessServiceStub", _StubFactory):
            await api.send_command(
                DeviceCommand.set_brightness(
                    hub_id="hub-1",
                    device_id="dev-1",
                    device_type="light_switch_dimmer",
                    brightness=42,
                    channels=[1],
                )
            )

        assert len(captured) == 1
        request = captured[0]
        assert request.brightness_in_percentage == 42
        absolute = request_pb2.DeviceCommandBrightnessRequest.BRIGHTNESS_TYPE_ABSOLUTE
        assert request.brightness_type == absolute
        assert request.device_type.WhichOneof("type") == "light_switch_dimmer"

    @pytest.mark.asyncio
    async def test_brightness_without_value_raises(self) -> None:
        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = self._make_api()
        cmd = DeviceCommand(
            action="brightness",
            hub_id="h1",
            device_id="d1",
            device_type="light_switch_dimmer",
            channels=[1],
            brightness=None,
        )
        with pytest.raises(DeviceCommandError, match="brightness"):
            await api.send_command(cmd)


class TestGetDevicesSnapshot:
    @pytest.mark.asyncio
    async def test_get_devices_snapshot_success(self) -> None:
        mock_client = MagicMock()
        mock_channel = MagicMock()
        mock_client._get_channel.return_value = mock_channel
        mock_client._session.get_call_metadata.return_value = []

        api = DevicesApi(mock_client)

        # Build a mock device to be returned in snapshot
        mock_light_device = MagicMock()
        mock_light_device.WhichOneof.return_value = "hub_device"
        mock_light_device.hub_device.common_device.profile.id = "dev-1"
        mock_light_device.hub_device.common_device.profile.name = "Sensor"
        mock_light_device.hub_device.common_device.profile.room_id = ""
        mock_light_device.hub_device.common_device.profile.group_id = ""
        mock_light_device.hub_device.common_device.profile.malfunctions = 0
        mock_light_device.hub_device.common_device.profile.bypassed = False
        mock_light_device.hub_device.common_device.profile.states = []
        mock_light_device.hub_device.common_device.profile.statuses = []
        mock_light_device.hub_device.common_device.hub_id = "hub-1"
        mock_light_device.hub_device.common_device.object_type.WhichOneof.return_value = (
            "door_protect"
        )

        # Build the snapshot message
        mock_msg = MagicMock()
        mock_msg.HasField.side_effect = lambda field: field == "success"
        mock_msg.success.WhichOneof.return_value = "snapshot"
        mock_msg.success.snapshot.light_devices = [mock_light_device]

        # Async iterator for stream
        async def _aiter(*args: object, **kwargs: object) -> AsyncGenerator[MagicMock]:
            yield mock_msg

        mock_stub_instance = MagicMock()
        mock_stub_instance.execute.return_value = _aiter()
        mock_stub_class = MagicMock(return_value=mock_stub_instance)

        mock_request_pb2 = MagicMock()
        mock_grpc_module = MagicMock(StreamLightDevicesServiceStub=mock_stub_class)

        with patch.dict(
            "sys.modules",
            {
                "v3.mobilegwsvc.service.stream_light_devices.endpoint_pb2_grpc": mock_grpc_module,
                "v3.mobilegwsvc.service.stream_light_devices.request_pb2": mock_request_pb2,
                "v3.mobilegwsvc.service.stream_light_devices": MagicMock(
                    endpoint_pb2_grpc=mock_grpc_module,
                    request_pb2=mock_request_pb2,
                ),
            },
        ):
            devices = await api.get_devices_snapshot("space-1")

        assert len(devices) == 1
        assert devices[0].id == "dev-1"

    @pytest.mark.asyncio
    async def test_get_devices_snapshot_failure_message(self) -> None:
        mock_client = MagicMock()
        mock_channel = MagicMock()
        mock_client._get_channel.return_value = mock_channel
        mock_client._session.get_call_metadata.return_value = []

        api = DevicesApi(mock_client)

        # Build a failure message
        mock_msg = MagicMock()
        mock_msg.HasField.side_effect = lambda field: field == "failure"

        async def _aiter(*args: object, **kwargs: object) -> AsyncGenerator[MagicMock]:
            yield mock_msg

        mock_stub_instance = MagicMock()
        mock_stub_instance.execute.return_value = _aiter()
        mock_stub_class = MagicMock(return_value=mock_stub_instance)

        mock_request_pb2 = MagicMock()
        mock_grpc_module = MagicMock(StreamLightDevicesServiceStub=mock_stub_class)

        package = "v3.mobilegwsvc.service.stream_light_devices"
        with (
            patch.dict(
                "sys.modules",
                {
                    f"{package}.endpoint_pb2_grpc": mock_grpc_module,
                    f"{package}.request_pb2": mock_request_pb2,
                    package: MagicMock(
                        endpoint_pb2_grpc=mock_grpc_module,
                        request_pb2=mock_request_pb2,
                    ),
                },
            ),
            pytest.raises(RuntimeError, match="refused"),
        ):
            await api.get_devices_snapshot("space-1")

    @pytest.mark.asyncio
    async def test_get_devices_snapshot_update_message_ignored(self) -> None:
        """Success messages that are 'update' type (not snapshot) are not counted."""
        mock_client = MagicMock()
        mock_channel = MagicMock()
        mock_client._get_channel.return_value = mock_channel
        mock_client._session.get_call_metadata.return_value = []

        api = DevicesApi(mock_client)

        # First message is an 'update' (not snapshot), second is snapshot
        mock_msg_update = MagicMock()
        mock_msg_update.HasField.side_effect = lambda field: field == "success"
        mock_msg_update.success.WhichOneof.return_value = "update"

        mock_msg_snapshot = MagicMock()
        mock_msg_snapshot.HasField.side_effect = lambda field: field == "success"
        mock_msg_snapshot.success.WhichOneof.return_value = "snapshot"
        mock_msg_snapshot.success.snapshot.light_devices = []

        async def _aiter(*args: object, **kwargs: object) -> AsyncGenerator[MagicMock]:
            yield mock_msg_update
            yield mock_msg_snapshot

        mock_stub_instance = MagicMock()
        mock_stub_instance.execute.return_value = _aiter()
        mock_stub_class = MagicMock(return_value=mock_stub_instance)

        mock_request_pb2 = MagicMock()
        mock_grpc_module = MagicMock(StreamLightDevicesServiceStub=mock_stub_class)

        with patch.dict(
            "sys.modules",
            {
                "v3.mobilegwsvc.service.stream_light_devices.endpoint_pb2_grpc": mock_grpc_module,
                "v3.mobilegwsvc.service.stream_light_devices.request_pb2": mock_request_pb2,
                "v3.mobilegwsvc.service.stream_light_devices": MagicMock(
                    endpoint_pb2_grpc=mock_grpc_module,
                    request_pb2=mock_request_pb2,
                ),
            },
        ):
            devices = await api.get_devices_snapshot("space-1")

        assert devices == []


def _make_stream_patch_modules(aiter_fn: object) -> dict[str, object]:
    """Build the sys.modules patch dict for stream_light_devices."""
    mock_stub_instance = MagicMock()
    mock_stub_instance.execute.return_value = aiter_fn()
    mock_stub_class = MagicMock(return_value=mock_stub_instance)
    mock_request_pb2 = MagicMock()
    mock_grpc_module = MagicMock(StreamLightDevicesServiceStub=mock_stub_class)
    return {
        "v3.mobilegwsvc.service.stream_light_devices.endpoint_pb2_grpc": mock_grpc_module,
        "v3.mobilegwsvc.service.stream_light_devices.request_pb2": mock_request_pb2,
        "v3.mobilegwsvc.service.stream_light_devices": MagicMock(
            endpoint_pb2_grpc=mock_grpc_module,
            request_pb2=mock_request_pb2,
        ),
    }


class TestStartDeviceStream:
    """Tests for DevicesApi.start_device_stream."""

    def _make_api(self) -> DevicesApi:
        mock_client = MagicMock()
        mock_client._get_channel.return_value = MagicMock()
        mock_client._session.get_call_metadata.return_value = []
        return DevicesApi(mock_client)

    @pytest.mark.asyncio
    async def test_snapshot_calls_on_devices_snapshot(self) -> None:
        """Initial snapshot triggers on_devices_snapshot callback."""
        api = self._make_api()
        mock_light_device = _make_light_device_mock("dev-1")

        mock_msg = MagicMock()
        mock_msg.HasField.side_effect = lambda field: field == "success"
        mock_msg.success.WhichOneof.return_value = "snapshot"
        mock_msg.success.snapshot.light_devices = [mock_light_device]

        # Stream yields snapshot then stops; sleep raises CancelledError to exit the loop.
        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield mock_msg

        snapshot_received: list[tuple[list[Device], bool]] = []
        status_received: list[tuple[str, str, dict]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            snapshot_received.append((devices, complete))

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            status_received.append((device_id, status_name, data))

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        assert len(snapshot_received) == 1
        devices, complete = snapshot_received[0]
        assert len(devices) == 1
        assert devices[0].id == "dev-1"
        # The stream's leading snapshot is the space's complete device list —
        # the flag the coordinator's membership resync keys off (#422).
        assert complete is True
        assert status_received == []

    @pytest.mark.asyncio
    async def test_status_update_add_calls_on_status_update(self) -> None:
        """Status ADD update triggers on_status_update with correct args."""
        api = self._make_api()

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        single_update = MagicMock()
        single_update.WhichOneof.return_value = "status_update"
        single_update.device_id.hub_light_device_id.device_id = "dev-42"
        single_update.status_update.status.WhichOneof.return_value = "door_opened"
        single_update.status_update.update_type = 1  # ADD

        update_msg.success.updates.updates = [single_update]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        status_received: list[tuple[str, str, dict]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pass

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            status_received.append((device_id, status_name, data))

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        assert len(status_received) == 1
        device_id, status_name, data = status_received[0]
        assert device_id == "dev-42"
        assert status_name == "door_opened"
        assert data == {"op": 1}

    @pytest.mark.asyncio
    async def test_status_update_remove_calls_on_status_update(self) -> None:
        """Status REMOVE update triggers on_status_update with op=3."""
        api = self._make_api()

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        single_update = MagicMock()
        single_update.WhichOneof.return_value = "status_update"
        single_update.device_id.hub_light_device_id.device_id = "dev-99"
        single_update.status_update.status.WhichOneof.return_value = "motion_detected"
        single_update.status_update.update_type = 3  # REMOVE

        update_msg.success.updates.updates = [single_update]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        status_received: list[tuple[str, str, dict]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pass

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            status_received.append((device_id, status_name, data))

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        assert len(status_received) == 1
        _, _, data = status_received[0]
        assert data["op"] == 3

    @pytest.mark.asyncio
    async def test_status_update_temperature_preserves_numeric_value(self) -> None:
        """Temperature updates must forward the actual reading, not boolean True."""
        api = self._make_api()

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        single_update = MagicMock()
        single_update.WhichOneof.return_value = "status_update"
        single_update.device_id.hub_light_device_id.device_id = "dev-temp"
        single_update.status_update.status.WhichOneof.return_value = "temperature"
        single_update.status_update.status.temperature.value = 19
        single_update.status_update.update_type = 2  # UPDATE

        update_msg.success.updates.updates = [single_update]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        status_received: list[tuple[str, str, dict]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pass

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            status_received.append((device_id, status_name, data))

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        assert len(status_received) == 1
        _, status_name, data = status_received[0]
        assert status_name == "temperature"
        assert data == {"op": 2, "value": 19}

    @pytest.mark.asyncio
    async def test_status_update_transmitter_status_forwards_alert_and_type(self) -> None:
        """transmitter_status updates must forward is_alert + alarm_type, not boolean True."""
        api = self._make_api()

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        single_update = MagicMock()
        single_update.WhichOneof.return_value = "status_update"
        single_update.device_id.hub_light_device_id.device_id = "dev-tr"
        single_update.status_update.status.WhichOneof.return_value = "transmitter_status"
        single_update.status_update.status.transmitter_status.is_alert = True
        single_update.status_update.status.transmitter_status.type = 1  # INTRUSION
        single_update.status_update.update_type = 2  # UPDATE

        update_msg.success.updates.updates = [single_update]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        status_received: list[tuple[str, str, dict]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pass

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            status_received.append((device_id, status_name, data))

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        assert len(status_received) == 1
        _, status_name, data = status_received[0]
        assert status_name == "transmitter_status"
        assert data["op"] == 2
        assert data["is_alert"] is True
        assert data["alarm_type"] == "intrusion"

    @pytest.mark.asyncio
    async def test_snapshot_update_calls_on_devices_snapshot(self) -> None:
        """snapshot_update in Updates triggers on_devices_snapshot."""
        api = self._make_api()
        mock_light_device = _make_light_device_mock("dev-77")

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        single_update = MagicMock()
        single_update.WhichOneof.return_value = "snapshot_update"
        single_update.snapshot_update.update_type = 2  # UPDATE
        single_update.snapshot_update.light_device = mock_light_device

        update_msg.success.updates.updates = [single_update]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        snapshot_received: list[tuple[list, bool]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            snapshot_received.append((devices, complete))

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            pass

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        assert len(snapshot_received) == 1
        devices, complete = snapshot_received[0]
        assert devices[0].id == "dev-77"
        # A single-device refresh is NOT a complete space list — it must never
        # trigger the coordinator's membership resync (#422).
        assert complete is False

    @pytest.mark.asyncio
    async def test_snapshot_update_remove_reaches_on_device_removed(self) -> None:
        """The stream loop threads `on_device_removed` through to
        `_handle_update`: a REMOVE update ends in the removal callback,
        not in a merge (#422)."""
        api = self._make_api()

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        single_update = MagicMock()
        single_update.WhichOneof.return_value = "snapshot_update"
        single_update.snapshot_update.update_type = 3  # UPDATE_TYPE_REMOVE
        single_update.device_id.hub_light_device_id.device_id = "dev-gone"

        update_msg.success.updates.updates = [single_update]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        removed: list[str] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pytest.fail("REMOVE must not merge")

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            pytest.fail("REMOVE is not a status update")

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream(
                "space-1", on_snap, on_status, on_device_removed=removed.append
            )
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        assert removed == ["dev-gone"]

    @pytest.mark.asyncio
    async def test_failure_message_reconnects(self) -> None:
        """A failure message breaks the inner loop and triggers a reconnect sleep."""
        api = self._make_api()

        failure_msg = MagicMock()
        failure_msg.HasField.side_effect = lambda field: field == "failure"

        call_count = 0

        async def _aiter() -> AsyncGenerator[MagicMock]:
            nonlocal call_count
            call_count += 1
            yield failure_msg

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pass

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            pass

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            # Make the second sleep raise CancelledError to stop the loop
            mock_sleep.side_effect = [None, asyncio.CancelledError()]
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=5.0)

        # At least one reconnect sleep occurred
        assert mock_sleep.call_count >= 1

    @pytest.mark.asyncio
    async def test_returns_asyncio_task(self) -> None:
        """start_device_stream returns a running asyncio.Task."""
        api = self._make_api()

        async def _aiter() -> AsyncGenerator[MagicMock]:
            # Yield nothing; infinite loop will sleep
            return
            yield  # make this an async generator

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pass

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            pass

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            assert isinstance(task, asyncio.Task)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @pytest.mark.asyncio
    async def test_snapshot_parse_exception_isolates_bad_device(self) -> None:
        """A device that explodes during parse must not kill the snapshot.

        Regression guard for the #119 family: before the per-device guard
        was added, a TypeError raised parsing one device's `_parse_statuses`
        bubbled out of `_run_stream`, triggered the outer except, and put
        the stream into exponential-backoff reconnect — the symptom
        @Permudious saw 21 times in a row. The surviving devices must
        still reach `on_devices_snapshot` and the stream must keep its
        backoff baseline (no `asyncio.sleep` between iterations of the
        same connection).
        """
        api = self._make_api()
        good_a = _make_light_device_mock("dev-good-a")
        bad = _make_light_device_mock("dev-bad")
        good_b = _make_light_device_mock("dev-good-b")

        # Make `bad` raise during parsing. Using WhichOneof so the failure
        # mirrors a real proto-shape mismatch surfaced at attribute access.
        bad.WhichOneof.side_effect = TypeError(
            "int() argument must be a string, a bytes-like object or a real number"
        )

        mock_msg = MagicMock()
        mock_msg.HasField.side_effect = lambda field: field == "success"
        mock_msg.success.WhichOneof.return_value = "snapshot"
        mock_msg.success.snapshot.light_devices = [good_a, bad, good_b]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield mock_msg

        snapshot_received: list[list[Device]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            snapshot_received.append(devices)

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            pass

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        # Snapshot delivered exactly once, containing only the survivors —
        # the bad device is dropped, not the whole batch.
        assert len(snapshot_received) == 1
        ids = [d.id for d in snapshot_received[0]]
        assert ids == ["dev-good-a", "dev-good-b"]

    @pytest.mark.asyncio
    async def test_status_update_exception_isolates_bad_update(self) -> None:
        """A single bad status update must not drop the rest of the batch.

        Same #119 hardening, exercised on the `updates` path: one update
        whose payload-build raises (e.g. an enum field that's actually a
        sub-message) must be skipped without killing the inner loop or
        the surrounding stream task.
        """
        api = self._make_api()

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        good_a = MagicMock()
        good_a.WhichOneof.return_value = "status_update"
        good_a.device_id.hub_light_device_id.device_id = "dev-good-a"
        good_a.status_update.status.WhichOneof.return_value = "door_opened"
        good_a.status_update.update_type = 1

        bad = MagicMock()
        bad.WhichOneof.return_value = "status_update"
        bad.device_id.hub_light_device_id.device_id = "dev-bad"
        bad.status_update.status.WhichOneof.side_effect = TypeError("boom")
        bad.status_update.update_type = 2

        good_b = MagicMock()
        good_b.WhichOneof.return_value = "status_update"
        good_b.device_id.hub_light_device_id.device_id = "dev-good-b"
        good_b.status_update.status.WhichOneof.return_value = "motion_detected"
        good_b.status_update.update_type = 2

        update_msg.success.updates.updates = [good_a, bad, good_b]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        status_received: list[tuple[str, str, dict]] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            pass

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            status_received.append((device_id, status_name, data))

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        ids = [device_id for device_id, _, _ in status_received]
        assert ids == ["dev-good-a", "dev-good-b"]

    @pytest.mark.asyncio
    async def test_snapshot_update_parse_exception_is_isolated(self) -> None:
        """A bad snapshot_update is dropped without crashing the stream."""
        api = self._make_api()
        bad = _make_light_device_mock("dev-bad")
        bad.WhichOneof.side_effect = TypeError("boom")

        update_msg = MagicMock()
        update_msg.HasField.side_effect = lambda field: field == "success"
        update_msg.success.WhichOneof.return_value = "updates"

        single_update = MagicMock()
        single_update.WhichOneof.return_value = "snapshot_update"
        single_update.snapshot_update.light_device = bad

        update_msg.success.updates.updates = [single_update]

        async def _aiter() -> AsyncGenerator[MagicMock]:
            yield update_msg

        snapshot_received: list[list] = []

        def on_snap(devices: list, *, complete: bool = False) -> None:
            snapshot_received.append(devices)

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            pass

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        # The bad snapshot_update is dropped without firing the callback
        # and without raising out of _run_stream. Before the per-update
        # guard, the parse exception bubbled out of the inner async-for
        # loop and hit the outer `except Exception` reconnect-backoff —
        # 21 occurrences in @Permudious's log. After the guard, the
        # update is silently skipped and the inner loop continues.
        assert snapshot_received == []


def _build_synthetic_snapshot_bytes() -> bytes:
    """Build a realistic multi-device snapshot serialised to wire bytes.

    Crucially includes a `video_edge_channel` device with
    `wifi_signal_level_status` — the exact shape that crashed beta.5
    on @Permudious's MotionCam Video Doorbell (#119). If a future
    regression on `_parse_statuses` re-introduces an `int(sub_message)`
    or similar wrong-shape access, the replay test (which deserialises
    these bytes through the real `StreamLightDevicesResponse` proto)
    fails before the beta hits any user.
    """
    from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels import (  # noqa: PLC0415
        object_type_pb2,
    )
    from v3.mobilegwsvc.commonmodels.hub.device.light import (  # noqa: PLC0415
        light_common_hub_device_pb2,
        light_hub_device_pb2,
    )
    from v3.mobilegwsvc.commonmodels.space.device.light import (  # noqa: PLC0415
        light_device_pb2,
        light_device_profile_pb2,
        light_device_status_pb2,
    )
    from v3.mobilegwsvc.commonmodels.video.videoedge.light import (  # noqa: PLC0415
        light_video_edge_pb2,
    )
    from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
        response_pb2,
    )

    lds = light_device_status_pb2.LightDeviceStatus

    # hub_device with a healthy mix of sub-message statuses — every
    # branch in `_parse_statuses` that touches a sub-message must
    # survive end-to-end serialisation here.
    hub_obj_type = object_type_pb2.ObjectType()
    hub_obj_type.motion_protect.SetInParent()
    hub_device = light_hub_device_pb2.LightHubDevice(
        common_device=light_common_hub_device_pb2.LightCommonHubDevice(
            profile=light_device_profile_pb2.LightDeviceProfile(
                id="dev-hub-1",
                name="Living Room Motion",
                statuses=[
                    lds(battery=lds.Battery(charge_level_percentage=88, battery_state=1)),
                    lds(signal_strength=lds.SignalStrength(device_signal_level=4)),
                    lds(temperature=lds.ValueStatus(value=22)),
                    lds(door_opened=lds.Simple()),
                ],
            ),
            object_type=hub_obj_type,
            hub_id="hub-1",
        )
    )

    # video_edge_channel — the #119 path. Wifi signal status is the
    # sub-message wrapping the enum, surfaced via the v3 video edge.
    video_doorbell = light_video_edge_pb2.LightVideoEdgeChannel(
        profile=light_device_profile_pb2.LightDeviceProfile(
            id="dev-doorbell-1",
            name="Front Door",
            statuses=[
                lds(
                    wifi_signal_level_status=lds.WifiSignalLevelStatus(
                        wifi_signal_level=4  # WIFI_SIGNAL_LEVEL_STRONG
                    )
                ),
                lds(signal_strength=lds.SignalStrength(device_signal_level=4)),
            ],
        ),
        video_edge_channel_properties=light_video_edge_pb2.LightVideoEdgeChannel.VideoEdgeChannelProperties(
            video_edge_type=5  # VIDEO_EDGE_DOORBELL
        ),
    )

    snapshot = response_pb2.StreamLightDevicesResponse(
        success=response_pb2.StreamLightDevicesResponse.Success(
            snapshot=response_pb2.StreamLightDevicesResponse.Success.Snapshot(
                light_devices=[
                    light_device_pb2.LightDevice(hub_device=hub_device),
                    light_device_pb2.LightDevice(video_edge_channel=video_doorbell),
                ]
            )
        )
    )
    return snapshot.SerializeToString()


class TestSnapshotReplay:
    """End-to-end replay of serialised `StreamLightDevicesResponse` bytes.

    Mitigation 3 of the #119 hardening: a synthetic snapshot is built
    from real protos, round-tripped through wire bytes, and fed into
    `start_device_stream`. Any latent wrong-shape parser bug (the same
    class as the original `int(sub_message)` bug) fires as a parse
    error in this test before a user beta surfaces it.

    `tests/fixtures/*.bin` files captured from real installs are also
    replayed automatically; new captures drop in without test changes.
    """

    def _make_api(self) -> DevicesApi:
        mock_client = MagicMock()
        mock_client._get_channel.return_value = MagicMock()
        mock_client._session.get_call_metadata.return_value = []
        return DevicesApi(mock_client)

    async def _replay(self, payload: bytes) -> list[Device]:
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            response_pb2,
        )

        api = self._make_api()
        msg = response_pb2.StreamLightDevicesResponse()
        msg.ParseFromString(payload)

        async def _aiter() -> AsyncGenerator[object]:
            yield msg

        devices_seen: list[Device] = []

        def on_snap(devices: list[Device], *, complete: bool = False) -> None:
            devices_seen.extend(devices)

        def on_status(device_id: str, status_name: str, data: dict) -> None:
            pass

        with (
            patch.dict("sys.modules", _make_stream_patch_modules(_aiter)),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_sleep.side_effect = asyncio.CancelledError()
            task = await api.start_device_stream("space-1", on_snap, on_status)
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        return devices_seen

    @pytest.mark.asyncio
    async def test_synthetic_snapshot_parses_all_devices(self) -> None:
        payload = _build_synthetic_snapshot_bytes()
        devices = await self._replay(payload)

        ids = sorted(d.id for d in devices)
        assert ids == ["dev-doorbell-1", "dev-hub-1"]

        hub = next(d for d in devices if d.id == "dev-hub-1")
        # Sub-message statuses must have round-tripped cleanly. If
        # _parse_statuses regressed on any of these branches, the
        # corresponding key would be missing or the parse would have
        # raised inside the per-device guard.
        assert hub.statuses.get("temperature") == 22
        assert hub.statuses.get("signal_strength") == "Strong"
        assert hub.statuses.get("door_opened") is True
        assert hub.battery is not None
        assert hub.battery.level == 88

        doorbell = next(d for d in devices if d.id == "dev-doorbell-1")
        # #119 regression guard: the wifi_signal_level lives one
        # message deeper than the oneof tag.
        assert doorbell.device_type == "video_edge_doorbell"
        assert doorbell.statuses.get("wifi_signal_level") == 4
        assert doorbell.statuses.get("signal_strength") == "Strong"

    @pytest.mark.asyncio
    async def test_fixture_files_round_trip(self) -> None:
        """Replay every captured `tests/fixtures/*.bin` snapshot.

        Skips cleanly when no fixtures are present so CI stays green
        before the first capture is committed. The point is that when
        @Permudious (or any future reporter) shares a binary capture,
        dropping it into `tests/fixtures/` adds regression coverage
        with zero glue code.
        """
        fixtures_dir = Path(__file__).resolve().parent.parent / "fixtures"
        bin_files = sorted(fixtures_dir.glob("*.bin"))
        if not bin_files:
            pytest.skip("No captured fixtures yet — drop *.bin into tests/fixtures/")

        for path in bin_files:
            payload = path.read_bytes()
            # We don't assert specific device counts or ids — every
            # install has a different fleet — only that the parser
            # doesn't blow up and produces at least one Device. An
            # empty list usually means the snapshot was a failure
            # message or a no-op, not the parser-coverage we want.
            devices = await self._replay(payload)
            assert isinstance(devices, list), f"Fixture {path.name} did not yield a list"
            assert devices, f"Fixture {path.name} produced no devices — wrong capture?"


class TestProtoHelpers:
    """Tests for raw protobuf encoding helpers."""

    def test_encode_string_field(self) -> None:
        result = _encode_string_field(1, "hello")
        # tag = (1 << 3) | 2 = 0x0a, length = 5, then "hello"
        assert result == b"\x0a\x05hello"

    def test_encode_string_field_field2(self) -> None:
        result = _encode_string_field(2, "abc")
        # tag = (2 << 3) | 2 = 0x12, length = 3
        assert result == b"\x12\x03abc"

    def test_encode_varint_field(self) -> None:
        result = _encode_varint_field(3, 2)
        # tag = (3 << 3) | 0 = 0x18, value = 2
        assert result == b"\x18\x02"

    def test_encode_varint_field_value_zero(self) -> None:
        result = _encode_varint_field(3, 0)
        assert result == b"\x18\x00"


class TestCapturePhotoV2:
    """Tests for DevicesApi.capture_photo using v2 PhotoOnDemandService."""

    def _make_api(self) -> DevicesApi:
        mock_client = MagicMock()
        mock_client._get_channel.return_value = MagicMock()
        mock_client._session.get_call_metadata.return_value = []
        return DevicesApi(mock_client)

    @pytest.mark.asyncio
    async def test_capture_photo_success_returns_device_id(self) -> None:
        """Success response (0x0a prefix) returns device_id."""
        api = self._make_api()

        mock_method = AsyncMock(return_value=b"\x0a\x00")
        api._client._get_channel.return_value.unary_unary.return_value = mock_method

        result = await api.capture_photo("hub-1", "dev-1", "motion_cam")

        assert result == "dev-1"

    @pytest.mark.asyncio
    async def test_capture_photo_failure_response_returns_none(self) -> None:
        """Non-success response (0x12 prefix = error field) returns None."""
        api = self._make_api()

        mock_method = AsyncMock(return_value=b"\x12\x05error")
        api._client._get_channel.return_value.unary_unary.return_value = mock_method

        result = await api.capture_photo("hub-1", "dev-1", "motion_cam")

        assert result is None

    @pytest.mark.asyncio
    async def test_capture_photo_empty_response_returns_none(self) -> None:
        """Empty response returns None."""
        api = self._make_api()

        mock_method = AsyncMock(return_value=b"")
        api._client._get_channel.return_value.unary_unary.return_value = mock_method

        result = await api.capture_photo("hub-1", "dev-1", "motion_cam_outdoor")

        assert result is None

    @pytest.mark.asyncio
    async def test_capture_photo_exception_returns_none(self) -> None:
        """gRPC exception returns None without raising."""
        api = self._make_api()

        mock_method = AsyncMock(side_effect=Exception("gRPC error"))
        api._client._get_channel.return_value.unary_unary.return_value = mock_method

        result = await api.capture_photo("hub-1", "dev-1", "motion_cam_phod")

        assert result is None

    @pytest.mark.asyncio
    async def test_capture_photo_uses_correct_grpc_path(self) -> None:
        """Correct v2 gRPC service path is used."""
        api = self._make_api()

        mock_method = AsyncMock(return_value=b"\x0a\x00")
        mock_channel = api._client._get_channel.return_value
        mock_channel.unary_unary.return_value = mock_method

        await api.capture_photo("hub-1", "dev-1", "motion_cam")

        called_path = mock_channel.unary_unary.call_args[0][0]
        assert "PhotoOnDemandService/capturePhoto" in called_path
        assert "v2" in called_path

    @pytest.mark.asyncio
    async def test_capture_photo_device_type_mapping(self) -> None:
        """Outdoor cameras map to v2 device type 2."""
        api = self._make_api()

        captured_request: list[bytes] = []

        async def _capture(request_bytes: bytes, **kwargs: object) -> bytes:
            captured_request.append(request_bytes)
            return b"\x0a\x00"

        mock_channel = api._client._get_channel.return_value
        mock_channel.unary_unary.return_value = _capture

        await api.capture_photo("hub-1", "dev-1", "motion_cam_outdoor")

        # The request bytes should contain varint 2 for outdoor type
        request = captured_request[0]
        # Find field 3 (varint): tag = (3<<3)|0 = 0x18
        idx = request.find(b"\x18")
        assert idx != -1
        assert request[idx + 1] == 2  # device type 2 for outdoor

    @pytest.mark.asyncio
    async def test_capture_photo_outdoor_two_four_phod_sends_outdoor_type(self) -> None:
        """The Outdoor 2/4 PhOD must be announced as outdoor, not indoor (#499).

        It used to fall through the map to MOTION_CAM, so the hub was told an
        outdoor detector was an indoor one and rejected the capture.
        """
        api = self._make_api()

        captured_request: list[bytes] = []

        async def _capture(request_bytes: bytes, **kwargs: object) -> bytes:
            captured_request.append(request_bytes)
            return b"\x0a\x00"

        mock_channel = api._client._get_channel.return_value
        mock_channel.unary_unary.return_value = _capture

        await api.capture_photo("hub-1", "dev-1", "motion_cam_outdoor_two_four_phod")

        request = captured_request[0]
        idx = request.find(b"\x18")
        assert idx != -1
        assert request[idx + 1] == 2, "Outdoor 2/4 PhOD must send MOTION_CAM_OUTDOOR"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "family",
        ["motion_cam_superior_phod", "motion_cam_s_phod", "motion_cam_s_phod_am", "motion_cam_g3"],
    )
    async def test_capture_photo_indoor_phod_families_send_indoor_type(self, family: str) -> None:
        """These families go out as MOTION_CAM, as the Ajax app sends them (#472)."""
        api = self._make_api()

        captured_request: list[bytes] = []

        async def _capture(request_bytes: bytes, **kwargs: object) -> bytes:
            captured_request.append(request_bytes)
            return b"\x0a\x00"

        mock_channel = api._client._get_channel.return_value
        mock_channel.unary_unary.return_value = _capture

        await api.capture_photo("hub-1", "dev-1", family)

        request = captured_request[0]
        idx = request.find(b"\x18")
        assert idx != -1
        assert request[idx + 1] == 1, f"{family} must send MOTION_CAM"

    def test_every_phod_family_has_an_explicit_v2_device_type(self) -> None:
        """No family carrying `is_phod` may rely on the fallback (#499).

        The capture button is created from the handler registry's `is_phod`
        flag, but the wire request needs a v2 DeviceType from a separate table.
        Widening the registry without widening the table is what shipped a
        button that always failed, so the two are pinned together here.
        """
        from custom_components.aegis_ajax import device_handlers
        from custom_components.aegis_ajax.api.devices import PHOD_V2_DEVICE_TYPES
        from custom_components.aegis_ajax.api.models import Device
        from custom_components.aegis_ajax.const import DeviceState

        def _device(device_type: str) -> Device:
            return Device(
                id="device-1",
                hub_id="hub-1",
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

        phod_families = {
            device_type
            for device_type in device_handlers._DEVICE_HANDLERS
            if device_handlers.capabilities_for(_device(device_type)).is_phod
        } | device_handlers.SLOW_PHOD_DEVICE_TYPES
        assert phod_families, "no PhOD families found - the registry lookup broke"
        unmapped = phod_families - set(PHOD_V2_DEVICE_TYPES)
        assert not unmapped, (
            f"families expose a capture button but have no v2 DeviceType: {sorted(unmapped)}"
        )


class TestSetPhotoOnDemandMode:
    """Tests for DevicesApi.set_photo_on_demand_mode (DeviceCommandPhotoOnDemandModeService)."""

    def _make_api(self) -> DevicesApi:
        mock_client = MagicMock()
        mock_client._get_channel.return_value = MagicMock()
        mock_client._session.get_call_metadata.return_value = []
        return DevicesApi(mock_client)

    @pytest.mark.asyncio
    async def test_requires_at_least_one_channel(self) -> None:
        """Calling without either argument raises DeviceCommandError."""
        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = self._make_api()
        with pytest.raises(DeviceCommandError, match="user_enabled"):
            await api.set_photo_on_demand_mode("hub-1")

    @pytest.mark.asyncio
    async def test_user_only_sends_single_call(self) -> None:
        """Setting only user_enabled fires exactly one gRPC execute."""
        api = self._make_api()
        stub = MagicMock()
        stub.execute = AsyncMock(return_value=MagicMock(HasField=MagicMock(return_value=False)))

        with patch(
            "v3.mobilegwsvc.service.device_command_photo_on_demand_mode.endpoint_pb2_grpc.DeviceCommandPhotoOnDemandModeServiceStub",
            return_value=stub,
        ):
            await api.set_photo_on_demand_mode("hub-XYZ", user_enabled=True)

        assert stub.execute.await_count == 1
        sent = stub.execute.await_args_list[0].args[0]
        assert sent.hub_id == "hub-XYZ"
        # USER_ENABLE = 2; field name on the oneof tracks WhichOneof:
        assert sent.WhichOneof("additional_param") == "photo_on_demand_mode_user"
        assert sent.photo_on_demand_mode_user == 2

    @pytest.mark.asyncio
    async def test_scenario_disable_sends_correct_enum(self) -> None:
        api = self._make_api()
        stub = MagicMock()
        stub.execute = AsyncMock(return_value=MagicMock(HasField=MagicMock(return_value=False)))

        with patch(
            "v3.mobilegwsvc.service.device_command_photo_on_demand_mode.endpoint_pb2_grpc.DeviceCommandPhotoOnDemandModeServiceStub",
            return_value=stub,
        ):
            await api.set_photo_on_demand_mode("hub-1", scenario_enabled=False)

        sent = stub.execute.await_args_list[0].args[0]
        assert sent.WhichOneof("additional_param") == "photo_on_demand_mode_scenario"
        # SCENARIO_DISABLE = 1
        assert sent.photo_on_demand_mode_scenario == 1

    @pytest.mark.asyncio
    async def test_both_channels_send_two_calls(self) -> None:
        api = self._make_api()
        stub = MagicMock()
        stub.execute = AsyncMock(return_value=MagicMock(HasField=MagicMock(return_value=False)))

        with patch(
            "v3.mobilegwsvc.service.device_command_photo_on_demand_mode.endpoint_pb2_grpc.DeviceCommandPhotoOnDemandModeServiceStub",
            return_value=stub,
        ):
            await api.set_photo_on_demand_mode("hub-1", user_enabled=True, scenario_enabled=True)

        assert stub.execute.await_count == 2
        sent_oneofs = [
            call.args[0].WhichOneof("additional_param") for call in stub.execute.await_args_list
        ]
        assert sent_oneofs == ["photo_on_demand_mode_user", "photo_on_demand_mode_scenario"]

    @pytest.mark.asyncio
    async def test_failure_response_raises(self) -> None:
        """A gRPC response with .failure set raises DeviceCommandError with the error name."""
        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = self._make_api()
        failure = MagicMock()
        failure.WhichOneof.return_value = "bad_request"
        response = MagicMock()
        response.HasField.return_value = True
        response.failure = failure
        stub = MagicMock()
        stub.execute = AsyncMock(return_value=response)

        with (
            patch(
                "v3.mobilegwsvc.service.device_command_photo_on_demand_mode.endpoint_pb2_grpc.DeviceCommandPhotoOnDemandModeServiceStub",
                return_value=stub,
            ),
            pytest.raises(DeviceCommandError, match="user.*bad_request"),
        ):
            await api.set_photo_on_demand_mode("hub-1", user_enabled=True)


class TestSmartLockProbe:
    """#206 Bug B: read-only probe of the v2 SmartLockService. beta.7 showed
    `findAllBySpace` returns success-but-empty, so beta.9 also retries with a
    bumped client-version and queries `findAllAvailableToAdd` to disambiguate a
    client-version gate from an un-enrolled lock."""

    def _make_api(self, metadata: list[tuple[str, str]] | None = None) -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = metadata if metadata is not None else []
        return DevicesApi(client)

    def _patch_stub(self, stub: MagicMock) -> contextlib.AbstractContextManager[MagicMock]:
        return patch(
            "systems.ajax.api.mobile.v2.space.smartlock."
            "smart_lock_service_endpoints_pb2_grpc.SmartLockServiceStub",
            return_value=stub,
        )

    @pytest.mark.asyncio
    async def test_probe_logs_smart_lock_ids(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging as _logging  # noqa: PLC0415

        from systems.ajax.api.mobile.v2.space.smartlock import (  # noqa: PLC0415
            find_all_by_space_pb2,
        )

        response = find_all_by_space_pb2.FindAllSmartLocksBySpaceResponse()
        sl = response.success.smart_locks.add()
        sl.id = "5_0"
        sl.details.id = "details-abc"
        sl.details.external_id = "ext-1"
        sl.details.serial_number = "SN123"

        api = self._make_api()
        stub = MagicMock()
        stub.findAllBySpace = AsyncMock(return_value=response)
        stub.findAllAvailableToAdd = AsyncMock(side_effect=RuntimeError("not exercised here"))

        with (
            caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"),
            self._patch_stub(stub),
        ):
            await api.probe_smart_locks("space-1", ["31524B92"])

        msgs = [r.message for r in caplog.records]
        assert any("hub-device lock ids=['31524B92']" in m for m in msgs)
        assert any("in_space_id=5_0" in m and "external_id=ext-1" in m for m in msgs)

    @pytest.mark.asyncio
    async def test_probe_retries_with_bumped_client_version(self) -> None:
        import logging as _logging  # noqa: PLC0415

        from systems.ajax.api.mobile.v2.space.smartlock import (  # noqa: PLC0415
            find_all_by_space_pb2,
        )

        from custom_components.aegis_ajax.api.devices import _PROBE_CLIENT_VERSION  # noqa: PLC0415
        from custom_components.aegis_ajax.const import CLIENT_VERSION  # noqa: PLC0415

        api = self._make_api(metadata=[("client-version-major", CLIENT_VERSION), ("x", "y")])
        stub = MagicMock()
        stub.findAllBySpace = AsyncMock(
            return_value=find_all_by_space_pb2.FindAllSmartLocksBySpaceResponse()
        )
        stub.findAllAvailableToAdd = AsyncMock(
            return_value=find_all_by_space_pb2.FindAllSmartLocksBySpaceResponse()
        )

        with (
            patch.object(
                _logging.getLogger("custom_components.aegis_ajax.api.devices"),
                "isEnabledFor",
                return_value=True,
            ),
            self._patch_stub(stub),
        ):
            await api.probe_smart_locks("space-1", ["31524B92"])

        # findAllBySpace called twice: baseline + bumped client-version.
        sent_versions = {
            dict(call.kwargs["metadata"])["client-version-major"]
            for call in stub.findAllBySpace.call_args_list
        }
        assert sent_versions == {CLIENT_VERSION, _PROBE_CLIENT_VERSION}
        # The unrelated metadata tuple is preserved on the bumped call.
        for call in stub.findAllBySpace.call_args_list:
            assert ("x", "y") in call.kwargs["metadata"]

    @pytest.mark.asyncio
    async def test_probe_logs_available_to_add(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging as _logging  # noqa: PLC0415

        from systems.ajax.api.mobile.v2.space.smartlock import (  # noqa: PLC0415
            find_all_available_to_add_pb2,
            find_all_by_space_pb2,
        )

        available = find_all_available_to_add_pb2.FindAllSmartLocksAvailableToAddResponse()
        entry = available.success.smart_locks.add()
        entry.smart_lock.external_id = "ext-yale-9"
        entry.smart_lock.serial_number = "SN-YALE"
        entry.addition_status = 2  # AVAILABLE_TO_ADD

        api = self._make_api()
        stub = MagicMock()
        stub.findAllBySpace = AsyncMock(
            return_value=find_all_by_space_pb2.FindAllSmartLocksBySpaceResponse()
        )
        stub.findAllAvailableToAdd = AsyncMock(return_value=available)

        with (
            caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"),
            self._patch_stub(stub),
        ):
            await api.probe_smart_locks("space-1", ["31524B92"])

        msgs = [r.message for r in caplog.records]
        assert any(
            "findAllAvailableToAdd" in m
            and "external_id=ext-yale-9" in m
            and "addition_status=2" in m
            for m in msgs
        )

    @pytest.mark.asyncio
    async def test_probe_logs_failure_error_case(self, caplog: pytest.LogCaptureFixture) -> None:
        """#206 beta.12: a `failure` response must log the inner error oneof
        (e.g. `space_armed`), not just `failure` — that sub-case decides whether
        HA-side lock control is fixable or a backend limitation."""
        import logging as _logging  # noqa: PLC0415

        from systems.ajax.api.mobile.v2.space.smartlock import (  # noqa: PLC0415
            find_all_available_to_add_pb2,
            find_all_by_space_pb2,
        )

        failed = find_all_available_to_add_pb2.FindAllSmartLocksAvailableToAddResponse()
        failed.failure.external_service_access_denied.SetInParent()

        api = self._make_api()
        stub = MagicMock()
        stub.findAllBySpace = AsyncMock(
            return_value=find_all_by_space_pb2.FindAllSmartLocksBySpaceResponse()
        )
        stub.findAllAvailableToAdd = AsyncMock(return_value=failed)

        with (
            caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"),
            self._patch_stub(stub),
        ):
            await api.probe_smart_locks("space-1", ["31524B92"])

        msgs = [r.message for r in caplog.records]
        assert any(
            "findAllAvailableToAdd" in m
            and "returned failure" in m
            and "error=external_service_access_denied" in m
            for m in msgs
        )

    @pytest.mark.asyncio
    async def test_probe_disabled_without_debug(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging as _logging  # noqa: PLC0415

        api = self._make_api()
        with caplog.at_level(_logging.INFO, logger="custom_components.aegis_ajax.api.devices"):
            await api.probe_smart_locks("space-1", ["31524B92"])
        # No gRPC call attempted, no probe output above DEBUG.
        api._client._get_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_probe_never_raises_on_error(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging as _logging  # noqa: PLC0415

        api = self._make_api()
        stub = MagicMock()
        stub.findAllBySpace = AsyncMock(side_effect=RuntimeError("boom"))
        stub.findAllAvailableToAdd = AsyncMock(side_effect=RuntimeError("boom"))
        with (
            caplog.at_level(_logging.DEBUG, logger="custom_components.aegis_ajax.api.devices"),
            self._patch_stub(stub),
        ):
            await api.probe_smart_locks("space-1", ["31524B92"])  # must not raise
        assert any("findAllBySpace" in r.message and "failed" in r.message for r in caplog.records)
        assert any(
            "findAllAvailableToAdd" in r.message and "failed" in r.message for r in caplog.records
        )


class TestDeviceStreamReconnect:
    """The persistent device stream must recreate the shared gRPC channel
    after a transport-level failure instead of reconnecting onto the same
    wedged channel forever (issue #236)."""

    @pytest.mark.asyncio
    async def test_stream_recreates_channel_after_transport_error(self) -> None:
        import grpc

        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        client.reconnect_channel = AsyncMock()
        api = DevicesApi(client)

        transient = grpc.aio.AioRpcError(
            grpc.StatusCode.UNAVAILABLE,
            grpc.aio.Metadata(),
            grpc.aio.Metadata(),
            details="",
        )

        class _FailingStream:
            def __aiter__(self) -> _FailingStream:
                return self

            async def __anext__(self) -> object:
                raise transient

        mock_stub = MagicMock()
        mock_stub.execute.return_value = _FailingStream()

        async def _stop_after_backoff(_delay: float) -> None:
            # End the otherwise-infinite reconnect loop once it backs off.
            raise asyncio.CancelledError

        with (
            patch(
                "v3.mobilegwsvc.service.stream_light_devices."
                "endpoint_pb2_grpc.StreamLightDevicesServiceStub",
                return_value=mock_stub,
            ),
            patch("asyncio.sleep", side_effect=_stop_after_backoff),
        ):
            task = await api.start_device_stream("space-1", MagicMock(), MagicMock())
            with contextlib.suppress(asyncio.CancelledError):
                await task

        client.reconnect_channel.assert_awaited_once()


class _StreamServer(endpoint_pb2_grpc.StreamLightDevicesServiceServicer):
    """Two healthy streams; the first call for space-1 ends in `status` on request."""

    def __init__(self, status: grpc.StatusCode) -> None:
        self.calls: collections.Counter[str] = collections.Counter()
        self._status = status
        self.fail = asyncio.Event()

    async def execute(self, request: Any, context: Any) -> AsyncGenerator[Any]:  # noqa: ANN401
        self.calls[request.space_id] += 1
        message = response_pb2.StreamLightDevicesResponse()
        message.success.snapshot.SetInParent()
        yield message
        if request.space_id == "space-1" and self.calls["space-1"] == 1:
            await self.fail.wait()
            await context.abort(self._status, "test")
        await asyncio.Event().wait()


class TestStreamsSharingAChannel:
    """Every space's stream runs on one gRPC channel. Uses a real local server:
    the cancellation comes from grpc closing the channel, a mock would hide it."""

    @pytest.fixture(autouse=True)
    def _allow_grpc_thread(self, socket_enabled: None) -> Generator[None]:
        # grpc.aio keeps one polling thread per process, which the Home Assistant
        # plugin reports as leaked.
        before = set(threading.enumerate())
        yield
        for thread in set(threading.enumerate()) - before:
            thread.name = f"waitpid-{thread.name}"

    @pytest.mark.parametrize(
        ("status", "sibling_calls"),
        [
            # The channel is replaced, and the other space comes back on the new one.
            (grpc.StatusCode.UNAVAILABLE, 2),
            # Ajax answered: the channel works, so the other space is left alone.
            (grpc.StatusCode.PERMISSION_DENIED, 1),
        ],
    )
    async def test_one_stream_failing_does_not_end_the_others(
        self, status: grpc.StatusCode, sibling_calls: int
    ) -> None:
        server = grpc.aio.server()
        servicer = _StreamServer(status)
        endpoint_pb2_grpc.add_StreamLightDevicesServiceServicer_to_server(servicer, server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        client = AjaxGrpcClient("a@example.com", "x")
        client._session.get_call_metadata = list
        client._open_channel = lambda: grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        await client.connect()
        api = DevicesApi(client)
        up = [asyncio.Event(), asyncio.Event()]
        with patch("custom_components.aegis_ajax.api.devices._STREAM_FIRST_BACKOFF", 0.05):
            tasks = [
                await api.start_device_stream(
                    f"space-{n}", lambda *_a, _e=event, **_k: _e.set(), MagicMock()
                )
                for n, event in enumerate(up, 1)
            ]
            try:
                async with asyncio.timeout(10):
                    for event in up:
                        await event.wait()
                        event.clear()
                    servicer.fail.set()
                    await up[0].wait()
                    if sibling_calls > 1:
                        await up[1].wait()
                assert not any(task.done() for task in tasks)
                assert servicer.calls == {"space-1": 2, "space-2": sibling_calls}
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await client.close()
                await server.stop(None)

    async def test_an_outage_warns_once(self, caplog: pytest.LogCaptureFixture) -> None:
        client = MagicMock()
        client.reconnect_channel = AsyncMock()
        client._get_channel.side_effect = ConnectionError("down")
        with (
            caplog.at_level(logging.DEBUG),
            patch("asyncio.sleep", side_effect=[None, None, asyncio.CancelledError]),
        ):
            task = await DevicesApi(client).start_device_stream("s", MagicMock(), MagicMock())
            with contextlib.suppress(asyncio.CancelledError):
                await task
        drops = [r for r in caplog.records if "dropped" in r.message]
        assert [r.levelno for r in drops] == [logging.WARNING, logging.DEBUG, logging.DEBUG]
        assert not any(r.exc_info for r in caplog.records if r.levelno >= logging.WARNING)


class TestKeepaliveRetune:
    """#236: the device stream shortens the channel keepalive when an idle
    stream keeps dropping, but never on a too_many_pings GOAWAY or a reset
    during active traffic."""

    def _api(self) -> tuple[DevicesApi, MagicMock]:
        client = MagicMock()
        client.reduce_keepalive = MagicMock(return_value=True)
        return DevicesApi(client), client

    @pytest.mark.asyncio
    async def test_reduces_after_long_idle_drop(self) -> None:
        api, client = self._api()
        now = asyncio.get_running_loop().time()
        api._maybe_retune_keepalive(RuntimeError("UNAVAILABLE"), last_msg_at=now - 120.0)
        client.reduce_keepalive.assert_called_once()

    @pytest.mark.asyncio
    async def test_does_not_reduce_after_recent_activity(self) -> None:
        api, client = self._api()
        now = asyncio.get_running_loop().time()
        api._maybe_retune_keepalive(RuntimeError("UNAVAILABLE"), last_msg_at=now - 5.0)
        client.reduce_keepalive.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_reduce_when_never_received_a_message(self) -> None:
        api, client = self._api()
        api._maybe_retune_keepalive(RuntimeError("UNAVAILABLE"), last_msg_at=None)
        client.reduce_keepalive.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_reduce_on_too_many_pings(self) -> None:
        """A too_many_pings GOAWAY is the opposite problem (pinging too often),
        so the interval must be left alone even after a long idle stretch."""

        class _PingError(Exception):
            def debug_error_string(self) -> str:
                return 'GOAWAY ... "too_many_pings" (ENHANCE_YOUR_CALM)'

        api, client = self._api()
        now = asyncio.get_running_loop().time()
        api._maybe_retune_keepalive(_PingError("unavailable"), last_msg_at=now - 300.0)
        client.reduce_keepalive.assert_not_called()


class TestSetChimesMode:
    """`device_command_chimes_mode` — hub-wide Chime enable/disable (#239)."""

    def _make_api(self) -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        return DevicesApi(client)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enable", "expected_attr"),
        [(True, "CHIMES_STATUS_ENABLE"), (False, "CHIMES_STATUS_DISABLE")],
    )
    async def test_sends_hub_id_and_chimes_status(self, enable: bool, expected_attr: str) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_chimes_mode import (
            endpoint_pb2_grpc,
            request_pb2,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        ok = response_pb2.DeviceCommandChimesModeResponse(success=common_response_pb2.Success())

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return ok

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(endpoint_pb2_grpc, "DeviceCommandChimesModeServiceStub", _StubFactory):
            await api.set_chimes_mode("hub-1", enable=enable)

        assert len(captured) == 1
        req = captured[0]
        assert req.hub_id == "hub-1"
        assert req.WhichOneof("additional_param") == "chimes_status"
        assert req.chimes_status == getattr(
            request_pb2.DeviceCommandChimesModeRequest, expected_attr
        )

    @pytest.mark.asyncio
    async def test_failure_raises_with_reason(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_chimes_mode import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = self._make_api()
        failure = response_pb2.DeviceCommandChimesModeResponse(
            failure=response_pb2.DeviceCommandChimesModeResponse.Failure(
                permission_denied=common_response_pb2.Error(),
            )
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = AsyncMock(return_value=failure)

        with (
            patch.object(endpoint_pb2_grpc, "DeviceCommandChimesModeServiceStub", _StubFactory),
            pytest.raises(DeviceCommandError) as exc_info,
        ):
            await api.set_chimes_mode("hub-1", enable=True)

        assert exc_info.value.reason == "permission_denied"


class TestStartSoundTest:
    """`device_command_stest_start` — a siren's test sound (#549)."""

    def _make_api(self) -> DevicesApi:
        client = MagicMock()
        client._get_channel.return_value = MagicMock()
        client._session.get_call_metadata.return_value = []
        return DevicesApi(client)

    @pytest.mark.asyncio
    async def test_sends_hub_device_and_object_type(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_stest_start import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        api = self._make_api()
        captured: list = []
        ok = response_pb2.DeviceCommandSoundTestStartResponse(success=common_response_pb2.Success())

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                async def _execute(req: object, **_: object) -> object:
                    captured.append(req)
                    return ok

                self.execute = AsyncMock(side_effect=_execute)

        with patch.object(
            endpoint_pb2_grpc, "DeviceCommandSoundTestStartServiceStub", _StubFactory
        ):
            await api.start_sound_test("hub-1", "siren-1", "street_siren")

        assert len(captured) == 1
        req = captured[0]
        assert (req.hub_id, req.device_id) == ("hub-1", "siren-1")
        assert req.object_type.WhichOneof("type") == "street_siren"

    @pytest.mark.asyncio
    async def test_failure_raises_with_reason(self) -> None:
        from v3.mobilegwsvc.commonmodels.response import response_pb2 as common_response_pb2
        from v3.mobilegwsvc.service.device_command_stest_start import (
            endpoint_pb2_grpc,
            response_pb2,
        )

        from custom_components.aegis_ajax.api.devices import DeviceCommandError

        api = self._make_api()
        failure = response_pb2.DeviceCommandSoundTestStartResponse(
            failure=response_pb2.DeviceCommandSoundTestStartResponse.Failure(
                hub_busy=common_response_pb2.HubBusyError(),
            )
        )

        class _StubFactory:
            def __init__(self, channel: object) -> None:
                self.execute = AsyncMock(return_value=failure)

        with (
            patch.object(endpoint_pb2_grpc, "DeviceCommandSoundTestStartServiceStub", _StubFactory),
            pytest.raises(DeviceCommandError) as exc_info,
        ):
            await api.start_sound_test("hub-1", "siren-1", "home_siren")

        assert exc_info.value.reason == "hub_busy"
