"""MAX Notify — Home Assistant notifications to the MAX messenger."""

from __future__ import annotations

import logging
import os
import tempfile
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import (
    CaBundleError,
    MaxApi,
    MaxApiError,
    MaxAuthError,
    MaxSSLError,
    build_ssl_context,
    download_ru_ca,
    validate_ru_bundle,
)
from .bot import MaxBot
from .const import (
    CONF_API_URL,
    CONF_CA_FILE,
    CONF_SSL_MODE,
    CONF_TOKEN,
    DEFAULT_API_URL,
    DOMAIN,
    FORMAT_HTML,
    FORMAT_MARKDOWN,
    FORMAT_PLAIN,
    RU_CA_STORAGE_FILE,
    SERVICE_SEND_MESSAGE,
    SSL_AUTO,
    SSL_CUSTOM,
    SSL_INSECURE,
)
from .utils import parse_target, recipient_key

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.NOTIFY]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type MaxConfigEntry = ConfigEntry[MaxBot]


# ---------------------------------------------------------------- API factory


def _read_valid_bundle(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            validate_ru_bundle(fh.read())
        return True
    except (OSError, CaBundleError):
        return False


def _atomic_write(path: str, data: bytes) -> None:
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".max_ca_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


async def async_ensure_ru_ca(hass: HomeAssistant) -> str:
    """Return path to a verified Russian CA bundle, downloading it if needed."""
    path = hass.config.path(".storage", RU_CA_STORAGE_FILE)
    if await hass.async_add_executor_job(_read_valid_bundle, path):
        return path
    _LOGGER.info("Downloading Russian Trusted CA certificates to %s", path)
    data = await download_ru_ca(async_get_clientsession(hass))
    await hass.async_add_executor_job(_atomic_write, path, data)
    return path


async def async_create_api(hass: HomeAssistant, data: dict[str, Any]) -> MaxApi:
    """Create an API client according to entry data. Raises CaBundleError."""
    mode = data.get(CONF_SSL_MODE, SSL_AUTO)
    ca_files: list[str] = []
    if mode == SSL_AUTO:
        ca_files.append(await async_ensure_ru_ca(hass))
    elif mode == SSL_CUSTOM:
        ca_files.append(data.get(CONF_CA_FILE, ""))
    elif mode == SSL_INSECURE:
        _LOGGER.warning(
            "TLS verification for MAX is DISABLED: the bot token and messages can be intercepted"
        )
    ssl_ctx = await hass.async_add_executor_job(build_ssl_context, mode, ca_files)
    return MaxApi(data[CONF_TOKEN], data.get(CONF_API_URL) or DEFAULT_API_URL, ssl_ctx)


# ---------------------------------------------------------------- setup


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    _register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MaxConfigEntry) -> bool:
    try:
        api = await async_create_api(hass, dict(entry.data))
    except CaBundleError as err:
        raise ConfigEntryNotReady(f"CA certificates: {err}") from err

    try:
        me = await api.get_me()
    except MaxAuthError as err:
        await api.close()
        raise ConfigEntryAuthFailed(str(err)) from err
    except MaxSSLError as err:
        await api.close()
        raise ConfigEntryNotReady(f"{err} — check the certificate mode in the integration settings") from err
    except MaxApiError as err:
        await api.close()
        raise ConfigEntryNotReady(str(err)) from err

    bot = MaxBot(hass, entry, api, me)
    entry.runtime_data = bot
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await bot.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: MaxConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: MaxConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_stop()
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: MaxConfigEntry) -> None:
    from homeassistant.helpers.storage import Store

    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.state").async_remove()


# ---------------------------------------------------------------- services

FORMATS = [FORMAT_PLAIN, FORMAT_MARKDOWN, FORMAT_HTML]
_RECIPIENT_LIST = vol.All(cv.ensure_list, [vol.Any(cv.string, int)])

