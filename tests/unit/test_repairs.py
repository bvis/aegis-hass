"""Tests for the repairs helper module."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aegis_ajax.const import DOMAIN
from custom_components.aegis_ajax.repairs import (
    DOCS_BASE_URL,
    ISSUE_FCM_CREDENTIALS_INVALID,
    ISSUE_FCM_NOT_CONFIGURED,
    ISSUE_GRPCIO_VERSION_MISMATCH,
    ISSUE_HTS_CHRONIC_FAILURE,
    ISSUE_HUB_OFFLINE_24H,
    MIN_GRPCIO_VERSION,
    FcmCredentialsRepairFlow,
    _parse_version,
    async_check_grpcio_version,
    async_clear_fcm_credentials_invalid,
    async_clear_fcm_not_configured,
    async_clear_hts_chronic_failure,
    async_clear_hub_offline,
    async_clear_service_pin_transitions,
    async_create_fix_flow,
    async_register_fcm_credentials_invalid,
    async_register_fcm_not_configured,
    async_register_hts_chronic_failure,
    async_register_hub_offline,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.typing import ClientSessionGenerator


class TestHubOfflineRepair:
    def test_register_calls_create_with_per_space_id(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create:
            async_register_hub_offline(hass, space_id="s1", hub_name="Home", hours_offline=30)

        create.assert_called_once()
        args, kwargs = create.call_args
        assert args[0] is hass
        assert args[1] == DOMAIN
        # issue_id is namespaced per space so multi-space installs don't collide
        assert args[2] == f"{ISSUE_HUB_OFFLINE_24H}:s1"
        assert kwargs["translation_key"] == ISSUE_HUB_OFFLINE_24H
        assert kwargs["translation_placeholders"]["hub_name"] == "Home"
        assert kwargs["translation_placeholders"]["hours_offline"] == "30"
        assert kwargs["is_fixable"] is False

    def test_clear_calls_delete_with_same_id(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete:
            async_clear_hub_offline(hass, space_id="s1")

        delete.assert_called_once_with(hass, DOMAIN, f"{ISSUE_HUB_OFFLINE_24H}:s1")


class TestHtsChronicFailureRepair:
    def test_register_calls_create(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create:
            async_register_hts_chronic_failure(hass, space_id="s1", minutes_failing=45)

        create.assert_called_once()
        args, kwargs = create.call_args
        assert args[2] == f"{ISSUE_HTS_CHRONIC_FAILURE}:s1"
        assert kwargs["translation_placeholders"]["minutes_failing"] == "45"

    def test_clear_calls_delete(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete:
            async_clear_hts_chronic_failure(hass, space_id="s1")

        delete.assert_called_once_with(hass, DOMAIN, f"{ISSUE_HTS_CHRONIC_FAILURE}:s1")


class TestFcmCredentialsRepair:
    def test_register_per_entry(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create:
            async_register_fcm_credentials_invalid(hass, entry_id="entry-abc")

        create.assert_called_once()
        args, _ = create.call_args
        assert args[2] == f"{ISSUE_FCM_CREDENTIALS_INVALID}:entry-abc"

    def test_clear_per_entry(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete:
            async_clear_fcm_credentials_invalid(hass, entry_id="entry-abc")

        delete.assert_called_once_with(hass, DOMAIN, f"{ISSUE_FCM_CREDENTIALS_INVALID}:entry-abc")

    def test_register_marks_fixable_and_carries_entry_id_in_data(self) -> None:
        """is_fixable=True and the entry_id is in `data` so the fix flow can find it."""
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create:
            async_register_fcm_credentials_invalid(hass, entry_id="entry-abc")

        kwargs = create.call_args.kwargs
        assert kwargs["is_fixable"] is True
        assert kwargs["data"] == {"entry_id": "entry-abc"}


class TestFcmNotConfiguredRepair:
    def test_register_per_entry(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create:
            async_register_fcm_not_configured(hass, entry_id="entry-abc")

        create.assert_called_once()
        args, kwargs = create.call_args
        assert args[2] == f"{ISSUE_FCM_NOT_CONFIGURED}:entry-abc"
        # `not configured` is a WARNING — feature missing, not an error. `invalid`
        # stays ERROR because the user actively configured wrong values.
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

        assert kwargs["severity"] == ir.IssueSeverity.WARNING
        assert kwargs["is_fixable"] is True
        assert kwargs["data"] == {"entry_id": "entry-abc"}

    def test_clear_per_entry(self) -> None:
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete:
            async_clear_fcm_not_configured(hass, entry_id="entry-abc")

        delete.assert_called_once_with(hass, DOMAIN, f"{ISSUE_FCM_NOT_CONFIGURED}:entry-abc")


class TestParseVersion:
    def test_clean_semver(self) -> None:
        assert _parse_version("1.60.0") == (1, 60, 0)

    def test_two_components(self) -> None:
        assert _parse_version("1.60") == (1, 60)

    def test_pep440_pre_release_suffix_stripped(self) -> None:
        # `1.60.0rc1` should compare as if it were `1.60.0`. Stripping per
        # component preserves comparability with clean releases.
        assert _parse_version("1.60.0rc1") == (1, 60, 0)

    def test_post_release_suffix_stripped(self) -> None:
        # The `post1` segment has no leading digit so the parser stops there;
        # `1.60.0.post1` compares the same as `1.60.0`, which is the right
        # ordering for repair purposes (post-release ≥ release).
        assert _parse_version("1.60.0.post1") == (1, 60, 0)

    def test_garbage_returns_zero_so_repair_fires(self) -> None:
        # Empty / non-numeric strings must look "definitely too old" so the
        # caller raises the repair instead of silently swallowing the error.
        assert _parse_version("") == (0,)
        assert _parse_version("foo") == (0,)


class TestAsyncCheckGrpcioVersion:
    def test_current_version_clears_repair(self) -> None:
        """The dev container ships >= the floor, so the call clears the issue."""
        hass = MagicMock()
        with patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete:
            async_check_grpcio_version(hass)

        delete.assert_called_once_with(hass, DOMAIN, ISSUE_GRPCIO_VERSION_MISMATCH)

    def test_too_old_grpc_raises_repair(self) -> None:
        """A grpc.__version__ below MIN_GRPCIO_VERSION must surface the repair."""
        hass = MagicMock()
        fake_grpc = MagicMock()
        fake_grpc.__version__ = "1.50.0"
        with (
            patch.dict("sys.modules", {"grpc": fake_grpc}),
            patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create,
        ):
            async_check_grpcio_version(hass)

        create.assert_called_once()
        kwargs = create.call_args.kwargs
        assert kwargs["translation_key"] == ISSUE_GRPCIO_VERSION_MISMATCH
        assert kwargs["translation_placeholders"]["current"] == "1.50.0"
        assert kwargs["translation_placeholders"]["required"] == MIN_GRPCIO_VERSION
        assert kwargs["is_fixable"] is False

    def test_pre_release_above_floor_clears(self) -> None:
        """`1.60.0rc1` must not trigger the repair just because of the suffix."""
        hass = MagicMock()
        fake_grpc = MagicMock()
        fake_grpc.__version__ = "1.60.0rc1"
        with (
            patch.dict("sys.modules", {"grpc": fake_grpc}),
            patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete,
            patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create,
        ):
            async_check_grpcio_version(hass)

        delete.assert_called_once()
        create.assert_not_called()

    def test_missing_grpc_module_does_not_raise_repair(self) -> None:
        """If grpc itself can't be imported, leave HA core to surface that."""
        hass = MagicMock()

        # Simulate ImportError by clearing grpc from sys.modules so the
        # `import grpc` inside the function raises (no replacement entry).
        import builtins

        original_import = builtins.__import__

        def _fail_grpc(name: str, *args: object, **kwargs: object) -> object:
            if name == "grpc":
                raise ImportError("simulated")
            return original_import(name, *args, **kwargs)

        with (
            patch.object(builtins, "__import__", side_effect=_fail_grpc),
            patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create,
            patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete,
        ):
            async_check_grpcio_version(hass)

        create.assert_not_called()
        delete.assert_not_called()


