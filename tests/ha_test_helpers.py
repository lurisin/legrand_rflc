"""Home Assistant test helpers, from whichever test package is installed.

From Home Assistant 2026.11, core publishes its own test package,
pytest-homeassistant (module pytest_homeassistant).
pytest-homeassistant-custom-component stopped at Home Assistant 2026.10.4.
"""

from __future__ import annotations

try:
    from pytest_homeassistant.common import MockConfigEntry
except ImportError:  # pytest-homeassistant-custom-component
    from pytest_homeassistant_custom_component.common import MockConfigEntry

__all__ = ["MockConfigEntry"]
