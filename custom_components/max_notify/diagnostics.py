"""Diagnostics for MAX Notify (token and personal data redacted)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from . import MaxConfigEntry
from .const import CONF_TOKEN

TO_REDACT = {CONF_TOKEN, "name", "first_name", "last_name", "username"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MaxConfigEntry
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "data": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "state": entry.state.value,
    }
    if entry.state is ConfigEntryState.LOADED:
        bot = entry.runtime_data
        info["runtime"] = {
            "bot_id": bot.bot_id,
            "polling": bot._poll_task is not None and not bot._poll_task.done(),  # noqa: SLF001
            "last_poll_error": bot._last_poll_error,  # noqa: SLF001
            "marker_set": bot._marker is not None,  # noqa: SLF001
            "known_chats": len(bot.known_chats),
            "entities": len(bot.entity_map),
        }
    return info