class TestFcmCredentialsRepairFlow:
    @staticmethod
    def _make_hass(entry: MagicMock | None) -> MagicMock:
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = entry
        return hass

    @pytest.mark.asyncio
    async def test_init_no_input_shows_form_with_existing_creds_prefilled(self) -> None:
        entry = MagicMock()
        entry.data = {
            "fcm_project_id": "old-proj",
            "fcm_app_id": "old-app",
            "fcm_api_key": "old-key",
            "fcm_sender_id": "old-sender",
        }
        entry.options = {}
        flow = FcmCredentialsRepairFlow("entry-abc")
        flow.hass = self._make_hass(entry)
        flow.async_show_form = MagicMock(return_value={"type": "form"})
        flow.add_suggested_values_to_schema = MagicMock(return_value="schema")

        await flow.async_step_init(None)

        flow.async_show_form.assert_called_once()
        assert flow.async_show_form.call_args.kwargs["step_id"] == "init"
        # Pre-filled with the currently-stored (broken) creds so the user
        # can edit only what's wrong rather than re-typing everything.
        suggested = flow.add_suggested_values_to_schema.call_args[0][1]
        assert suggested["fcm_project_id"] == "old-proj"
        assert suggested["fcm_api_key"] == "old-key"

    async def test_opened_from_repairs_it_shows_the_form_and_then_saves(
        self,
        hass: HomeAssistant,
        hass_client: ClientSessionGenerator,
        enable_custom_integrations: None,
    ) -> None:
        """Through the address the Repairs page calls (#742). Home Assistant
        gives the first step the issue id as input: that used to count as a
        submit, so the form never showed and the id ended up in the entry."""
        entry = MockConfigEntry(
            domain=DOMAIN, data={"email": "u@x", "issue_id": "left by an old version"}
        )
        entry.add_to_hass(hass)
        hass.config.components.add(DOMAIN)
        assert await async_setup_component(hass, "repairs", {})
        await hass.async_block_till_done()
        async_register_fcm_not_configured(hass, entry_id=entry.entry_id)
        client = await hass_client()
        creds = {
            "fcm_project_id": "proj",
            "fcm_app_id": "app",
            "fcm_api_key": "key",
            "fcm_sender_id": "sender",
        }

        with patch.object(hass.config_entries, "async_schedule_reload") as reload:
            response = await client.post(
                "/api/repairs/issues/fix",
                json={
                    "handler": DOMAIN,
                    "issue_id": f"{ISSUE_FCM_NOT_CONFIGURED}:{entry.entry_id}",
                },
            )
            opened = await response.json()

            assert opened["type"] == "form"
            reload.assert_not_called()

            response = await client.post(f"/api/repairs/issues/fix/{opened['flow_id']}", json=creds)
            done = await response.json()

        assert done["type"] == "create_entry"
        assert dict(entry.data) == {"email": "u@x", **creds}
        reload.assert_called_once_with(entry.entry_id)

    @pytest.mark.asyncio
    async def test_init_with_input_writes_entry_and_reloads(self) -> None:
        entry = MagicMock()
        entry.data = {"email": "u@x", "fcm_project_id": "old"}
        entry.update_listeners = []
        flow = FcmCredentialsRepairFlow("entry-abc")
        flow.hass = self._make_hass(entry)
        flow.hass.config_entries.async_update_entry = MagicMock()
        flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})

        new_creds = {
            "fcm_project_id": "new-proj",
            "fcm_app_id": "new-app",
            "fcm_api_key": "new-key",
            "fcm_sender_id": "new-sender",
        }
        # The marker removal (#464) is exercised by its own test below; here
        # a real `Store` on a mock hass would fail on the unlink call.
        with patch(
            "custom_components.aegis_ajax.repairs.Store",
            return_value=MagicMock(async_remove=AsyncMock()),
        ):
            await flow.async_step_init(new_creds)

        # Existing entry data is preserved; only the four FCM fields rotate
        flow.hass.config_entries.async_update_entry.assert_called_once_with(
            entry, data={"email": "u@x", **new_creds}
        )
        flow.hass.config_entries.async_schedule_reload.assert_called_once_with("entry-abc")
        flow.async_create_entry.assert_called_once_with(data={})

    @pytest.mark.asyncio
    async def test_init_with_input_clears_the_rejected_marker_before_reloading(self) -> None:
        """#464 — the only other place the `fcm_rejected` marker is removed is
        downstream of the short-circuit that reads it, so a user who re-submits
        the same (correct) four values from this card got the same fingerprint
        and the same short-circuit: the remedy the warning prescribed could not
        undo the state it reported. Submitting the card is the user saying
        "try again" — it must always be a real retry, so the marker goes
        before the reload that runs the registration."""
        from custom_components.aegis_ajax.const import (
            FCM_REJECTED_STORAGE_KEY,
            FCM_STORAGE_VERSION,
        )

        entry = MagicMock()
        entry.data = {"email": "u@x", "fcm_project_id": "same"}
        entry.update_listeners = []
        flow = FcmCredentialsRepairFlow("entry-abc")
        flow.hass = self._make_hass(entry)
        flow.hass.config_entries.async_update_entry = MagicMock()
        flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})

        order: list[str] = []

        async def _remove() -> None:
            order.append("remove")

        def _reload(_entry_id: str) -> None:
            order.append("reload")

        store = MagicMock()
        store.async_remove = AsyncMock(side_effect=_remove)
        flow.hass.config_entries.async_schedule_reload = MagicMock(side_effect=_reload)

        with patch("custom_components.aegis_ajax.repairs.Store", return_value=store) as store_cls:
            await flow.async_step_init({"fcm_project_id": "same"})

        # The marker is per entry since #605
        store_cls.assert_called_once_with(
            flow.hass, FCM_STORAGE_VERSION, f"{FCM_REJECTED_STORAGE_KEY}_entry-abc"
        )
        store.async_remove.assert_awaited_once()
        assert order == ["remove", "reload"]

    @pytest.mark.asyncio
    async def test_init_aborts_if_entry_vanished(self) -> None:
        flow = FcmCredentialsRepairFlow("entry-gone")
        flow.hass = self._make_hass(None)
        flow.async_abort = MagicMock(return_value={"type": "abort"})

        await flow.async_step_init({"fcm_project_id": "x"})

        flow.async_abort.assert_called_once_with(reason="entry_missing")
        flow.hass.config_entries.async_schedule_reload.assert_not_called()


