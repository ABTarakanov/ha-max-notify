"""Notify entities: one per configured MAX recipient."""

from __future__ import annotations

from typing import Any

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import MaxConfigEntry
from .bot import MaxBot
from .const import DOMAIN, FORMAT_HTML, RCPT_USER


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MaxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    bot = entry.runtime_data
    entities = [
        MaxNotifyEntity(bot, key, rc) for key, rc in bot.recipients.items()
    ]
    # Удаляем сущности получателей, которых убрали из настроек
    registry = er.async_get(hass)
    wanted = {ent.unique_id for ent in entities}
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg.domain == "notify" and reg.unique_id not in wanted:
            registry.async_remove(reg.entity_id)
    async_add_entities(entities)


class MaxNotifyEntity(NotifyEntity):
    """Send a message to one MAX user or chat."""

    _attr_has_entity_name = True
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(self, bot: MaxBot, key: str, rc: dict[str, Any]) -> None:
        self._bot = bot
        self._key = key
        self._type = rc["type"]
        self._id = int(rc["id"])
        self._attr_name = rc.get("name") or key
        self._attr_unique_id = f"{bot.bot_id}_{key}"
        self._attr_icon = "mdi:account-voice" if self._type == RCPT_USER else "mdi:account-group"
        self._attr_extra_state_attributes = {
            "recipient": key,
            "recipient_type": self._type,
            "recipient_id": self._id,
        }
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(bot.bot_id))},
            name=f"MAX: {bot.name}",
            manufacturer="MAX (VK)",
            model="Bot API",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self._bot.entity_map[self.entity_id] = self._key

    async def async_will_remove_from_hass(self) -> None:
        self._bot.entity_map.pop(self.entity_id, None)

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        # Для notify.send_message используем HTML только ради жирного заголовка,
        # сам текст экранируем, чтобы символы < > & не ломали сообщение.
        from html import escape

        if title:
            await self._bot.async_send(
                [(self._type, self._id)],
                escape(message),
                title=title,
                fmt=FORMAT_HTML,
            )
        else:
            await self._bot.async_send([(self._type, self._id)], message)
