"""Devices API: streaming, parsing, and commands."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Protocol

import grpc

from custom_components.aegis_ajax.api import devices_parser
from custom_components.aegis_ajax.api.devices_parser import (
    _ALARM_TYPE_NAMES,
    _GSM_TYPE_MAP,
    _LOCK_CONTROL_STATE_MAP,
    _SIGNAL_LEVEL_MAP,
    _SIM_STATUS_MAP,
    _SMART_LOCK_STATE_MAP,
    _TINY_PROTO_THRESHOLD,
    _decode_proto_wire_shape,
    _redact_proto_bytes_to_hex,
)
from custom_components.aegis_ajax.const import CLIENT_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable

    from custom_components.aegis_ajax.api.client import AjaxGrpcClient
    from custom_components.aegis_ajax.api.models import BatteryInfo, Device, DeviceCommand
    from custom_components.aegis_ajax.const import DeviceState

_LOGGER = logging.getLogger(__name__)

# #206: client-version reported on the bumped findAllBySpace retry. The Ajax
# server silently drops feature fields keyed on the reported version (see the
# monitoring_companies incident in const.CLIENT_VERSION's history); the Yale /
# Assa Abloy SmartLock service postdates the old default 3.30, so the locks may
# only enumerate when we claim a newer client.
_PROBE_CLIENT_VERSION = "3.60"

# SmartLockType enum values (common.space.smartlock.SmartLockType).
_SMART_LOCK_TYPE_ASSA_ABLOY = 1
_SMART_LOCK_TYPE_ASSA_ABLOY_NA = 2

# `SnapshotUpdate.update_type` value marking a device deletion
# (mobilegwsvc.commonmodels.response.UpdateType.UPDATE_TYPE_REMOVE). The app
# drops the row on this signal; merging the residual record instead is what
# left ghost "Unnamed" devices behind after a panel-side delete (#422).
_UPDATE_TYPE_REMOVE = 3

# `CapturePhotoOnDemandRequest.DeviceType`, which only distinguishes indoor /
# outdoor / Fibra base:
#   NO_DEVICE_TYPE_INFO = 0, MOTION_CAM = 1,
#   MOTION_CAM_OUTDOOR = 2, MOTION_CAM_FIBRA_BASE = 3
# A family missing from this map used to fall back to MOTION_CAM silently, which
# told the hub an outdoor detector was an indoor one and got the capture
# rejected with no useful message (#499). Every family carrying `is_phod` must
# appear here; `tests/unit/test_devices.py` pins that, so widening the handler
# registry cannot outrun this map again.
PHOD_V2_DEVICE_TYPES: dict[str, int] = {
    "motion_cam": 1,
    "motion_cam_phod": 1,
    "motion_cam_superior_phod": 1,
    "motion_cam_s_phod": 1,
    "motion_cam_s_phod_am": 1,
    "motion_cam_g3": 1,
    "motion_cam_outdoor": 2,
    "motion_cam_outdoor_phod": 2,
    "motion_cam_outdoor_two_four_phod": 2,
    "motion_cam_fibra": 3,
    "motion_cam_fibra_base": 3,
    "motion_cam_phod_fibra": 3,
}


class _DevicesSnapshotHandler(Protocol):
    """Receiver for parsed device snapshots off the stream.

    `complete=True` marks the space's complete device list (the stream's
    leading snapshot on every (re)connect); single-device refreshes leave it
    False so the consumer never treats them as authoritative for membership
    (#422).
    """

    def __call__(self, devices: list[Device], *, complete: bool = ...) -> None: ...


def _override_client_version(
    metadata: list[tuple[str, str]], version: str
) -> list[tuple[str, str]]:
    """Return a copy of call metadata with `client-version-major` swapped."""
    return [(k, version if k == "client-version-major" else v) for k, v in metadata]


def _failure_error_case(response: Any, which: str) -> str | None:  # noqa: ANN401
    """For a SmartLock response whose top-level oneof is `failure`, return the
    inner error oneof case (e.g. `space_armed`, `external_service_access_denied`)
    so the #206 probe records *why* a call failed, not just that it did."""
    if which != "failure":
        return None
    try:
        error = response.failure.WhichOneof("error")
    except Exception:  # noqa: BLE001
        return None
    return error if isinstance(error, str) else None


class SmartLockError(Exception):
    """Raised when a SwitchSmartLockService call fails."""


class DeviceCommandError(Exception):
    """Raised when a DeviceCommand* gRPC call fails or is not supported.

    `reason` carries the server's failure-oneof case (e.g. `permission_denied`,
    `hub_offline`) when the hub rejected an otherwise well-formed command, so
    callers can map it to a clear, user-facing message. It is `None` for
    client-side failures (unsupported device type, etc.).
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


_STREAM_LIGHT_DEVICES = (
    "/systems.ajax.api.ecosystem.v3.mobilegwsvc.service"
    ".stream_light_devices.StreamLightDevicesService/execute"
)
_DEVICE_ON = (
    "/systems.ajax.api.ecosystem.v3.mobilegwsvc.service"
    ".device_command_device_on.DeviceCommandDeviceOnService/execute"
)
_DEVICE_OFF = (
    "/systems.ajax.api.ecosystem.v3.mobilegwsvc.service"
    ".device_command_device_off.DeviceCommandDeviceOffService/execute"
)
_DEVICE_BRIGHTNESS = (
    "/systems.ajax.api.ecosystem.v3.mobilegwsvc.service"
    ".device_command_brightness.DeviceCommandBrightnessService/execute"
)


# SwitchSmartLockRequest.Action enum — UNLOCK=1, LOCK=2, UNLATCH=3.
SMART_LOCK_ACTION_LOCK = 2
SMART_LOCK_ACTION_UNLOCK = 1
SMART_LOCK_ACTION_UNLATCH = 3


def _build_object_type(device_type: str) -> Any:  # noqa: ANN401
    """Construct an `ObjectType` v2 proto with the matching `type` oneof set.

    `DeviceCommandDevice{On,Off,Brightness}Request.device_type` is an
    `ObjectType` message whose `type` oneof is selected per device family
    (relay / wall_switch / socket_* / light_switch_* / etc.). Each inner
    case is an empty marker message — `SetInParent()` marks the oneof
    case as present without setting any fields. The accepted strings
    mirror the WhichOneof("type") return values that `parse_device`
    already produces from the snapshot, so a `Device.device_type` round-
    trips back into a valid request without further mapping.
    """
    from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels import (  # noqa: PLC0415
        object_type_pb2,
    )

    obj = object_type_pb2.ObjectType()
    if not hasattr(obj, device_type):
        raise DeviceCommandError(f"Unsupported device type for command: {device_type}")
    getattr(obj, device_type).SetInParent()
    return obj


def _log_empty_siren_settings(hub_device_id: str, hub_device: Any) -> None:  # noqa: ANN401
    """DEBUG-report why a siren's settings snapshot yielded nothing (#354).

    An empty result has three different causes needing three different fixes,
    and the caller can't tell them apart from `{}` alone:

    1. The `device` oneof case is one we don't model, so the whole sub-message
       is undecodable — the snapshot arrives but reads as unset. This is what
       kept the DoubleDeck / Fibra / S sirens unreadable before #354.
    2. The case is modelled but carries no `common_siren_part`, i.e. this SKU
       genuinely doesn't expose its settings on this stream.
    3. The part is there but neither value is set.

    Logging the case name plus whether the siren part is present separates all
    three, which is exactly what a reporter's log has to answer before anyone
    guesses at a fix. Mirrors the same probe on the temperature path (#229).
    """
    case = hub_device.WhichOneof("device") if hasattr(hub_device, "WhichOneof") else None
    sub = getattr(hub_device, case, None) if case else None
    has_siren_part: bool | None = None
    if sub is not None and hasattr(sub, "HasField"):
        try:
            has_siren_part = sub.HasField("common_siren_part")
        except (ValueError, TypeError):
            # This SKU's message has no such field at all — distinct from
            # having one that is unset, so report it as unknown rather than
            # False.
            has_siren_part = None
    _LOGGER.debug(
        "StreamHubDevice (siren settings) for %s carried no settings; "
        "HubDevice oneof case=%r common_siren_part=%s unmodelled_case_numbers=%s",
        hub_device_id,
        case,
        has_siren_part,
        devices_parser.unmodelled_device_case_numbers(hub_device),
    )


def _encode_string_field(field_number: int, value: str) -> bytes:
    """Encode a protobuf string field (wire type 2)."""
    tag = (field_number << 3) | 2
    encoded = value.encode("utf-8")
    return bytes([tag, len(encoded)]) + encoded


def _encode_varint_field(field_number: int, value: int) -> bytes:
    """Encode a protobuf varint field (wire type 0)."""
    tag = (field_number << 3) | 0
    varint = bytearray()
    while value > 0x7F:
        varint.append((value & 0x7F) | 0x80)
        value >>= 7
    varint.append(value & 0x7F)
    return bytes([tag]) + bytes(varint)


def _video_edge_interfaces(video_edge: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    """Extract `{name, mac, ip}` for each VideoEdge interface with an IPv4 (#282).

    `IpAddressV4.data` is a uint32. NOTE: despite the proto comment claiming
    "network byte order", real devices store it **little-endian** — byte 0 is
    the first octet (mroleh #282: 0x6E00A8C0 → 192.168.0.110, not the
    big-endian 110.0.168.192). MacAddress.data is raw bytes → colon-hex.
    Interfaces without a configured IPv4 (address unset / 0) are skipped — we
    only want reachable endpoints.
    """
    interfaces: list[dict[str, Any]] = []
    for ni in getattr(video_edge, "network_interfaces", []):
        if not ni.HasField("configuration") or not ni.configuration.HasField("v4"):
            continue
        raw = int(ni.configuration.v4.address.data)
        if not raw:
            continue
        ip = ".".join(str((raw >> (8 * i)) & 0xFF) for i in range(4))
        mac_bytes = bytes(ni.mac_address.data)
        mac = ":".join(f"{b:02x}" for b in mac_bytes) if mac_bytes else None
        interfaces.append({"name": ni.name, "mac": mac, "ip": ip})
    return interfaces


def _cancel_stream(stream: Any) -> None:  # noqa: ANN401
    """End a one-shot read's stream once we have what we came for.

    These reads take the first snapshot and return, which leaves the call open
    on the server until its deadline. Cancelling releases it right away.
    """
    cancel = getattr(stream, "cancel", None)
    if cancel is not None:
        cancel()


_STREAM_FIRST_BACKOFF = 5.0

# gRPC statuses that are Ajax's answer to the call, not a broken connection.
_REFUSAL_CODES = {
    grpc.StatusCode.UNAUTHENTICATED,
    grpc.StatusCode.PERMISSION_DENIED,
    grpc.StatusCode.NOT_FOUND,
    grpc.StatusCode.INVALID_ARGUMENT,
    grpc.StatusCode.UNIMPLEMENTED,
}


def _rpc_code(exc: BaseException) -> grpc.StatusCode | None:
    return exc.code() if isinstance(exc, grpc.aio.AioRpcError) else None


class DevicesApi:
    """API operations for devices."""

    def __init__(self, client: AjaxGrpcClient) -> None:
        self._client = client
        # `{dropped video-doorbell twin id: surviving video_edge id}`,
        # accumulated by `_dedupe_and_track_aliases` across snapshots. Lets
        # `notification` resolve doorbell/motion pushes (which carry the
        # Jeweller twin id) onto the video_edge device the user sees (#173).
        self.doorbell_twin_aliases: dict[str, str] = {}

    # Parsing delegators. The proto-to-Device logic lives in the pure,
    # client-free `devices_parser` module; these thin forwarders preserve the
    # historical `DevicesApi.parse_device` / `DevicesApi._parse_*` call surface
    # relied on by the coordinator and the test suite.

    @staticmethod
    def parse_device(proto_light_device: Any) -> Device | None:  # noqa: ANN401
        return devices_parser.parse_device(proto_light_device)

    @staticmethod
    def _parse_device_state(states: Any) -> DeviceState:  # noqa: ANN401
        return devices_parser._parse_device_state(states)

    @staticmethod
    def _parse_battery(statuses: Any) -> BatteryInfo | None:  # noqa: ANN401
        return devices_parser._parse_battery(statuses)

    @staticmethod
    def _parse_statuses(statuses: Any) -> dict[str, Any]:  # noqa: ANN401
        return devices_parser._parse_statuses(statuses)

    @staticmethod
    def _parse_spread_properties(hub_dev: Any) -> dict[str, Any]:  # noqa: ANN401
        return devices_parser._parse_spread_properties(hub_dev)

    @staticmethod
    def _parse_hub_device(hub_dev: Any) -> Device | None:  # noqa: ANN401
        return devices_parser._parse_hub_device(hub_dev)

    @staticmethod
    def _parse_video_edge_channel(channel: Any) -> Device | None:  # noqa: ANN401
        return devices_parser._parse_video_edge_channel(channel)

    @staticmethod
    def _dedupe_video_doorbells(devices: list[Device]) -> list[Device]:
        return devices_parser._dedupe_video_doorbells(devices)[0]

    def _dedupe_and_track_aliases(self, devices: list[Device]) -> list[Device]:
        """Dedupe video-doorbell twins and record the alias maps so
        doorbell/motion pushes resolve onto the device the user sees:
        the #173 twin→sibling map, the #290 NVR-republish map, and each
        video_edge device's primary video_edge_id → channel-id key (#290
        motion — the id a push actually carries)."""
        deduped, aliases = devices_parser._dedupe_video_doorbells(devices)
        aliases.update(devices_parser._video_edge_push_aliases(deduped))
        self.doorbell_twin_aliases.update(aliases)
        return deduped

    async def get_devices_snapshot(self, space_id: str) -> list[Device]:
        """Get initial snapshot of all devices in a space."""
        from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.StreamLightDevicesServiceStub(channel)

        request = request_pb2.StreamLightDevicesRequest(space_id=space_id)
        stream = stub.execute(request, metadata=metadata, timeout=30)

        devices: list[Device] = []
        async for msg in stream:
            if msg.HasField("success"):
                which = msg.success.WhichOneof("success")
                if which == "snapshot":
                    for light_device in msg.success.snapshot.light_devices:
                        device = self.parse_device(light_device)
                        if device is not None:
                            devices.append(device)
                    break  # Got snapshot, stop
            elif msg.HasField("failure"):
                raise RuntimeError(f"Ajax refused the device list: {msg.failure}")

        return self._dedupe_and_track_aliases(devices)

    async def get_hub_device_temperature(self, hub_id: str, hub_device_id: str) -> float | None:
        """Read one device's internal temperature via `StreamHubDevice` (#220, #229).

        A per-device stream (`hub_id` + `hub_device_id`) whose first
        `success.snapshot` carries the rich `HubDevice` proto. Sirens (#220) and
        outdoor curtain PIRs (#229) expose their temperature here but not in the
        lighter `StreamLightDevices` stream. We read the first snapshot and stop
        — temperature is slow and
        the `Success` oneof has no delta case anyway. Returns `None` on a
        `failure` response (e.g. a hub-attached device not addressable on this
        backend, cf. #206) or an empty stream; gRPC errors propagate to the
        caller, which guards each device individually.
        """
        from v3.mobilegwsvc.service.stream_hub_device import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.StreamHubDeviceServiceStub(channel)
        request = request_pb2.StreamHubDeviceRequest(hub_id=hub_id, hub_device_id=hub_device_id)
        stream = stub.execute(request, metadata=metadata, timeout=10)

        try:
            async for msg in stream:
                if msg.HasField("success"):
                    if msg.success.WhichOneof("success") == "snapshot":
                        hub_device = msg.success.snapshot.hub_device
                        temperature = devices_parser.parse_hub_device_temperature(hub_device)
                        if temperature is None:
                            # #229 proto-drift probe: our HubDevice proto models only
                            # the `_mini` curtain-outdoor variant. If a Base/Plus unit
                            # populates a oneof case we don't know (or one without a
                            # `device_temperature`), the value silently vanishes. Log
                            # the actual case so we can extend the proto from a real
                            # device's response (cf. #206).
                            #
                            # `case=None` on its own cannot say whether the family is
                            # missing from our definitions or the device simply sent
                            # nothing, so report the unknown-field numbers alongside
                            # it: an unmodelled case leaves its wire number there and
                            # names itself (#408).
                            case = (
                                hub_device.WhichOneof("device")
                                if hasattr(hub_device, "WhichOneof")
                                else None
                            )
                            _LOGGER.debug(
                                "StreamHubDevice for %s: no temperature; "
                                "HubDevice oneof case=%r unmodelled_case_numbers=%s",
                                hub_device_id,
                                case,
                                devices_parser.unmodelled_device_case_numbers(hub_device),
                            )
                        return temperature
                elif msg.HasField("failure"):
                    _LOGGER.debug(
                        "StreamHubDevice failed for device %s: %s",
                        hub_device_id,
                        msg.failure,
                    )
                    break
        finally:
            _cancel_stream(stream)
        return None

    async def get_hub_device_siren_settings(
        self, hub_id: str, hub_device_id: str
    ) -> dict[str, Any]:
        """Read a siren's writable settings via `StreamHubDevice` (#310).

        The alarm duration and volume level the Ajax app exposes ride the rich
        per-device `StreamHubDevice` snapshot (`common_siren_part.siren_settings`),
        not the lighter `StreamLightDevices` stream, so — like the per-device
        temperature (#220) — they need this dedicated one-shot read. We consume
        the first `success.snapshot` and stop. Returns the parsed status dict
        (`siren_alarm_duration` / `siren_volume_level`), or an empty dict on a
        `failure` response, an empty stream, or a device that carries no siren
        settings. gRPC errors propagate to the caller, which guards each device.
        """
        from v3.mobilegwsvc.service.stream_hub_device import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.StreamHubDeviceServiceStub(channel)
        request = request_pb2.StreamHubDeviceRequest(hub_id=hub_id, hub_device_id=hub_device_id)
        stream = stub.execute(request, metadata=metadata, timeout=10)

        try:
            async for msg in stream:
                if msg.HasField("success"):
                    if msg.success.WhichOneof("success") == "snapshot":
                        hub_device = msg.success.snapshot.hub_device
                        settings = devices_parser.parse_hub_device_siren_settings(hub_device)
                        if not settings:
                            _log_empty_siren_settings(hub_device_id, hub_device)
                        return settings
                elif msg.HasField("failure"):
                    _LOGGER.debug(
                        "StreamHubDevice (siren settings) failed for device %s: %s",
                        hub_device_id,
                        msg.failure,
                    )
                    break
        finally:
            _cancel_stream(stream)
        return {}

    async def get_video_edge_onvif_rtsp_settings(
        self, space_id: str, video_edge_id: str
    ) -> dict[str, Any] | None:
        """Read a VideoEdge's ONVIF/RTSP settings for diagnostics (#282).

        Wraps `GetVideoEdgeOnvifAndRtspSettingsService.execute`. This is the
        most realistic first step toward a real `camera` entity: it reports
        whether ONVIF/RTSP are reachable and on which ports, so a diagnostics
        dump shows what's available (the stream itself is local RTSP/ONVIF,
        not carried over gRPC). Returns a flat, **PII-free** dict — ports, the
        auth flag and the user *count*, never usernames. Never raises: a probe
        failure (offline VideoEdge, ONVIF disabled, RPC error) is reported as
        an ``{"error": reason}`` dict so it can't break diagnostics generation.
        """
        from v3.mobilegwsvc.service.get_video_edge_onvif_and_rtsp_settings import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.GetVideoEdgeOnvifAndRtspSettingsServiceStub(channel)
        request = request_pb2.GetVideoEdgeOnvifAndRtspSettingsRequest(
            space_id=space_id,
            video_edge_id=video_edge_id,
        )
        try:
            response = await stub.execute(request, metadata=metadata, timeout=15)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "GetVideoEdgeOnvifAndRtspSettings RPC failed for video_edge %s",
                video_edge_id,
                exc_info=True,
            )
            return {"error": "rpc_error"}

        which = response.WhichOneof("response") if hasattr(response, "WhichOneof") else None
        if which != "success":
            reason = response.failure.WhichOneof("error") if which == "failure" else None
            return {"error": reason or which or "unknown"}

        onvif = response.success.onvif_settings
        rtsp = response.success.rtsp_settings
        return {
            "onvif": {
                "user_auth_enabled": onvif.user_auth_enabled,
                "http_port": onvif.http_port,
                "max_users_number": onvif.max_users_number,
                "users_count": len(onvif.users),
            },
            "rtsp": {"http_port": rtsp.http_port},
        }

    async def get_video_edge_network(
        self, space_id: str, video_edge_id: str
    ) -> dict[str, Any] | None:
        """Read a VideoEdge's LAN network interfaces for diagnostics (#282).

        Wraps the `StreamVideoEdgeService` server stream and reads only the
        first `initial_state` snapshot. Returns each interface's IPv4 address
        and MAC — the last piece needed to point Home Assistant's native ONVIF
        integration at the camera (combined with the ports from
        `get_video_edge_onvif_rtsp_settings`). `IpAddressV4.data` is an int in
        network byte order. Never raises: any failure is reported as an
        ``{"error": reason}`` dict so it can't break diagnostics generation.
        """
        from v3.mobilegwsvc.service.stream_video_edge import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.StreamVideoEdgeServiceStub(channel)
        request = request_pb2.StreamVideoEdgeRequest(
            space_id=space_id,
            video_edge_id=video_edge_id,
        )
        try:
            # Read only the first message: the stream is long-lived (it keeps
            # pushing change deltas), but the snapshot we need is the leading
            # `initial_state`.
            async for msg in stub.execute(request, metadata=metadata, timeout=15):
                which = msg.WhichOneof("response") if hasattr(msg, "WhichOneof") else None
                if which == "failure":
                    return {"error": msg.failure.WhichOneof("error") or "failure"}
                if which == "success" and msg.success.WhichOneof("update") == "initial_state":
                    video_edge = msg.success.initial_state.video_edge
                    return {"interfaces": _video_edge_interfaces(video_edge)}
                return {"error": "no_initial_state"}
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "StreamVideoEdge RPC failed for video_edge %s",
                video_edge_id,
                exc_info=True,
            )
            return {"error": "rpc_error"}
        return {"error": "empty_stream"}

    async def probe_webrtc_initiate(self, space_id: str, video_edge_id: str) -> dict[str, Any]:
        """Read-only WebRTC signalling probe for live-video feasibility (#322).

        The Ajax app pulls remote live video **exclusively over WebRTC**: a
        ``WebrtcService.initiate`` signalling stream that returns ICE/TURN
        servers and an SDP offer from the camera. Before investing in a real
        ``camera`` entity we need to know whether a normal account is even
        authorised to start that session, or whether it is permission-walled
        server-side the way photo-on-demand v3 was.

        This opens the signalling stream, reads **only the first** server
        message and closes it — it never sends an SDP offer/answer, so no media
        is negotiated and no session is actually established (the same benign
        shape as opening then immediately dismissing a camera in the app).
        Returns a **PII-free** summary: whether we got past the permission gate,
        the first signalling message type, and the count/schemes of the offered
        ICE servers — never their credentials, URLs or any SDP. ``authorized``
        is ``False`` only on an explicit ``permission_denied``; any other
        failure (offline/not-found) still means the permission gate was passed,
        so it reports ``authorized: True`` with the reason. Never raises; any
        failure → ``{"error": reason}``.
        """
        from systems.ajax.api.mobile.v2.common.space import space_locator_pb2  # noqa: PLC0415
        from systems.ajax.api.mobile.v2.video.webrtc import (  # noqa: PLC0415
            initiate_request_pb2,
            webrtc_endpoints_pb2_grpc,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = webrtc_endpoints_pb2_grpc.WebrtcServiceStub(channel)
        request = initiate_request_pb2.InitiateWebRtcRequest(
            video_edge_id=video_edge_id,
            space_locator=space_locator_pb2.SpaceLocator(space_id=space_id),
        )
        try:
            # First message only: the stream would carry the full SDP handshake,
            # but we deliberately stop before answering so nothing is negotiated.
            async for msg in stub.initiate(request, metadata=metadata, timeout=15):
                which = msg.WhichOneof("response") if hasattr(msg, "WhichOneof") else None
                if which == "failure":
                    reason = msg.failure.WhichOneof("error") or "failure"
                    return {"authorized": reason != "permission_denied", "error": reason}
                if which == "success":
                    sig = msg.success.WhichOneof("signaling_message")
                    result: dict[str, Any] = {"authorized": True, "first_message": sig}
                    if sig == "init":
                        init = msg.success.init
                        schemes: set[str] = set()
                        for server in init.ice_servers:
                            for url in server.urls:
                                schemes.add(url.split(":", 1)[0].lower())
                        result["ice_servers_count"] = len(init.ice_servers)
                        result["ice_schemes"] = sorted(schemes)
                        result["streams_count"] = len(init.streams)
                    return result
                return {"error": "unexpected_message"}
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "WebRtc initiate probe failed for video_edge %s",
                video_edge_id,
                exc_info=True,
            )
            return {"error": "rpc_error"}
        return {"error": "empty_stream"}

    def _handle_update(
        self,
        update: Any,  # noqa: ANN401
        on_devices_snapshot: _DevicesSnapshotHandler,
        on_status_update: Callable[[str, str, dict[str, Any]], None],
        on_device_removed: Callable[[str], None] | None = None,
    ) -> None:
        """Dispatch a single LightDeviceUpdate.

        Extracted out of the stream loop so the caller can wrap each
        update in try/except — one bad update must not kill the inner
        async-for loop (#119).

        A `snapshot_update` carrying `update_type=REMOVE` is a device
        deletion (#422): it goes to `on_device_removed` and is never merged.
        With no removal handler wired the update is dropped, not merged —
        merging the stripped residual record is what produced ghost
        "Unnamed" devices.
        """
        update_kind = update.WhichOneof("update")
        if update_kind == "status_update":
            try:
                device_id = update.device_id.hub_light_device_id.device_id
            except AttributeError:
                _LOGGER.debug("Could not extract device_id from update")
                return

            status = update.status_update.status
            status_name = status.WhichOneof("status")
            if status_name is None:
                # The proto carried a `status` oneof case our compiled
                # `.proto` doesn't know — the same pattern as the
                # unknown-LightDevice oneof case `parse_device` probes
                # (#179, beta.6). When DEBUG is on, surface the inner
                # `status` proto's wire-shape + bytes so the new field
                # number is identifiable from a capture. Tiny protos
                # bypass redaction for the same reason as `parse_device`:
                # a ≤ 16-byte envelope has no room for PII.
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    try:
                        raw = status.SerializeToString()
                    except Exception:  # noqa: BLE001
                        return
                    if raw:
                        bytes_str = (
                            raw.hex()
                            if len(raw) <= _TINY_PROTO_THRESHOLD
                            else _redact_proto_bytes_to_hex(raw)
                        )
                        _LOGGER.debug(
                            "Unsupported LightDeviceStatus on device %s (%db) "
                            "wire-shape: %s, bytes: %s",
                            device_id,
                            len(raw),
                            _decode_proto_wire_shape(raw),
                            bytes_str,
                        )
                return

            op = int(update.status_update.update_type)
            payload: dict[str, Any] = {"op": op}
            if status_name in ("wire_input_status", "transmitter_status"):
                sub = getattr(status, status_name)
                if hasattr(sub, "is_alert"):
                    payload["is_alert"] = bool(sub.is_alert)
                if hasattr(sub, "type"):
                    payload["alarm_type"] = _ALARM_TYPE_NAMES.get(int(sub.type), "unspecified")
            elif status_name == "battery":
                # #506: without a branch here the delta fell through to the
                # coordinator's generic `else`, which recorded a presence flag
                # and rebuilt the device with the PREVIOUS reading. Nothing
                # repaired it afterwards — the fallback device snapshot is
                # skipped while a stream task is alive — so HA kept showing a
                # level Ajax had already moved past. Same alert rule as the
                # snapshot parser: 0 UNSPECIFIED / 1 OK are not an alert.
                # ⚠️ Both fields are plain proto3 scalars, so "absent" and
                # "zero" are the same bytes. Reading an empty or partial
                # sub-message literally would publish 0% on a healthy device
                # — a worse regression than the stale reading. Carry only what
                # is demonstrably present and let the coordinator keep the
                # rest: require known, ignore unknown (#504's lesson).
                bat = status.battery
                carried: dict[str, Any] = {}
                level = int(getattr(bat, "charge_level_percentage", 0))
                if level:
                    carried["level"] = level
                state = int(getattr(bat, "battery_state", 0))
                if state:  # 0 = BATTERY_STATE_UNSPECIFIED, i.e. not carried
                    carried["is_low"] = state != 1  # 1 = OK
                if carried:
                    payload["battery"] = carried
            elif status_name == "temperature":
                payload["value"] = status.temperature.value
            elif status_name == "life_quality":
                lq = status.life_quality
                values: dict[str, Any] = {}
                if lq.HasField("actual_temperature"):
                    values["temperature"] = lq.actual_temperature
                if lq.HasField("actual_humidity"):
                    values["humidity"] = lq.actual_humidity
                if lq.HasField("actual_co2"):
                    values["co2"] = lq.actual_co2
                if values:
                    payload["values"] = values
            elif status_name == "signal_strength":
                signal_int = int(status.signal_strength.device_signal_level)
                payload["value"] = _SIGNAL_LEVEL_MAP.get(signal_int, f"Unknown ({signal_int})")
            elif status_name == "gsm_status":
                gsm = status.gsm_status
                gsm_int = int(gsm.type) if hasattr(gsm, "type") else 0
                payload["values"] = {
                    "mobile_network_type": _GSM_TYPE_MAP.get(gsm_int, "Unknown"),
                    "gsm_connected": (int(gsm.status) == 2 if hasattr(gsm, "status") else False),
                }
            elif status_name == "monitoring":
                payload["value"] = (
                    bool(status.monitoring.cms_active)
                    if hasattr(status.monitoring, "cms_active")
                    else False
                )
            elif status_name == "sim_status":
                sim_int = (
                    int(status.sim_status.sim_card_status)
                    if hasattr(status.sim_status, "sim_card_status")
                    else 0
                )
                payload["value"] = _SIM_STATUS_MAP.get(sim_int, f"Unknown ({sim_int})")
            elif status_name == "nfc":
                payload["value"] = (
                    bool(status.nfc.enabled) if hasattr(status.nfc, "enabled") else True
                )
            elif status_name == "wifi_signal_level_status":
                # Sub-message wrapping the enum, not a plain int (#119).
                sub = getattr(status, "wifi_signal_level_status", None)
                payload["value"] = (
                    int(getattr(sub, "wifi_signal_level", 0)) if sub is not None else 0
                )
            elif status_name == "smart_lock":
                payload["value"] = _SMART_LOCK_STATE_MAP.get(int(status.smart_lock), "unknown")
            elif status_name == "lock_control_status":
                # Field 99 (#206): lock state pushed as a sub-message on current
                # firmware. Mapped empirically — see `_LOCK_CONTROL_STATE_MAP`.
                payload["value"] = _LOCK_CONTROL_STATE_MAP.get(
                    int(status.lock_control_status.state), "unknown"
                )

            on_status_update(device_id, status_name, payload)
        elif update_kind == "snapshot_update":
            if int(update.snapshot_update.update_type) == _UPDATE_TYPE_REMOVE:
                self._dispatch_device_removed(update, on_device_removed)
                return
            device = self.parse_device(update.snapshot_update.light_device)
            if device is not None:
                on_devices_snapshot([device])
        else:
            _LOGGER.debug("Unhandled device update kind: %s", update_kind)

    def _dispatch_device_removed(
        self,
        update: Any,  # noqa: ANN401
        on_device_removed: Callable[[str], None] | None,
    ) -> None:
        """Resolve a snapshot REMOVE's device id and hand it over (#422).

        The envelope `device_id` is authoritative; the residual
        `light_device` record is the fallback (it still carries its own id).
        The record itself is never merged — it arrives stripped server-side.
        """
        try:
            device_id = str(update.device_id.hub_light_device_id.device_id)
        except AttributeError:
            device_id = ""
        if not device_id:
            try:
                parsed = self.parse_device(update.snapshot_update.light_device)
            except Exception:  # noqa: BLE001
                parsed = None
            device_id = parsed.id if parsed is not None else ""
        if not device_id:
            _LOGGER.debug("Snapshot REMOVE carried no resolvable device id — dropped")
            return
        if on_device_removed is None:
            _LOGGER.debug(
                "Snapshot REMOVE for device %s with no removal handler wired — dropped",
                device_id,
            )
            return
        on_device_removed(device_id)

    # A dead stream that has stayed quiet at least this long (seconds) before
    # erroring looks like a network idle-timeout drop rather than a reset during
    # active traffic, so it's the signal to shorten the keepalive (#236).
    _KEEPALIVE_RETUNE_IDLE_SECONDS = 60.0

    def _maybe_retune_keepalive(self, exc: BaseException, last_msg_at: float | None) -> None:
        """Self-tune the channel keepalive down when an idle stream keeps dropping.

        Two guards keep this from making things worse:
        - A `GOAWAY too_many_pings` (ENHANCE_YOUR_CALM) means we're pinging *too*
          often, not too rarely — the opposite problem. Never shorten on it.
        - Only retune when the stream had gone quiet for a while before dying
          (an idle-timeout signature); a reset during active traffic is a
          one-off and must not ratchet the interval down on a healthy network.
        """
        detail = ""
        getter = getattr(exc, "debug_error_string", None)
        if callable(getter):
            try:
                detail = str(getter() or "")
            except Exception:  # noqa: BLE001
                detail = ""
        haystack = f"{exc} {detail}".lower()
        if "too_many_pings" in haystack or "enhance_your_calm" in haystack:
            _LOGGER.warning(
                "Ajax server rejected our gRPC keepalive pings as too frequent "
                "(too_many_pings); leaving the interval unchanged"
            )
            return
        if last_msg_at is None:
            return
        idle = asyncio.get_running_loop().time() - last_msg_at
        if idle >= self._KEEPALIVE_RETUNE_IDLE_SECONDS:
            self._client.reduce_keepalive()

    async def start_device_stream(
        self,
        space_id: str,
        on_devices_snapshot: _DevicesSnapshotHandler,
        on_status_update: Callable[[str, str, dict[str, Any]], None],
        on_device_removed: Callable[[str], None] | None = None,
    ) -> asyncio.Task[None]:
        """Start persistent gRPC stream for real-time device updates.

        Returns a background asyncio.Task that keeps the stream open indefinitely,
        reconnecting with exponential backoff on errors.

        on_devices_snapshot(devices) is called with the initial snapshot
        (`complete=True` — the space's complete device list) and on full
        snapshot_update events (`complete=False` — a single-device refresh).

        on_status_update(device_id, status_name, data) is called for each status
        change, where data contains {"op": int} (1=ADD, 2=UPDATE, 3=REMOVE).

        on_device_removed(device_id) is called when the stream reports a
        device deletion (`snapshot_update` with `update_type=REMOVE`, #422).
        """

        async def _run_stream() -> None:
            from v3.mobilegwsvc.service.stream_light_devices import (  # noqa: PLC0415
                endpoint_pb2_grpc,
                request_pb2,
            )

            backoff = _STREAM_FIRST_BACKOFF
            while True:
                # Monotonic time of the last message received on this attempt;
                # `None` until the first one. Used to tell an idle-timeout drop
                # (died after a quiet stretch → keepalive too slow) from a reset
                # during active traffic (don't retune off a one-off blip).
                last_msg_at: float | None = None
                channel: Any = None
                try:
                    channel = self._client._get_channel()
                    metadata = self._client._session.get_call_metadata()
                    stub = endpoint_pb2_grpc.StreamLightDevicesServiceStub(channel)
                    request = request_pb2.StreamLightDevicesRequest(space_id=space_id)
                    # timeout=None keeps the stream open indefinitely
                    stream = stub.execute(request, metadata=metadata, timeout=None)

                    async for msg in stream:
                        last_msg_at = asyncio.get_running_loop().time()
                        if msg.HasField("success"):
                            which = msg.success.WhichOneof("success")
                            if which == "snapshot":
                                devices: list[Device] = []
                                for light_device in msg.success.snapshot.light_devices:
                                    # Per-device guard: one bad LightDevice
                                    # (latent parser bug exposed by a new
                                    # oneof case — see #119) must not kill
                                    # the snapshot or trigger reconnect.
                                    try:
                                        device = self.parse_device(light_device)
                                    except Exception:  # noqa: BLE001
                                        _LOGGER.warning(
                                            "Skipping device in snapshot for space %s "
                                            "due to parse error",
                                            space_id,
                                            exc_info=True,
                                        )
                                        continue
                                    if device is not None:
                                        devices.append(device)
                                on_devices_snapshot(
                                    self._dedupe_and_track_aliases(devices), complete=True
                                )
                                # Reset backoff after successful snapshot
                                backoff = _STREAM_FIRST_BACKOFF
                            elif which == "updates":
                                for update in msg.success.updates.updates:
                                    # Per-update guard: one malformed update
                                    # (bad sub-message shape, unknown enum,
                                    # etc.) must not kill the inner loop.
                                    # See #119 hardening notes.
                                    try:
                                        self._handle_update(
                                            update,
                                            on_devices_snapshot,
                                            on_status_update,
                                            on_device_removed,
                                        )
                                    except Exception:  # noqa: BLE001
                                        _LOGGER.warning(
                                            "Skipping device update for space %s "
                                            "due to parse error",
                                            space_id,
                                            exc_info=True,
                                        )
                        elif msg.HasField("failure"):
                            _LOGGER.error(
                                "Device stream failure for space %s: %s",
                                space_id,
                                msg.failure,
                            )
                            break

                except asyncio.CancelledError:
                    # Another space's stream recreating the shared channel also
                    # cancels this call; only stop when this task is cancelled.
                    current = asyncio.current_task()
                    if current is None or current.cancelling():
                        _LOGGER.debug("Device stream task cancelled for space %s", space_id)
                        return
                    _LOGGER.debug("Channel closed under the stream for space %s", space_id)
                except Exception as exc:
                    # The backoff only returns to its start after a snapshot, so
                    # an outage warns once, not on every attempt.
                    _LOGGER.log(
                        logging.WARNING if backoff == _STREAM_FIRST_BACKOFF else logging.DEBUG,
                        "Device stream for space %s dropped (%s), reconnecting in %.0fs",
                        space_id,
                        getattr(_rpc_code(exc), "name", type(exc).__name__),
                        backoff,
                    )
                    _LOGGER.debug("Device stream error", exc_info=True)
                    self._maybe_retune_keepalive(exc, last_msg_at)
                    # Recreate the shared channel before retrying. The peer
                    # reset (UNAVAILABLE) can leave the channel half-open, and
                    # reconnecting onto it never recovers — the integration
                    # then goes silent until a full HA restart (#236). A fresh
                    # channel re-opens the stream cleanly (with any retuned
                    # keepalive); the server resends a snapshot, so device state
                    # re-syncs on its own. Not when Ajax answered with a refusal:
                    # the channel works, and closing it would make the other
                    # spaces reopen their streams for nothing.
                    try:
                        if _rpc_code(exc) not in _REFUSAL_CODES:
                            await self._client.reconnect_channel(channel)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001
                        _LOGGER.debug(
                            "Channel recreation failed for space %s; will retry",
                            space_id,
                            exc_info=True,
                        )

                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

        task: asyncio.Task[None] = asyncio.create_task(_run_stream())
        return task

    async def send_command(self, command: DeviceCommand) -> None:
        """Dispatch a device command to the right v3 DeviceCommand* service.

        action="on" / "off" → DeviceCommandDeviceOn / Off (relays, sockets,
        wall/light switches), action="brightness" → DeviceCommandBrightness
        (LightSwitch Dimmer). Raises DeviceCommandError on unsupported
        action / device_type or on a gRPC failure response.
        """
        if command.action == "on":
            await self._device_on(command)
        elif command.action == "off":
            await self._device_off(command)
        elif command.action == "brightness":
            await self._device_brightness(command)
        elif command.action == "bypass":
            await self._device_bypass(command)
        elif command.action == "siren_settings":
            await self._update_siren_settings(command)
        elif command.action in ("night_mode_arm", "always_active"):
            await self._update_arming_setting(command)
        else:
            raise DeviceCommandError(f"Unknown device command action: {command.action}")

    async def _update_siren_settings(self, command: DeviceCommand) -> None:
        """Change a siren's alarm duration and/or volume via UpdateHubDevice (#310).

        Wraps `UpdateHubDeviceService`, the generic per-device settings write the
        Ajax app uses. The two values ride a single `Update.siren_settings`
        (`CommonSirenPart.SirenSettings`) part; whichever field the command
        leaves as `None` is omitted so we never overwrite the other setting.
        Requires the account to have device-edit permission (server replies
        `permission_denied` otherwise), mirroring the bypass switch.
        """
        from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels.device import (  # noqa: PLC0415
            update_pb2,
        )
        from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels.device.common import (  # noqa: PLC0415
            common_siren_part_pb2,
        )
        from v3.mobilegwsvc.service.update_hub_device import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        if command.alarm_duration is None and command.siren_volume_level is None:
            raise DeviceCommandError("siren_settings command requires at least one value")

        siren_settings = common_siren_part_pb2.CommonSirenPart.SirenSettings()
        if command.alarm_duration is not None:
            siren_settings.alarm_duration = command.alarm_duration
        if command.siren_volume_level is not None:
            siren_settings.siren_volume_level = command.siren_volume_level

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.UpdateHubDeviceServiceStub(channel)
        request = request_pb2.UpdateHubDeviceRequest(
            hub_id=command.hub_id,
            device_id=command.device_id,
            object_type=_build_object_type(command.device_type),
            update=[update_pb2.Update(siren_settings=siren_settings)],
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            raise DeviceCommandError(f"siren_settings: {error}", reason=error)
        _LOGGER.debug(
            "Device %s siren_settings (duration=%s, volume=%s) OK",
            command.device_id,
            command.alarm_duration,
            command.siren_volume_level,
        )

    async def _update_arming_setting(self, command: DeviceCommand) -> None:
        """Change one of a detector's arming settings via UpdateHubDevice.

        "Arm in Night Mode" (#579) or "Always active" (#689), named by the
        command's action. Same request as the Ajax app's toggle: one `Update`
        carrying only that field of `CommonArmingPartSettings`. Both fields
        are `optional`, so the detector's other arming settings (delays,
        arming mode) are left alone. Needs device-edit permission, like the
        siren settings.
        """
        from systems.ajax.api.ecosystem.v2.commonmodels.device.common import (  # noqa: PLC0415
            always_active_pb2,
            common_arming_part_pb2,
        )
        from systems.ajax.api.ecosystem.v2.hubsvc.commonmodels.device import (  # noqa: PLC0415
            update_pb2,
        )
        from v3.mobilegwsvc.service.update_hub_device import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        setting = command.action
        enable = getattr(command, setting)
        if enable is None:
            raise DeviceCommandError(f"{setting} command requires a value")
        part = common_arming_part_pb2.CommonArmingPart
        if setting == "night_mode_arm":
            value = part.NIGHT_MODE_ARM_ENABLED if enable else part.NIGHT_MODE_ARM_DISABLED
        else:
            value = (
                always_active_pb2.ALWAYS_ACTIVE_ENABLED
                if enable
                else always_active_pb2.ALWAYS_ACTIVE_DISABLED
            )
        settings = part.CommonArmingPartSettings(**{setting: value})
        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.UpdateHubDeviceServiceStub(channel)
        request = request_pb2.UpdateHubDeviceRequest(
            hub_id=command.hub_id,
            device_id=command.device_id,
            object_type=_build_object_type(command.device_type),
            update=[update_pb2.Update(common_arming_part_settings=settings)],
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            # Logged as well as raised: the write of "Always active" is
            # unverified on real hardware, so a report needs the sent bytes.
            _LOGGER.debug(
                "Device %s (%s) %s=%s refused: %s (settings %s, answer %s)",
                command.device_id,
                command.device_type,
                setting,
                enable,
                error,
                settings.SerializeToString().hex(),
                response.failure.SerializeToString().hex(),
            )
            raise DeviceCommandError(f"{setting}: {error}", reason=error)
        _LOGGER.debug(
            "Device %s (%s) %s=%s OK (settings %s)",
            command.device_id,
            command.device_type,
            setting,
            enable,
            settings.SerializeToString().hex(),
        )

    async def _device_bypass(self, command: DeviceCommand) -> None:
        """Deactivate / reactivate a device via DeviceCommandDeviceBypass (#338).

        ⚠️ The enum names read backwards, and taking them at face value is the
        whole of #338. `BYPASS_ENGINEERING_DISABLE` disables the **bypass** —
        it reactivates the device. It does not engineering-disable the device.
        The triple is {clear, sensor-bypass, tamper-bypass}, not {whole,
        sensor, tamper}. So:

            deactivate  -> BYPASS_ENGINEERING_SENSOR   (2)
            reactivate  -> BYPASS_ENGINEERING_DISABLE  (1)

        Sending value 1 to deactivate is why every write was accepted and
        nothing happened: the hub was asked to clear a bypass the device did
        not have, which is a legitimate no-op it correctly reports as success.
        The same reading explains the reporter's `BYPASS_ONE_TIME_DISABLE`
        test, inert for the same reason, and why an app-side deactivation
        surfaces as `ENABLED_ENGINEER_BYPASS` (the app sends value 2).

        Because a success response is *not* evidence the hub acted, the caller
        still schedules an independent read-back — see `schedule_bypass_confirm`.
        """
        from v3.mobilegwsvc.service.device_command_device_bypass import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        # The one-time family mirrors the permanent one, and the Ajax app
        # clears each with its own value (#694).
        bypass = request_pb2.DeviceCommandDeviceBypassRequest
        bypass_type = {
            (True, False): bypass.BYPASS_ENGINEERING_SENSOR,
            (False, False): bypass.BYPASS_ENGINEERING_DISABLE,
            (True, True): bypass.BYPASS_ONE_TIME_SENSOR,
            (False, True): bypass.BYPASS_ONE_TIME_DISABLE,
        }[bool(command.bypass_enable), command.bypass_once]
        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.DeviceCommandDeviceBypassServiceStub(channel)
        request = request_pb2.DeviceCommandDeviceBypassRequest(
            hub_id=command.hub_id,
            device_id=command.device_id,
            object_type=_build_object_type(command.device_type),
            bypass_type=bypass_type,
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            raise DeviceCommandError(f"bypass: {error}", reason=error)
        _LOGGER.debug(
            "Device %s bypass=%s once=%s OK",
            command.device_id,
            bool(command.bypass_enable),
            command.bypass_once,
        )

    async def _device_on(self, command: DeviceCommand) -> None:
        from v3.mobilegwsvc.service.device_command_device_on import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.DeviceCommandDeviceOnServiceStub(channel)
        # Send channels exactly as given. Channelled devices (relay, socket,
        # wall/light switch) pass an explicit `[channel]`; a hub-attached
        # SmartLock (#219) passes `[1]` (CHANNEL_1) — the Ajax app always sends
        # the lock on/off command on channel 1 (decompiled), and an on/off with
        # no channel is accepted-but-inert.
        request = request_pb2.DeviceCommandDeviceOnRequest(
            hub_id=command.hub_id,
            device_id=command.device_id,
            device_type=_build_object_type(command.device_type),
            channels=command.channels,
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            raise DeviceCommandError(f"on: {error}", reason=error)
        _LOGGER.debug("Device %s on (channels=%s) OK", command.device_id, command.channels)

    async def _device_off(self, command: DeviceCommand) -> None:
        from v3.mobilegwsvc.service.device_command_device_off import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.DeviceCommandDeviceOffServiceStub(channel)
        # See `_device_on`: channels are sent as given (explicit per channel for
        # relays/switches, `[1]` for a hub-attached SmartLock #219).
        request = request_pb2.DeviceCommandDeviceOffRequest(
            hub_id=command.hub_id,
            device_id=command.device_id,
            device_type=_build_object_type(command.device_type),
            channels=command.channels,
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            raise DeviceCommandError(f"off: {error}", reason=error)
        _LOGGER.debug("Device %s off (channels=%s) OK", command.device_id, command.channels)

    async def _device_brightness(self, command: DeviceCommand) -> None:
        from v3.mobilegwsvc.service.device_command_brightness import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        if command.brightness is None:
            raise DeviceCommandError("brightness command requires a brightness value")

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.DeviceCommandBrightnessServiceStub(channel)
        # BRIGHTNESS_TYPE_ABSOLUTE=2 — the percentage we send is the new
        # absolute target, not a delta. HA's brightness slider is always
        # absolute, so this matches user intent.
        request = request_pb2.DeviceCommandBrightnessRequest(
            hub_id=command.hub_id,
            device_id=command.device_id,
            device_type=_build_object_type(command.device_type),
            brightness_in_percentage=command.brightness,
            channels=command.channels or [1],
            brightness_type=2,
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            raise DeviceCommandError(f"brightness: {error}", reason=error)
        _LOGGER.debug(
            "Device %s brightness=%s%% (channels=%s) OK",
            command.device_id,
            command.brightness,
            command.channels,
        )

    async def switch_smart_lock(self, space_id: str, smart_lock_id: str, action: int) -> None:
        """Lock / unlock / unlatch a SmartLock or LockBridge.

        action: 1=UNLOCK, 2=LOCK, 3=UNLATCH (constants exported as
        SMART_LOCK_ACTION_*). Raises SmartLockError on a failure response.
        """
        from v3.mobilegwsvc.service.switch_smart_lock import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.SwitchSmartLockServiceStub(channel)
        request = request_pb2.SwitchSmartLockRequest(
            space_id=space_id,
            smart_lock_id=smart_lock_id,
            action=action,
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error_type = response.failure.WhichOneof("error") or "unknown"
            raise SmartLockError(error_type)
        _LOGGER.debug("SmartLock %s in space %s: action=%s OK", smart_lock_id, space_id, action)

    async def probe_smart_locks(self, space_id: str, lock_device_ids: list[str]) -> None:
        """One-shot read-only probe (#206 Bug B) of the v2 `SmartLockService`.

        beta.7 showed `findAllBySpace` returns `success` with an *empty* list
        for Sebastian's Yale (Assa Abloy) locks, so `switch_smart_lock` getting
        `smart_lock_not_found` is not a wrong-id problem — the command service
        simply doesn't list these locks. This probe disambiguates the two
        remaining causes in one capture:

          1. ``findAllBySpace`` at our default client-version (baseline).
          2. ``findAllBySpace`` with a *bumped* client-version — the Ajax
             server silently gates feature fields on the reported version, so
             the Assa Abloy locks may only enumerate when we claim a newer app.
          3. ``findAllAvailableToAdd`` — if the locks surface here they exist
             at the bridge but aren't enrolled in the SmartLock service.

        DEBUG-only, device names are NOT logged, and every sub-call is guarded
        independently — a failure must never affect setup.
        """
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return

        _LOGGER.debug(
            "SmartLock probe (#206) space %s: hub-device lock ids=%s", space_id, lock_device_ids
        )
        try:
            from systems.ajax.api.mobile.v2.space.smartlock import (  # noqa: PLC0415
                find_all_available_to_add_pb2,
                find_all_by_space_pb2,
                smart_lock_service_endpoints_pb2_grpc,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("SmartLock probe (#206): proto import failed", exc_info=True)
            return

        channel = self._client._get_channel()
        stub = smart_lock_service_endpoints_pb2_grpc.SmartLockServiceStub(channel)

        # Probe 1 + 2: findAllBySpace at baseline and bumped client-version.
        for version in (CLIENT_VERSION, _PROBE_CLIENT_VERSION):
            await self._probe_find_all_by_space(stub, find_all_by_space_pb2, space_id, version)
        # Probe 3: findAllAvailableToAdd for both Assa Abloy variants.
        for lock_type in (_SMART_LOCK_TYPE_ASSA_ABLOY, _SMART_LOCK_TYPE_ASSA_ABLOY_NA):
            await self._probe_available_to_add(
                stub, find_all_available_to_add_pb2, space_id, lock_type
            )

    async def _probe_find_all_by_space(
        self,
        stub: Any,  # noqa: ANN401
        pb2: Any,  # noqa: ANN401
        space_id: str,
        version: str,
    ) -> None:
        """#206 helper: log the smart locks listed by findAllBySpace under the
        given reported client-version. Read-only and fully guarded."""
        metadata = _override_client_version(self._client._session.get_call_metadata(), version)
        try:
            request = pb2.FindAllSmartLocksBySpaceRequest(space_id=space_id)
            response = await stub.findAllBySpace(request, metadata=metadata, timeout=15)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "SmartLock probe (#206) findAllBySpace (cv=%s) failed", version, exc_info=True
            )
            return
        which = response.WhichOneof("response")
        if which != "success":
            _LOGGER.debug(
                "SmartLock probe (#206) findAllBySpace (cv=%s) returned %s (error=%s)",
                version,
                which,
                _failure_error_case(response, which),
            )
            return
        locks = response.success.smart_locks
        _LOGGER.debug(
            "SmartLock probe (#206) findAllBySpace (cv=%s): %d lock(s)", version, len(locks)
        )
        for sl in locks:
            details = sl.details
            _LOGGER.debug(
                "SmartLock probe (#206) findAllBySpace (cv=%s): in_space_id=%s details_id=%s "
                "external_id=%s serial=%s type=%s lock_status=%s connection=%s",
                version,
                sl.id,
                details.id,
                details.external_id,
                details.serial_number,
                int(details.type),
                int(details.status.lock_status),
                int(details.status.connection_status),
            )

    async def _probe_available_to_add(
        self,
        stub: Any,  # noqa: ANN401
        pb2: Any,  # noqa: ANN401
        space_id: str,
        lock_type: int,
    ) -> None:
        """#206 helper: log the smart locks that exist at the bridge but may
        not be enrolled in the SmartLock service. Read-only and fully guarded."""
        metadata = self._client._session.get_call_metadata()
        try:
            request = pb2.FindAllSmartLocksAvailableToAddRequest(space_id=space_id, type=lock_type)
            response = await stub.findAllAvailableToAdd(request, metadata=metadata, timeout=15)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "SmartLock probe (#206) findAllAvailableToAdd (type=%s) failed",
                lock_type,
                exc_info=True,
            )
            return
        which = response.WhichOneof("response")
        if which != "success":
            _LOGGER.debug(
                "SmartLock probe (#206) findAllAvailableToAdd (type=%s) returned %s (error=%s)",
                lock_type,
                which,
                _failure_error_case(response, which),
            )
            return
        locks = response.success.smart_locks
        _LOGGER.debug(
            "SmartLock probe (#206) findAllAvailableToAdd (type=%s): %d lock(s)",
            lock_type,
            len(locks),
        )
        for entry in locks:
            sl = entry.smart_lock
            _LOGGER.debug(
                "SmartLock probe (#206) findAllAvailableToAdd (type=%s): external_id=%s "
                "serial=%s type=%s addition_status=%s lock_status=%s connection=%s",
                lock_type,
                sl.external_id,
                sl.serial_number,
                int(sl.type),
                int(entry.addition_status),
                int(sl.status.lock_status),
                int(sl.status.connection_status),
            )

    async def capture_photo(self, hub_id: str, device_id: str, device_type: str) -> str | None:
        """Capture a photo using v2 PhotoOnDemandService.

        Returns device_id as a signal that capture was triggered successfully,
        or None on failure. The actual photo URL is delivered via FCM push.
        """
        v2_device_type = PHOD_V2_DEVICE_TYPES.get(device_type)
        if v2_device_type is None:
            _LOGGER.warning(
                "No v2 PhotoOnDemand device type mapped for family %s (device %s); "
                "sending MOTION_CAM, which the hub may reject",
                device_type,
                device_id,
            )
            v2_device_type = 1

        # Build raw protobuf request bytes
        # Field 1: hub_id (string), Field 2: device_id (string), Field 3: device_type (varint)
        request_bytes = (
            _encode_string_field(1, hub_id)
            + _encode_string_field(2, device_id)
            + _encode_varint_field(3, v2_device_type)
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()

        method = channel.unary_unary(
            "/systems.ajax.mobile.v2.service.hub.company.media.PhotoOnDemandService/capturePhoto",
            request_serializer=lambda x: x,
            response_deserializer=lambda x: x,
        )

        try:
            raw_response = await method(request_bytes, metadata=metadata, timeout=30)
            # Check response: 0x0a = field 1 (success), 0x12 = field 2 (error)
            if raw_response and raw_response[0:1] == b"\x0a":
                _LOGGER.debug("Photo capture triggered for %s", device_id)
                return device_id
            elif raw_response and b"ALREADY_PERFORMED" in raw_response:
                # Hub already took the photo — treat as success
                _LOGGER.debug("Photo already captured for %s, proceeding", device_id)
                return device_id
            else:
                _LOGGER.debug(
                    "Photo capture failed for %s: response=%s",
                    device_id,
                    raw_response.hex() if raw_response else "empty",
                )
                return None
        except Exception:
            _LOGGER.exception("Error capturing photo for %s", device_id)
            return None

    async def set_photo_on_demand_mode(
        self,
        hub_id: str,
        *,
        user_enabled: bool | None = None,
        scenario_enabled: bool | None = None,
    ) -> None:
        """Toggle hub-wide Photo on Demand mode (user and/or scenario channels).

        The request proto's two switches live in a oneof, so a single RPC
        only flips one of them; we issue one call per provided argument.
        At least one of `user_enabled` / `scenario_enabled` is required.
        Idempotent: re-sending the current value succeeds without error.
        """
        if user_enabled is None and scenario_enabled is None:
            raise DeviceCommandError(
                "set_photo_on_demand_mode requires user_enabled and/or scenario_enabled"
            )

        from v3.mobilegwsvc.service.device_command_photo_on_demand_mode import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.DeviceCommandPhotoOnDemandModeServiceStub(channel)
        request_cls = request_pb2.DeviceCommandPhotoOnDemandModeRequest
        user_modes = request_cls.PhotoOnDemandModeUser
        scenario_modes = request_cls.PhotoOnDemandModeScenario

        calls: list[tuple[str, request_pb2.DeviceCommandPhotoOnDemandModeRequest]] = []
        if user_enabled is not None:
            calls.append(
                (
                    "user",
                    request_cls(
                        hub_id=hub_id,
                        photo_on_demand_mode_user=(
                            user_modes.PHOTO_ON_DEMAND_MODE_USER_ENABLE
                            if user_enabled
                            else user_modes.PHOTO_ON_DEMAND_MODE_USER_DISABLE
                        ),
                    ),
                )
            )
        if scenario_enabled is not None:
            calls.append(
                (
                    "scenario",
                    request_cls(
                        hub_id=hub_id,
                        photo_on_demand_mode_scenario=(
                            scenario_modes.PHOTO_ON_DEMAND_MODE_SCENARIO_ENABLE
                            if scenario_enabled
                            else scenario_modes.PHOTO_ON_DEMAND_MODE_SCENARIO_DISABLE
                        ),
                    ),
                )
            )

        for label, request in calls:
            response = await stub.execute(request, metadata=metadata, timeout=15)
            if response.HasField("failure"):
                error = response.failure.WhichOneof("error") or "unknown"
                raise DeviceCommandError(f"photo_on_demand_mode {label}: {error}")
            _LOGGER.debug(
                "Hub %s photo_on_demand_mode.%s set OK",
                hub_id,
                label,
            )

    async def start_sound_test(self, hub_id: str, device_id: str, device_type: str) -> None:
        """Play a siren's test sound (#549), the app's *Test* button in siren settings.

        The siren picks the sound and how long it lasts; the request carries no
        duration. Raises `DeviceCommandError` with the server's failure case
        (`permission_denied`, `hub_offline`, `hub_busy`, …).
        """
        from v3.mobilegwsvc.service.device_command_stest_start import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.DeviceCommandSoundTestStartServiceStub(channel)
        request = request_pb2.DeviceCommandSoundTestStartRequest(
            hub_id=hub_id, device_id=device_id, object_type=_build_object_type(device_type)
        )
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            raise DeviceCommandError(f"sound_test: {error}", reason=error)
        _LOGGER.debug("Device %s sound test started", device_id)

    async def set_chimes_mode(self, hub_id: str, *, enable: bool) -> None:
        """Enable/disable the hub-wide Chime (#239).

        Hub-level setting (the toggle bottom-left of the Ajax app's security
        screen), so the request carries only `hub_id` + `chimes_status` — the
        same call the app's `ChimesModeGrpcApi.setHubChimes` issues. The
        `groups_statuses` branch (per-group chime) is intentionally not used.
        Raises `DeviceCommandError` carrying the server's failure-oneof case
        (`permission_denied` when the account lacks EDIT_CHIMES, `hub_offline`,
        `hub_busy`, …) so callers can map it to a translated error.
        """
        from v3.mobilegwsvc.service.device_command_chimes_mode import (  # noqa: PLC0415
            endpoint_pb2_grpc,
            request_pb2,
        )

        channel = self._client._get_channel()
        metadata = self._client._session.get_call_metadata()
        stub = endpoint_pb2_grpc.DeviceCommandChimesModeServiceStub(channel)
        request_cls = request_pb2.DeviceCommandChimesModeRequest
        status = request_cls.CHIMES_STATUS_ENABLE if enable else request_cls.CHIMES_STATUS_DISABLE
        request = request_cls(hub_id=hub_id, chimes_status=status)
        response = await stub.execute(request, metadata=metadata, timeout=15)
        if response.HasField("failure"):
            error = response.failure.WhichOneof("error") or "unknown"
            raise DeviceCommandError(f"chimes_mode: {error}", reason=error)
        _LOGGER.debug("Hub %s chimes_mode enable=%s OK", hub_id, enable)