class TestAsyncCreateFixFlow:
    @pytest.mark.asyncio
    async def test_returns_fcm_flow_for_fcm_issue(self) -> None:
        hass = MagicMock()
        flow = await async_create_fix_flow(
            hass, f"{ISSUE_FCM_CREDENTIALS_INVALID}:entry-abc", {"entry_id": "entry-abc"}
        )
        assert isinstance(flow, FcmCredentialsRepairFlow)
        assert flow._entry_id == "entry-abc"

    @pytest.mark.asyncio
    async def test_falls_back_to_data_entry_id_when_data_missing(self) -> None:
        """If `data` was lost, recover the entry id from the namespaced issue id."""
        hass = MagicMock()
        flow = await async_create_fix_flow(hass, f"{ISSUE_FCM_CREDENTIALS_INVALID}:entry-xyz", None)
        assert isinstance(flow, FcmCredentialsRepairFlow)
        assert flow._entry_id == "entry-xyz"

    @pytest.mark.asyncio
    async def test_returns_fcm_flow_for_not_configured_issue(self) -> None:
        """`fcm_not_configured` uses the same form as `fcm_credentials_invalid`."""
        hass = MagicMock()
        flow = await async_create_fix_flow(
            hass, f"{ISSUE_FCM_NOT_CONFIGURED}:entry-abc", {"entry_id": "entry-abc"}
        )
        assert isinstance(flow, FcmCredentialsRepairFlow)
        assert flow._entry_id == "entry-abc"

    @pytest.mark.asyncio
    async def test_falls_back_to_confirm_flow_for_unknown_issue(self) -> None:
        from homeassistant.components.repairs import ConfirmRepairFlow

        hass = MagicMock()
        flow = await async_create_fix_flow(hass, "some_other_issue", None)
        assert isinstance(flow, ConfirmRepairFlow)


