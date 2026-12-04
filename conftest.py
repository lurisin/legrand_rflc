"""Root conftest: the Home Assistant test package."""

from __future__ import annotations

import importlib.util

# From Home Assistant 2026.11 the test package is core's pytest-homeassistant;
# before, pytest-homeassistant-custom-component. Name the latter only when it
# is the one installed.
if importlib.util.find_spec("pytest_homeassistant") is None:
    pytest_plugins = "pytest_homeassistant_custom_component"
