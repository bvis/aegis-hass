"""Tests for hub_object API (SIM card data)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from custom_components.aegis_ajax.api.hub_object import (
    DEVICE_FW_STATE_DOWNLOADING,
    DEVICE_FW_STATE_INSTALLING,
    DEVICE_FW_STATE_NONE,
    DEVICE_FW_STATE_NOT_STARTED,
    HUB_FW_STATE_DOWNLOADING,
    HUB_FW_STATE_NOT_STARTED,
    DeviceFirmwareUpdateInfo,
    HubFirmwareUpdateInfo,
    HubObjectApi,
    HubObjectInfo,
    SimCardInfo,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


# ---------------------------------------------------------------------------
# Helpers for building raw protobuf bytes
# ---------------------------------------------------------------------------


def _encode_varint(value: int) -> bytes:
    """Encode an integer as a protobuf varint."""
    result = []
    while value > 0x7F:
        result.append((value & 0x7F) | 0x80)
        value >>= 7
    result.append(value)
    return bytes(result)


def _encode_field_varint(field_num: int, value: int) -> bytes:
    """Encode a varint field (wire type 0)."""
    tag = (field_num << 3) | 0
    return _encode_varint(tag) + _encode_varint(value)


def _encode_field_bytes(field_num: int, data: bytes) -> bytes:
    """Encode a length-delimited field (wire type 2)."""
    tag = (field_num << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(data)) + data


def _build_sim_card_bytes(active_sim: int, status: int, imei: str) -> bytes:
    """Build raw bytes for a SimCard protobuf message."""
    sim = b""
    sim += _encode_field_varint(1, active_sim)
    sim += _encode_field_varint(2, status)
    sim += _encode_field_bytes(3, imei.encode("utf-8"))
    return sim


def _build_hub_object_bytes(sim_bytes: bytes) -> bytes:
    """Embed SimCard bytes as field 55 inside a HubObject message."""
    # Field 55 tag = (55 << 3) | 2 = 442
    tag = _encode_varint(442)
    length = _encode_varint(len(sim_bytes))
    return tag + length + sim_bytes


def _build_stream_hub_object_bytes(hub_obj_bytes: bytes) -> bytes:
    """Wrap HubObject bytes as field 1 (snapshot) of StreamHubObject."""
    return _encode_field_bytes(1, hub_obj_bytes)


def _parse_sim(raw: bytes) -> SimCardInfo | None:
    info = HubObjectApi._parse_hub_object(raw)
    return info.sim if info is not None else None


def _parse_firmware(raw: bytes) -> HubFirmwareUpdateInfo | None:
    info = HubObjectApi._parse_hub_object(raw)
    return info.firmware if info is not None else None


def _parse_device_firmware(raw: bytes) -> list[DeviceFirmwareUpdateInfo]:
    info = HubObjectApi._parse_hub_object(raw)
    return list(info.device_firmware) if info is not None else []


# ---------------------------------------------------------------------------
# SimCardInfo unit tests
# ---------------------------------------------------------------------------


class TestSimCardInfo:
    def test_status_name_active(self) -> None:
        sim = SimCardInfo(active_sim=1, status=2, imei="123456789012345")
        assert sim.status_name == "active"

    def test_status_name_inactive(self) -> None:
        sim = SimCardInfo(active_sim=1, status=1, imei="")
        assert sim.status_name == "inactive"

    def test_status_name_unknown(self) -> None:
        sim = SimCardInfo(active_sim=0, status=0, imei="")
        assert sim.status_name == "unknown"

    def test_status_name_unknown_for_unrecognised_value(self) -> None:
        sim = SimCardInfo(active_sim=0, status=99, imei="")
        assert sim.status_name == "unknown"

    def test_is_active_true(self) -> None:
        sim = SimCardInfo(active_sim=1, status=2, imei="123")
        assert sim.is_active is True

    def test_is_active_false_when_inactive(self) -> None:
        sim = SimCardInfo(active_sim=1, status=1, imei="123")
        assert sim.is_active is False

    def test_is_active_false_when_no_info(self) -> None:
        sim = SimCardInfo(active_sim=0, status=0, imei="")
        assert sim.is_active is False

    def test_frozen_dataclass(self) -> None:
        sim = SimCardInfo(active_sim=1, status=2, imei="123")
        with pytest.raises(AttributeError):
            sim.status = 0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# SIM section of the hub object
# ---------------------------------------------------------------------------


class TestParseSimFromHubObject:
    def _make_raw_msg(self, active_sim: int, status: int, imei: str) -> bytes:
        sim_bytes = _build_sim_card_bytes(active_sim, status, imei)
        hub_obj_bytes = _build_hub_object_bytes(sim_bytes)
        return _build_stream_hub_object_bytes(hub_obj_bytes)

    def test_parse_active_sim(self) -> None:
        raw = self._make_raw_msg(active_sim=1, status=2, imei="352999001234567")
        result = _parse_sim(raw)
        assert result is not None
        assert result.active_sim == 1
        assert result.status == 2
        assert result.imei == "352999001234567"

    def test_parse_inactive_sim(self) -> None:
        raw = self._make_raw_msg(active_sim=2, status=1, imei="111111111111111")
        result = _parse_sim(raw)
        assert result is not None
        assert result.status == 1
        assert result.active_sim == 2

    def test_parse_no_info_status(self) -> None:
        raw = self._make_raw_msg(active_sim=0, status=0, imei="352999001234567")
        result = _parse_sim(raw)
        assert result is not None
        assert result.status == 0
        assert result.imei == "352999001234567"

    def test_returns_none_for_empty_bytes(self) -> None:
        assert _parse_sim(b"") is None

    def test_returns_none_when_no_sim_field_in_hub_object(self) -> None:
        # Build a HubObject with only field 1 (no field 55)
        hub_obj_bytes = _encode_field_varint(1, 42)
        raw = _encode_field_bytes(1, hub_obj_bytes)
        assert _parse_sim(raw) is None

    def test_reads_the_sim_of_a_big_hub(self) -> None:
        """Over 16 KB the length no longer fits in two bytes."""
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        message = StreamHubObject()
        message.snapshot.sim_card.imei = "352999001234567"
        for _ in range(300):
            message.snapshot.device_firmware_updates.device_firmware_update.add(device_id="0" * 60)
        raw = message.SerializeToString()
        assert len(raw) > 16384
        result = _parse_sim(raw)
        assert result is not None
        assert result.imei == "352999001234567"

    def test_an_empty_sim_section_is_no_sim(self) -> None:
        """A hub without a modem must not get an IMEI sensor with no value."""
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        message = StreamHubObject()
        message.snapshot.sim_card.SetInParent()
        assert _parse_sim(message.SerializeToString()) is None


# ---------------------------------------------------------------------------
# Firmware update parser (read-only platform — never installs)
# ---------------------------------------------------------------------------


def _build_firmware_snapshot(version: str = "2.17.0", state: str = "not_started") -> bytes:
    """Build a StreamHubObject snapshot frame carrying a SystemFirmwareUpdate."""
    from google.protobuf.empty_pb2 import Empty  # noqa: PLC0415
    from systems.ajax.api.mobile.v2.hubobject.model.firmware.system_firmware_update_pb2 import (  # noqa: PLC0415
        SystemFirmwareUpdate,
    )
    from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
        HubObject,
    )
    from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
        StreamHubObject,
    )

    status_kwargs: dict[str, Empty] = {state: Empty()}
    sfu = SystemFirmwareUpdate(
        firmware_version=version,
        status=SystemFirmwareUpdate.Status(**status_kwargs),
    )
    hub_obj = HubObject(hex_id="ABCD1234", system_firmware_update=sfu)
    return StreamHubObject(snapshot=hub_obj).SerializeToString()


class TestHubFirmwareUpdateInfo:
    def test_state_constants(self) -> None:
        assert HUB_FW_STATE_NOT_STARTED == "not_started"
        assert HUB_FW_STATE_DOWNLOADING == "downloading"

    def test_dataclass_is_frozen(self) -> None:
        import dataclasses  # noqa: PLC0415

        info = HubFirmwareUpdateInfo(target_version="2.17.0", state="not_started")
        with pytest.raises(dataclasses.FrozenInstanceError):
            info.target_version = "X"  # type: ignore[misc]


class TestParseFirmwareFromHubObject:
    def test_not_started_snapshot(self) -> None:
        raw = _build_firmware_snapshot(version="2.17.0", state="not_started")
        info = _parse_firmware(raw)
        assert info == HubFirmwareUpdateInfo(
            target_version="2.17.0", state=HUB_FW_STATE_NOT_STARTED
        )

    def test_downloading_snapshot(self) -> None:
        raw = _build_firmware_snapshot(version="2.17.0", state="downloading")
        info = _parse_firmware(raw)
        assert info == HubFirmwareUpdateInfo(
            target_version="2.17.0", state=HUB_FW_STATE_DOWNLOADING
        )

    def test_snapshot_without_firmware_field_returns_none(self) -> None:
        from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
            HubObject,
        )
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        raw = StreamHubObject(snapshot=HubObject(hex_id="ABCD")).SerializeToString()
        assert _parse_firmware(raw) is None

    def test_delta_frame_returns_none(self) -> None:
        """Firmware metadata only ships in snapshot — deltas are ignored."""
        from google.protobuf.empty_pb2 import Empty  # noqa: PLC0415
        from systems.ajax.api.mobile.v2.hubobject.model.firmware.system_firmware_update_pb2 import (  # noqa: PLC0415
            SystemFirmwareUpdate,
        )
        from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
            HubObject,
        )
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        sfu = SystemFirmwareUpdate(
            firmware_version="2.17.0",
            status=SystemFirmwareUpdate.Status(downloading=Empty()),
        )
        hub_obj = HubObject(hex_id="ABCD", system_firmware_update=sfu)
        raw = StreamHubObject(update=hub_obj).SerializeToString()
        assert _parse_firmware(raw) is None

    def test_empty_target_version_string(self) -> None:
        # Defensive: if Ajax sends an empty version string, the parser
        # still returns an info object with state but caller can choose
        # to suppress display via `target_version or None`.
        from google.protobuf.empty_pb2 import Empty  # noqa: PLC0415
        from systems.ajax.api.mobile.v2.hubobject.model.firmware.system_firmware_update_pb2 import (  # noqa: PLC0415
            SystemFirmwareUpdate,
        )
        from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
            HubObject,
        )
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        sfu = SystemFirmwareUpdate(status=SystemFirmwareUpdate.Status(not_started=Empty()))
        hub_obj = HubObject(hex_id="ABCD", system_firmware_update=sfu)
        raw = StreamHubObject(snapshot=hub_obj).SerializeToString()
        info = _parse_firmware(raw)
        assert info is not None
        assert info.target_version == ""


# ---------------------------------------------------------------------------
# Per-device firmware update parser (2.1 — read-only, disabled-by-default)
# ---------------------------------------------------------------------------


def _build_device_firmware_snapshot(
    updates: list[tuple[str, str, str, int | None, bool]],
) -> bytes:
    """Build a StreamHubObject snapshot carrying per-device firmware updates.

    Each tuple is (device_id, version, status_name, download_pct, is_critical).
    ``download_pct`` is only meaningful when status_name == "downloading".
    """
    from google.protobuf.empty_pb2 import Empty  # noqa: PLC0415
    from google.protobuf.wrappers_pb2 import BoolValue  # noqa: PLC0415
    from systems.ajax.api.mobile.v2.common.resource_id_pb2 import ResourceId  # noqa: PLC0415
    from systems.ajax.api.mobile.v2.hubobject.model.firmware.device_firmware_update_pb2 import (  # noqa: PLC0415
        DeviceFirmwareUpdate,
    )
    from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
        HubObject,
    )
    from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
        StreamHubObject,
    )

    dfus = []
    for device_id, version, status_name, pct, is_critical in updates:
        if status_name == "downloading":
            status = DeviceFirmwareUpdate.Status(downloading=pct or 0)
        else:
            status = DeviceFirmwareUpdate.Status(**{status_name: Empty()})
        dfu = DeviceFirmwareUpdate(
            device_id=device_id,
            resource_id=ResourceId(firmware_id=ResourceId.FirmwareId(firmware_version=version)),
            status=status,
            is_critical=BoolValue(value=is_critical),
        )
        dfus.append(dfu)
    hub_obj = HubObject(
        hex_id="ABCD1234",
        device_firmware_updates=HubObject.DeviceFirmwareUpdates(device_firmware_update=dfus),
    )
    return StreamHubObject(snapshot=hub_obj).SerializeToString()


class TestParseDeviceFirmwareFromHubObject:
    def test_parses_multiple_updates(self) -> None:
        raw = _build_device_firmware_snapshot(
            [
                ("AA11BB22", "6.62.3", "not_started", None, False),
                ("CC33DD44", "6.62.3", "downloading", 42, True),
            ]
        )
        result = _parse_device_firmware(raw)
        assert result == [
            DeviceFirmwareUpdateInfo(
                device_id="AA11BB22",
                target_version="6.62.3",
                state=DEVICE_FW_STATE_NOT_STARTED,
                progress=None,
                is_critical=False,
            ),
            DeviceFirmwareUpdateInfo(
                device_id="CC33DD44",
                target_version="6.62.3",
                state=DEVICE_FW_STATE_DOWNLOADING,
                progress=42,
                is_critical=True,
            ),
        ]

    def test_installing_state_has_no_progress(self) -> None:
        raw = _build_device_firmware_snapshot([("AA11BB22", "6.62.3", "installing", None, False)])
        result = _parse_device_firmware(raw)
        assert len(result) == 1
        assert result[0].state == DEVICE_FW_STATE_INSTALLING
        assert result[0].progress is None

    def test_skips_entry_without_device_id(self) -> None:
        raw = _build_device_firmware_snapshot([("", "6.62.3", "not_started", None, False)])
        assert _parse_device_firmware(raw) == []

    def test_snapshot_without_device_updates_returns_empty(self) -> None:
        from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
            HubObject,
        )
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        raw = StreamHubObject(snapshot=HubObject(hex_id="ABCD")).SerializeToString()
        assert _parse_device_firmware(raw) == []

    def test_delta_frame_returns_empty(self) -> None:
        from systems.ajax.api.mobile.v2.hubobject.model.firmware.device_firmware_update_pb2 import (  # noqa: PLC0415
            DeviceFirmwareUpdate,
        )
        from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
            HubObject,
        )
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        hub_obj = HubObject(
            hex_id="ABCD",
            device_firmware_updates=HubObject.DeviceFirmwareUpdates(
                device_firmware_update=[DeviceFirmwareUpdate(device_id="AA11")]
            ),
        )
        raw = StreamHubObject(update=hub_obj).SerializeToString()
        assert _parse_device_firmware(raw) == []

    def test_missing_firmware_version_defaults_empty(self) -> None:
        from systems.ajax.api.mobile.v2.hubobject.model.firmware.device_firmware_update_pb2 import (  # noqa: PLC0415
            DeviceFirmwareUpdate,
        )
        from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import (  # noqa: PLC0415
            HubObject,
        )
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        hub_obj = HubObject(
            hex_id="ABCD",
            device_firmware_updates=HubObject.DeviceFirmwareUpdates(
                device_firmware_update=[DeviceFirmwareUpdate(device_id="AA11")]
            ),
        )
        raw = StreamHubObject(snapshot=hub_obj).SerializeToString()
        result = _parse_device_firmware(raw)
        assert result == [
            DeviceFirmwareUpdateInfo(
                device_id="AA11",
                target_version="",
                state=DEVICE_FW_STATE_NONE,
                progress=None,
                is_critical=False,
            )
        ]


class TestGetHubObject:
    @staticmethod
    def _api(*frames: bytes | Exception) -> HubObjectApi:
        async def _stream() -> AsyncGenerator[bytes]:
            for frame in frames:
                if isinstance(frame, Exception):
                    raise frame
                yield frame

        api = HubObjectApi(MagicMock())
        api._client._get_channel().unary_stream.return_value = MagicMock(return_value=_stream())
        api._client._session.get_call_metadata.return_value = []
        return api

    async def test_one_call_brings_the_sim_and_both_firmwares(self) -> None:
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        message = StreamHubObject.FromString(
            _build_device_firmware_snapshot([("AA11BB22", "6.62.3", "downloading", 15, True)])
        )
        message.MergeFromString(_build_firmware_snapshot(version="2.17.0", state="downloading"))
        message.snapshot.sim_card.imei = "352999001234567"
        message.snapshot.sim_card.sim_card_status = 2
        api = self._api(message.SerializeToString())

        assert await api.get_hub_object("ABCD1234") == HubObjectInfo(
            sim=SimCardInfo(active_sim=0, status=2, imei="352999001234567"),
            firmware=HubFirmwareUpdateInfo(target_version="2.17.0", state=HUB_FW_STATE_DOWNLOADING),
            device_firmware=(
                DeviceFirmwareUpdateInfo(
                    device_id="AA11BB22",
                    target_version="6.62.3",
                    state=DEVICE_FW_STATE_DOWNLOADING,
                    progress=15,
                    is_critical=True,
                ),
            ),
        )
        api._client._get_channel().unary_stream.return_value.assert_called_once_with(
            b"\x0a\x08ABCD1234", metadata=[], timeout=15
        )

    @pytest.mark.parametrize("frame", [RuntimeError("stream error"), b"\xff\xff\xff"])
    async def test_a_failed_read_is_not_an_empty_hub(self, frame: bytes | Exception) -> None:
        """The caller must tell them apart to keep what it had (#379)."""
        with pytest.raises(Exception, match="stream error|parsing"):
            await self._api(frame).get_hub_object("ABCD")

    async def test_returns_none_when_stream_empty(self) -> None:
        assert await self._api().get_hub_object("ABCD") is None