class TestLearnMoreAnchorsResolve:
    """Every Repair's "Learn more" link must land on a real README section.

    These are `learn_more_url` values built from `DOCS_BASE_URL`, i.e. fragment
    links into the README. A fragment that matches nothing silently drops the
    user at the top of a 600-line document — it doesn't 404, so nothing catches
    it. Two of them were broken this way (`push-notifications-fcm`, used by
    three FCM repairs, and `hub-network`) until explicit `<a id="...">` anchors
    were added. The anchors are explicit precisely so that rewording a heading
    can't break the links again; this test fails if one is removed.
    """

    @staticmethod
    def _repo_root() -> Path:
        return Path(__file__).resolve().parents[2]

    def _readme_targets(self) -> set[str]:
        text = (self._repo_root() / "README.md").read_text(encoding="utf-8")
        targets: set[str] = set()
        # GitHub auto-generates a slug per heading.
        for heading in re.findall(r"^#{1,6}\s+(.*)$", text, re.MULTILINE):
            slug = re.sub(r"[^a-z0-9\s-]", "", heading.strip().lower())
            targets.add(slug.replace(" ", "-"))
        # Plus any explicit anchor.
        targets.update(re.findall(r"<a\s+id=\"([^\"]+)\"", text))
        return targets

    def _code_anchors(self) -> set[str]:
        source = (self._repo_root() / "custom_components" / "aegis_ajax" / "repairs.py").read_text(
            encoding="utf-8"
        )
        return set(re.findall(r"DOCS_BASE_URL\}([a-z0-9-]+)", source))

    def test_every_repair_anchor_exists_in_readme(self) -> None:
        anchors = self._code_anchors()
        # Guard the guard: if the extraction regex ever stops matching, an
        # empty set would make this test vacuously pass.
        assert len(anchors) >= 4, f"anchor extraction looks broken: {anchors}"
        missing = sorted(anchors - self._readme_targets())
        assert not missing, f"Repair learn_more_url anchors not found in README: {missing}"

    def test_docs_base_url_points_at_the_readme(self) -> None:
        assert DOCS_BASE_URL.endswith("#")


