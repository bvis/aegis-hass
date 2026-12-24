"""Tests for the labels the integration creates."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aegis_ajax import (
    _DEVICE_CLASS_LABELS,
    _LABEL_RULES,
    _RENAMED_LABEL_IDS,
    _async_apply_labels,
)
from custom_components.aegis_ajax.const import DOMAIN, LABELS

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


class TestAutoLabeling:
    """Against the real registries: Home Assistant picks a label's id, not us (#747)."""

    @staticmethod
    def _entry(hass: HomeAssistant) -> MockConfigEntry:
        entry = MockConfigEntry(domain=DOMAIN)
        entry.add_to_hass(hass)
        return entry

    @staticmethod
    def _entity(
        hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str, **kwargs: str
    ) -> str:
        return (
            er.async_get(hass)
            .async_get_or_create(domain, DOMAIN, key, config_entry=entry, **kwargs)
            .entity_id
        )

    @staticmethod
    def _labels(hass: HomeAssistant, entity_id: str) -> set[str]:
        entity = er.async_get(hass).async_get(entity_id)
        assert entity is not None
        return entity.labels

    @pytest.mark.parametrize("label_id", sorted(LABELS))
    async def test_every_label_id_is_the_one_home_assistant_generates(
        self, hass: HomeAssistant, label_id: str
    ) -> None:
        created = lr.async_get(hass).async_create(LABELS[label_id]["name"])

        assert created.label_id == label_id

    def test_every_rule_points_to_a_label(self) -> None:
        assert set(_LABEL_RULES) | set(_DEVICE_CLASS_LABELS.values()) <= set(LABELS)
        assert set(_RENAMED_LABEL_IDS.values()) <= set(LABELS)

    @pytest.mark.parametrize(
        ("domain", "attributes", "label_id"),
        [
            ("binary_sensor", {"original_device_class": "door"}, "aegis_doors_windows"),
            ("sensor", {"original_device_class": "battery"}, "aegis_batteries"),
            ("camera", {}, "aegis_cameras"),
            ("button", {"translation_key": "capture_photo"}, "aegis_cameras"),
            # The label follows the translation key, not the entity id (#612)
            ("sensor", {"translation_key": "ethernet_ip"}, "aegis_hub"),
        ],
    )
    async def test_entity_gets_a_label_that_exists(
        self, hass: HomeAssistant, domain: str, attributes: dict[str, str], label_id: str
    ) -> None:
        entry = self._entry(hass)
        entity_id = self._entity(hass, entry, domain, "one", **attributes)

        await _async_apply_labels(hass, entry)

        assert self._labels(hass, entity_id) == {label_id}
        # Only the labels in use are created
        assert set(lr.async_get(hass).labels) == {label_id}

    @pytest.mark.parametrize("key", ["restore_after_alarm", "siren_sound_test", "refresh_hub"])
    async def test_other_buttons_are_not_cameras(self, hass: HomeAssistant, key: str) -> None:
        """The intrusion blueprint presses every button with the cameras label."""
        entry = self._entry(hass)
        entity_id = self._entity(hass, entry, "button", "one", translation_key=key)

        await _async_apply_labels(hass, entry)

        assert self._labels(hass, entity_id) == set()

    async def test_entity_added_after_the_first_start_gets_its_label(
        self, hass: HomeAssistant
    ) -> None:
        entry = self._entry(hass)
        self._entity(hass, entry, "binary_sensor", "one", original_device_class="door")
        await _async_apply_labels(hass, entry)
        added = self._entity(hass, entry, "binary_sensor", "two", original_device_class="door")

        await _async_apply_labels(hass, entry)

        assert self._labels(hass, added) == {"aegis_doors_windows"}

    async def test_old_id_is_replaced_and_user_labels_stay(self, hass: HomeAssistant) -> None:
        entry = self._entry(hass)
        door = self._entity(hass, entry, "binary_sensor", "one", original_device_class="door")
        siren = self._entity(hass, entry, "button", "two", translation_key="siren_sound_test")
        registry = er.async_get(hass)
        labels = lr.async_get(hass)
        for name in ("aegis_door", "aegis_camera", "mine"):
            labels.async_create(name)
        registry.async_update_entity(door, labels={"aegis_door", "mine"})
        registry.async_update_entity(siren, labels={"aegis_camera"})
        # What older versions left behind: ids on entities with no label of their own
        del labels.labels["aegis_door"], labels.labels["aegis_camera"]

        await _async_apply_labels(hass, entry)

        assert self._labels(hass, door) == {"aegis_doors_windows", "mine"}
        assert self._labels(hass, siren) == set()

    async def test_old_id_stays_when_the_user_made_that_label(self, hass: HomeAssistant) -> None:
        entry = self._entry(hass)
        door = self._entity(hass, entry, "binary_sensor", "one", original_device_class="door")
        lr.async_get(hass).async_create("aegis_door")
        er.async_get(hass).async_update_entity(door, labels={"aegis_door"})

        await _async_apply_labels(hass, entry)

        assert self._labels(hass, door) == {"aegis_door", "aegis_doors_windows"}

    def test_blueprints_and_examples_use_labels_that_exist(self) -> None:
        root = Path(__file__).parents[2]
        files = [
            root / "docs" / "automations.yaml",
            *(root / "custom_components" / "aegis_ajax" / "blueprints").rglob("*.yaml"),
        ]
        used = {
            label
            for file in files
            for label in re.findall(r"label_entities\('([^']+)'\)", file.read_text())
        }

        assert used
        assert used <= set(LABELS)