SEND_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("config_entry_id"): cv.string,
            vol.Optional("entity_id"): cv.entity_ids,
            vol.Optional("recipient"): _RECIPIENT_LIST,
            vol.Optional("target"): _RECIPIENT_LIST,  # alias of recipient
            vol.Required("message"): cv.string,
            vol.Optional("title"): cv.string,
            vol.Optional("format", default=FORMAT_PLAIN): vol.In(FORMATS),
            vol.Optional("notify", default=True): cv.boolean,
            vol.Optional("disable_link_preview"): cv.boolean,
            vol.Optional("photo"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("file"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("camera"): cv.entity_ids,
            vol.Optional("buttons"): vol.Any(list, dict),
        }
    ),
)


def _loaded_bots(hass: HomeAssistant) -> list[MaxBot]:
    return [
        e.runtime_data
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]


def _register_services(hass: HomeAssistant) -> None:
    async def _send(call: ServiceCall) -> None:
        bots = _loaded_bots(hass)
        if not bots:
            raise HomeAssistantError("Нет загруженных ботов MAX")

        entry_id = call.data.get("config_entry_id")
        if entry_id:
            bots = [b for b in bots if b.entry.entry_id == entry_id]
            if not bots:
                raise ServiceValidationError(f"Бот MAX {entry_id} не найден или не загружен")

        plan: dict[str, tuple[MaxBot, list[tuple[str, int]]]] = {}

        def _add(bot: MaxBot, tgt: tuple[str, int]) -> None:
            item = plan.setdefault(bot.entry.entry_id, (bot, []))
            if tgt not in item[1]:
                item[1].append(tgt)

        for ent in call.data.get("entity_id", []):
            owner = next((b for b in bots if ent in b.entity_map), None)
            if owner is None:
                raise ServiceValidationError(f"{ent} не является получателем MAX")
            rc = owner.recipients.get(owner.entity_map[ent])
            if not rc:
                raise ServiceValidationError(f"Получатель {ent} удалён из настроек MAX")
            _add(owner, (rc["type"], int(rc["id"])))

        raw_targets = list(call.data.get("recipient", [])) + list(call.data.get("target", []))
        for raw in raw_targets:
            name = str(raw).strip().lower()
            by_name = [
                (b, rc) for b in bots for rc in b.recipients.values()
                if name and name == str(rc.get("name", "")).lower()
            ]
            if by_name:
                for bot, rc in by_name:
                    _add(bot, (rc["type"], int(rc["id"])))
                continue
            tgt = parse_target(raw)
            if tgt is None:
                raise ServiceValidationError(f"Не понимаю получателя: {raw}")
            if len(bots) == 1:
                _add(bots[0], tgt)
                continue
            owners = [b for b in bots if recipient_key(*tgt) in b.recipients]
            if not owners:
                raise ServiceValidationError(
                    f"Получатель {raw} не найден ни у одного бота — укажите config_entry_id"
                )
            if len(owners) > 1:
                raise ServiceValidationError(
                    f"Получатель {raw} есть у нескольких ботов — укажите config_entry_id"
                )
            _add(owners[0], tgt)

        if not call.data.get("entity_id") and not raw_targets:
            for bot in bots:
                for rc in bot.recipients.values():
                    _add(bot, (rc["type"], int(rc["id"])))

        if not plan:
            raise ServiceValidationError("Нет получателей: добавьте их в настройках интеграции")

        failures: list[str] = []
        for bot, targets in plan.values():
            try:
                attachments = await bot.async_build_attachments(
                    photos=call.data.get("photo"),
                    files=call.data.get("file"),
                    cameras=call.data.get("camera"),
                    buttons=call.data.get("buttons"),
                )
            except MaxApiError as err:
                raise HomeAssistantError(f"MAX: ошибка загрузки вложения: {err}") from err
            try:
                await bot.async_send(
                    targets,
                    call.data["message"],
                    title=call.data.get("title"),
                    fmt=call.data["format"],
                    notify=call.data["notify"],
                    attachments=attachments,
                    disable_link_preview=call.data.get("disable_link_preview"),
                )
            except HomeAssistantError as err:
                if isinstance(err, ServiceValidationError):
                    raise
                failures.append(str(err))
        if failures:
            raise HomeAssistantError("; ".join(failures))

    hass.services.async_register(DOMAIN, SERVICE_SEND_MESSAGE, _send, schema=SEND_SCHEMA)