class TestIssuesBelongToTheirEntry:
    """HA 2026.11+ deletes an entry's issues with it; older cores reject the keyword."""

    @pytest.mark.parametrize("supported", [True, False])
    def test_entry_scoped_issue_passes_config_entry_id_only_when_supported(
        self, supported: bool
    ) -> None:
        hass = MagicMock()
        with (
            patch("custom_components.aegis_ajax.repairs._ISSUES_TAKE_ENTRY", supported),
            patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create,
        ):
            async_register_fcm_not_configured(hass, entry_id="entry-abc")

        kwargs = create.call_args.kwargs
        if supported:
            assert kwargs["config_entry_id"] == "entry-abc"
        else:
            assert "config_entry_id" not in kwargs

    def test_removed_entry_is_not_named(self) -> None:
        """The newer core raises for an unknown entry, so a removed account isn't named."""
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = None
        with (
            patch("custom_components.aegis_ajax.repairs._ISSUES_TAKE_ENTRY", True),
            patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create,
        ):
            async_register_fcm_not_configured(hass, entry_id="entry-abc")

        assert "config_entry_id" not in create.call_args.kwargs

    def test_clear_service_pin_transitions_only_touches_that_entry(self) -> None:
        hass = MagicMock()
        registry = MagicMock()
        registry.issues = {
            (DOMAIN, "service_pin_required:force_arm:entry-abc"): None,
            (DOMAIN, "service_pin_required:disarm:entry-abc"): None,
            (DOMAIN, "service_pin_required:force_arm:entry-other"): None,
            (DOMAIN, "fcm_not_configured:entry-abc"): None,
            ("other_domain", "service_pin_required:force_arm:entry-abc"): None,
        }
        with (
            patch("custom_components.aegis_ajax.repairs.ir.async_get", return_value=registry),
            patch("custom_components.aegis_ajax.repairs.ir.async_delete_issue") as delete,
        ):
            async_clear_service_pin_transitions(hass, entry_id="entry-abc")

        deleted = sorted(c.args[2] for c in delete.call_args_list)
        assert deleted == [
            "service_pin_required:disarm:entry-abc",
            "service_pin_required:force_arm:entry-abc",
        ]

    def test_space_scoped_issue_never_names_an_entry(self) -> None:
        hass = MagicMock()
        with (
            patch("custom_components.aegis_ajax.repairs._ISSUES_TAKE_ENTRY", True),
            patch("custom_components.aegis_ajax.repairs.ir.async_create_issue") as create,
        ):
            async_register_hub_offline(hass, space_id="space-1", hub_name="Hub", hours_offline=24)

        assert "config_entry_id" not in create.call_args.kwargs

    def test_detection_matches_the_installed_core(self) -> None:
        import inspect  # noqa: PLC0415

        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

        from custom_components.aegis_ajax import repairs  # noqa: PLC0415

        expected = "config_entry_id" in inspect.signature(ir.async_create_issue).parameters
        assert expected is repairs._ISSUES_TAKE_ENTRY
