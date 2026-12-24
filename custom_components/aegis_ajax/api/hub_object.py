"""Hub object API for detailed hub data (SIM, firmware, companies)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from systems.ajax.api.mobile.v2.hubobject.model.hub_object_pb2 import HubObject

    from custom_components.aegis_ajax.api.client import AjaxGrpcClient

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SimCardInfo:
    """SIM card information from the hub."""

    active_sim: int  # which SIM is active (1 or 2)
    status: int  # 0=NO_INFO, 1=INACTIVE, 2=ACTIVE
    imei: str

    @property
    def status_name(self) -> str:
        return {0: "unknown", 1: "inactive", 2: "active"}.get(self.status, "unknown")

    @property
    def is_active(self) -> bool:
        return self.status == 2


# Phase of an Ajax-side firmware update. `system_firmware_update` only
# appears in `streamHubObject` when an update is queued or already in
# flight, so absence of the field means "hub is up to date".
HUB_FW_STATE_NONE = "none"  # no pending update
HUB_FW_STATE_NOT_STARTED = "not_started"  # queued, hub hasn't begun
HUB_FW_STATE_DOWNLOADING = "downloading"  # server pushing bytes to hub


@dataclass(frozen=True)
class HubFirmwareUpdateInfo:
    """Pending hub firmware update, as reported by `streamHubObject`.

    `target_version` is the version string the hub will move to once
    the update completes; `state` is one of the `HUB_FW_STATE_*`
    constants. Currently-installed version is not exposed by Ajax in
    this stream, so the HA Update entity surfaces only `latest_version`.

    The Ajax cloud schedules and triggers firmware updates on its own —
    this integration never calls the install RPC, so the entity is
    informational only.
    """

    target_version: str
    state: str


# Phase of an Ajax-side per-device firmware update. Mirrors the
# `DeviceFirmwareUpdate.Status` oneof (field 200 of the hub object):
# not_started → downloading(%) → downloaded → installing → completed
# (or → failed). Unlike the hub `system_firmware_update`, this list is
# populated whenever the Ajax cloud has queued an update for a specific
# device, so absence of a device's entry means "device is up to date".
DEVICE_FW_STATE_NONE = "none"  # no pending update (device absent from list)
DEVICE_FW_STATE_NOT_STARTED = "not_started"  # queued, not begun
DEVICE_FW_STATE_DOWNLOADING = "downloading"  # server pushing bytes (has %)
DEVICE_FW_STATE_DOWNLOADED = "downloaded"  # bytes on device, not installing yet
DEVICE_FW_STATE_INSTALLING = "installing"  # device flashing new firmware
DEVICE_FW_STATE_COMPLETED = "completed"  # finished (transient, then entry drops)
DEVICE_FW_STATE_FAILED = "failed"  # last attempt failed


@dataclass(frozen=True)
class DeviceFirmwareUpdateInfo:
    """Pending firmware update for a single Ajax device.

    Reported by `streamHubObject` (field 200, `device_firmware_updates`).
    `device_id` is the Ajax hex hardware id (matching `Device.id`);
    `target_version` is the version the device will move to; `state` is
    one of the `DEVICE_FW_STATE_*` constants; `progress` is the 0-99
    download percentage while `state == DEVICE_FW_STATE_DOWNLOADING`
    (``None`` otherwise); `is_critical` flags a security-critical update.

    As with the hub, Ajax does not expose the currently-installed
    version in this stream and this integration never triggers the
    install RPC — the entity is informational only.
    """

    device_id: str
    target_version: str
    state: str
    progress: int | None = None
    is_critical: bool = False


@dataclass(frozen=True)
class HubObjectInfo:
    """What one `streamHubObject` snapshot says about a hub.

    `sim` is `None` on a hub with no modem, or one the account cannot read it
    from. Ajax only fills in the firmware parts while an update is queued or in
    flight, so an empty value there means "up to date".
    """

    sim: SimCardInfo | None
    firmware: HubFirmwareUpdateInfo | None
    device_firmware: tuple[DeviceFirmwareUpdateInfo, ...]


class HubObjectApi:
    """API for hub-level data via streamHubObject."""

    def __init__(self, client: AjaxGrpcClient) -> None:
        self._client = client

    async def get_hub_object(self, hub_id: str) -> HubObjectInfo | None:
        """Read a hub's SIM and pending firmware updates in one call.

        Returns `None` when the stream carried no snapshot. **Errors
        propagate**: "the call failed" and "the hub reported nothing" need
        opposite responses from the caller (#379).
        """
        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()

        # Build raw request: field 1 = hex_id (string)
        tag = (1 << 3) | 2
        encoded = hub_id.encode("utf-8")
        request_bytes = bytes([tag, len(encoded)]) + encoded

        method = channel.unary_stream(
            "/systems.ajax.api.mobile.v2.hubobject.HubObjectService/streamHubObject",
            request_serializer=lambda x: x,
            response_deserializer=lambda x: x,
        )

        stream = method(request_bytes, metadata=metadata, timeout=15)
        async for raw_msg in stream:
            return self._parse_hub_object(raw_msg)  # the snapshot comes first
        return None

    @classmethod
    def _parse_hub_object(cls, raw_msg: bytes) -> HubObjectInfo | None:
        from systems.ajax.api.mobile.v2.hubobject.stream_hub_object_request_pb2 import (  # noqa: PLC0415
            StreamHubObject,
        )

        response = StreamHubObject.FromString(raw_msg)
        # Deltas carry just the changed fields, so only a snapshot can say
        # that something is absent.
        if response.WhichOneof("item") != "snapshot":
            return None
        hub_object = response.snapshot
        sim = None
        card = hub_object.sim_card
        # A section with nothing in it is what a hub without a modem can send.
        if hub_object.HasField("sim_card") and card.ByteSize():
            sim = SimCardInfo(
                active_sim=card.active_sim_card, status=card.sim_card_status, imei=card.imei
            )
        return HubObjectInfo(
            sim=sim,
            firmware=cls._parse_firmware(hub_object),
            device_firmware=cls._parse_device_firmware(hub_object),
        )

    @staticmethod
    def _parse_firmware(hub_object: HubObject) -> HubFirmwareUpdateInfo | None:
        if not hub_object.HasField("system_firmware_update"):
            return None

        sfu = hub_object.system_firmware_update
        status_name = sfu.status.WhichOneof("status")
        # Future status values keep their raw name rather than raising: the
        # entity stays informational either way.
        return HubFirmwareUpdateInfo(
            target_version=sfu.firmware_version or "",
            state=status_name or HUB_FW_STATE_NONE,
        )

    @staticmethod
    def _parse_device_firmware(hub_object: HubObject) -> tuple[DeviceFirmwareUpdateInfo, ...]:
        updates: list[DeviceFirmwareUpdateInfo] = []
        for dfu in hub_object.device_firmware_updates.device_firmware_update:
            device_id = dfu.device_id
            if not device_id:
                continue
            status_name = dfu.status.WhichOneof("status")
            progress = (
                dfu.status.downloading if status_name == DEVICE_FW_STATE_DOWNLOADING else None
            )
            # Unknown/future status names fall through as their raw label
            # (or "none" when the oneof is unset) — the entity stays
            # informational regardless.
            state = status_name or DEVICE_FW_STATE_NONE
            target_version = ""
            if dfu.HasField("resource_id") and dfu.resource_id.HasField("firmware_id"):
                target_version = dfu.resource_id.firmware_id.firmware_version or ""
            is_critical = dfu.HasField("is_critical") and dfu.is_critical.value
            updates.append(
                DeviceFirmwareUpdateInfo(
                    device_id=device_id,
                    target_version=target_version,
                    state=state,
                    progress=progress,
                    is_critical=is_critical,
                )
            )
        return tuple(updates)
