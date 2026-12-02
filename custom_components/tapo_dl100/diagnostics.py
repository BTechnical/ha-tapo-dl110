"""Diagnostics download for Tapo DL100, with secrets and identifiers redacted.

The file a user downloads from the device page is usually attached to a public
issue, so nothing that identifies the account, the home or the network may
reach it. Saved settings go through Home Assistant's redactor with a deny
list; the lock's own reply goes through an allow list instead
(`summarize_device_info`), so a field added by a future firmware is left out
until someone decides it is safe.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .logic import summarize_device_info

TO_REDACT = {
    "cloud_username",
    "cloud_password",
    "ip",
    "name",
    "device_id",
    "terminal_uuid",
    "unique_id",
    "title",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for one lock."""
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    result: dict[str, Any] = {
        "entry": async_redact_data(
            {
                "title": entry.title,
                "unique_id": entry.unique_id,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            TO_REDACT,
        ),
    }
    if data is None:
        result["state"] = "not loaded"
        return result

    coordinator = data["coordinator"]
    api = data["api"]
    info = coordinator.data
    result["coordinator"] = {
        "last_update_success": coordinator.last_update_success,
        "update_interval_seconds": (
            coordinator.update_interval.total_seconds()
            if coordinator.update_interval
            else None
        ),
        "last_changed_by": coordinator.last_changed_by,
        "last_changed_at": (
            coordinator.last_changed_at.isoformat() if coordinator.last_changed_at else None
        ),
    }
    result["connection"] = {
        # Already sanitized by api.py: an error code, exception type and host.
        "last_connect_error": _strip_host(api.last_connect_error, api.ip),
        "last_success_at": api.last_success_at,
    }
    result["device"] = summarize_device_info(info.raw) if info is not None else None
    return result


def _strip_host(text: str | None, ip: str) -> str | None:
    """Errors name the host they could not reach, which is the lock's IP."""
    if text is None:
        return None
    return text.replace(ip, "<lock ip>") if ip else text
