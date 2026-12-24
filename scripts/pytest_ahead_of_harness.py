"""Run pytest on a Home Assistant core newer than its test harness expects.

pytest-homeassistant-custom-component can be a release or two behind the core
(2026.10 while users ran 2026.12). Two things stop it there: it imports httpx
before the core gets to alias it, and it imports a logger helper that moved.
Delete this once the harness catches up.
"""

from __future__ import annotations

import sys

import homeassistant  # noqa: F401  (first: it aliases httpx)
import homeassistant.components.logger as ha_logger
import pytest
from homeassistant.components.logger import helpers

if not hasattr(ha_logger, "_clear_logger_overwrites"):
    ha_logger._clear_logger_overwrites = helpers._clear_logger_overwrites

sys.path.insert(0, ".")
sys.exit(pytest.main(sys.argv[1:]))
