"""Focused tests for commands-only Ajax accounts."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

import pytest
from grpc import StatusCode
from grpc.aio import AioRpcError, Metadata
from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature
from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aegis_ajax.alarm_control_panel import (
    AjaxAlarmControlPanel,
    AjaxGroupAlarmControlPanel,
)
from custom_components.aegis_ajax.api.client import AjaxGrpcClient
from custom_components.aegis_ajax.api.models import Group, Space
from custom_components.aegis_ajax.api.session import InvalidCredentialsError
from custom_components.aegis_ajax.const import (
    ACCOUNT_ROLE_COMMANDS_ONLY,
    CONF_ACCOUNT_LABEL,
    CONF_ACCOUNT_ROLE,
    CONF_PRIMARY_ENTRY_ID,
    DOMAIN,
    ConnectionStatus,
    SecurityState,
)
from custom_components.aegis_ajax.coordinator import AjaxCobrandedCoordinator

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture(autouse=True)
def setup_entry() -> None:
    """Do not start a real integration while exercising the config flow."""
    with patch("custom_components.aegis_ajax.async_setup_entry", return_value=True):
        yield


def _client() -> MagicMock:
    client = MagicMock()
    client.connect = AsyncMock()
    client.login = AsyncMock()
    client.close = AsyncMock()
    client.session.session_token = "tok"
    client.session.user_hex_id = "hex"
    client.session.device_id = "device"
    return client


@pytest.mark.asyncio
async def test_commands_only_flow_requires_primary_and_persists_label(hass: HomeAssistant) -> None:
    primary = MockConfigEntry(
        domain=DOMAIN,
        title="Ajax Security (main@example.com)",
        unique_id="main@example.com",
        data={"email": "main@example.com", "spaces": ["space-1"]},
    )
    primary.add_to_hass(hass)
    client = _client()
    space = MagicMock()
    space.id = "space-1"
    space.name = "Home"
    with (
        patch("custom_components.aegis_ajax.config_flow.AjaxGrpcClient", return_value=client),
        patch("custom_components.aegis_ajax.config_flow.SpacesApi") as spaces_api,
    ):
        spaces_api.return_value.list_spaces = AsyncMock(return_value=[space])
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "email": "commands@example.com",
                "password": "secret",
                CONF_ACCOUNT_ROLE: ACCOUNT_ROLE_COMMANDS_ONLY,
                CONF_PRIMARY_ENTRY_ID: primary.entry_id,
                CONF_ACCOUNT_LABEL: "Night shift",
            },
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "select_spaces"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"spaces": ["space-1"]}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ACCOUNT_ROLE] == ACCOUNT_ROLE_COMMANDS_ONLY
    assert result["data"][CONF_PRIMARY_ENTRY_ID] == primary.entry_id
    assert result["data"][CONF_ACCOUNT_LABEL] == "Night shift"
    assert result["data"]["spaces"] == ["space-1"]


@pytest.mark.asyncio
async def test_commands_only_flow_rejects_missing_primary(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "email": "commands@example.com",
            "password": "secret",
            CONF_ACCOUNT_ROLE: ACCOUNT_ROLE_COMMANDS_ONLY,
            CONF_ACCOUNT_LABEL: "Night shift",
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"] == "primary_account_required"


def test_commands_only_panel_is_labeled_and_arm_disarm_only() -> None:
    space = Space(
        id="space-1",
        hub_id="hub-1",
        name="Home",
        security_state=SecurityState.DISARMED,
        connection_status=ConnectionStatus.ONLINE,
        malfunctions_count=0,
        groups=(
            Group(
                id="group-1",
                space_id="space-1",
                name="Downstairs",
                security_state=SecurityState.DISARMED,
            ),
        ),
        group_mode_enabled=True,
    )
    primary = MagicMock()
    primary.spaces = {"space-1": space}
    primary.devices = {}
    primary.rooms = {}
    primary.alarmed_space_ids = set()
    primary.delay_overlays = {}
    primary.delay_panel_states = False
    primary._optimistic_space_states = {}
    primary.sync_delay_overlays = MagicMock()
    primary.async_set_updated_data = MagicMock()

    secondary = MagicMock()
    secondary.commands_only = True
    secondary.entry_id = "secondary-entry"
    secondary.account_label = "Night shift"
    secondary.spaces = primary.spaces
    secondary.devices = primary.devices
    secondary.rooms = primary.rooms
    secondary._primary_coordinator = primary
    secondary.primary_loaded = True
    secondary.config_entry.options = {}
    secondary.security_api.arm = AsyncMock()
    secondary.async_request_refresh = AsyncMock()

    panel = AjaxAlarmControlPanel(secondary, "space-1")

    assert panel.unique_id == "aegis_ajax_alarm_secondary-entry_space-1"
    assert panel.name == "Night shift"
    assert panel.supported_features == AlarmControlPanelEntityFeature.ARM_AWAY
    group_panel = AjaxGroupAlarmControlPanel(secondary, "space-1", "group-1")
    assert group_panel.unique_id == "aegis_ajax_alarm_secondary-entry_space-1_group_group-1"
    assert group_panel.name == "Night shift Downstairs"
    assert group_panel.supported_features == AlarmControlPanelEntityFeature.ARM_AWAY
    assert group_panel.available is True


def _pin_panel(own_options: dict, primary_options: dict) -> AjaxAlarmControlPanel:
    space = Space(
        id="space-1",
        hub_id="hub-1",
        name="Home",
        security_state=SecurityState.ARMED,
        connection_status=ConnectionStatus.ONLINE,
        malfunctions_count=0,
    )
    primary = MagicMock()
    primary.spaces = {"space-1": space}
    primary.devices = {}
    primary.config_entry.options = primary_options
    secondary = MagicMock()
    secondary.commands_only = True
    secondary.entry_id = "secondary-entry"
    secondary.account_label = "Night shift"
    secondary.spaces = primary.spaces
    secondary.devices = {}
    secondary.rooms = {}
    secondary._primary_coordinator = primary
    secondary.config_entry.options = own_options
    secondary.security_api.disarm = AsyncMock()
    panel = AjaxAlarmControlPanel(secondary, "space-1")
    panel.hass = MagicMock()
    panel.hass.async_add_executor_job = AsyncMock(side_effect=lambda func, *args: func(*args))
    return panel


async def test_commands_only_panel_falls_back_to_the_primary_pin() -> None:
    """A commands-only account without its own PIN can't disarm around the primary's."""
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.aegis_ajax.service_security import hash_pin

    primary_options = {"use_pin_code": True, "pin_code_hash": hash_pin("0123")}
    panel = _pin_panel({}, primary_options)
    assert panel.code_format is not None
    with pytest.raises(ServiceValidationError):
        await panel.async_alarm_disarm(None)
    panel.coordinator.security_api.disarm.assert_not_awaited()

    # The account's own PIN wins when it has one.
    own = {"use_pin_code": True, "pin_code_hash": hash_pin("9999")}
    panel = _pin_panel(own, primary_options)
    with pytest.raises(ServiceValidationError):
        await panel.async_alarm_disarm("0123")


def _commands_only_coordinator(*tokens: str) -> AjaxCobrandedCoordinator:
    """Restored session "old"; each login brings the next token."""
    client = AjaxGrpcClient("a@example.com", "x")
    client._channel = MagicMock()
    client.session.set_session("old", "hex")

    async def login() -> None:
        await asyncio.sleep(0)
        client.session.set_session(next(new), "hex")

    new = iter(tokens)
    client.login = AsyncMock(side_effect=login)
    with patch.object(DataUpdateCoordinator, "__init__", return_value=None):
        coordinator = AjaxCobrandedCoordinator(
            hass=MagicMock(), client=client, space_ids=["space-1"], commands_only=True
        )
    coordinator.hass = MagicMock()
    coordinator.config_entry = MagicMock()
    return coordinator


def _security_stub(accepted: str) -> MagicMock:
    """A security service that only takes commands signed with one token."""

    async def answer(_request: object, metadata: Any, timeout: float) -> MagicMock:  # noqa: ANN401, ASYNC109
        if accepted not in {value for _key, value in metadata}:
            raise AioRpcError(StatusCode.UNAUTHENTICATED, Metadata(), Metadata())
        return MagicMock(HasField=lambda _field: False)

    return MagicMock(disarm=AsyncMock(side_effect=answer), arm=AsyncMock(side_effect=answer))


_SECURITY_STUB = (
    "systems.ajax.api.mobile.v2.space.security."
    "space_security_endpoints_pb2_grpc.SpaceSecurityServiceStub"
)


async def test_an_expired_session_is_renewed_and_the_command_sent_again() -> None:
    coordinator = _commands_only_coordinator("new")
    stub = _security_stub("new")
    with patch(_SECURITY_STUB, return_value=stub):
        # Two commands at once share one login.
        await asyncio.gather(
            coordinator.security_api.disarm("space-1"), coordinator.security_api.arm("space-1")
        )
    coordinator._client.login.assert_awaited_once()
    assert stub.disarm.await_count == 2
    assert stub.arm.await_count == 2


async def test_a_command_is_only_sent_again_once_and_only_for_the_session() -> None:
    coordinator = _commands_only_coordinator("also-rejected")
    stub = _security_stub("never")
    with patch(_SECURITY_STUB, return_value=stub), pytest.raises(AioRpcError):
        await coordinator.security_api.disarm("space-1")
    assert stub.disarm.await_count == 2

    stub.disarm = AsyncMock(side_effect=AioRpcError(StatusCode.UNAVAILABLE, Metadata(), Metadata()))
    coordinator._client.login.reset_mock()
    with patch(_SECURITY_STUB, return_value=stub), pytest.raises(AioRpcError):
        await coordinator.security_api.disarm("space-1")
    stub.disarm.assert_awaited_once()
    coordinator._client.login.assert_not_awaited()


async def test_a_refused_renewal_asks_the_user_to_log_in() -> None:
    coordinator = _commands_only_coordinator()
    coordinator._client.login = AsyncMock(side_effect=InvalidCredentialsError("bad"))
    coordinator.update_interval = None
    with patch(_SECURITY_STUB, return_value=_security_stub("new")):
        for _ in range(2):
            with pytest.raises(ConfigEntryAuthFailed):
                await coordinator.security_api.disarm("space-1")
    coordinator._client.login.assert_awaited_once()
    coordinator.config_entry.async_start_reauth.assert_called_with(coordinator.hass)
    # It has no poll of its own, and must not get one.
    assert coordinator.update_interval is None
