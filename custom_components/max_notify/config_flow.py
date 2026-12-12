"""Config and options flow for MAX Notify."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import CaBundleError, MaxApi, MaxApiError, MaxAuthError, MaxSSLError
from .bot import async_discover_chats
from .utils import parse_target, recipient_key
from .const import (
    CONF_ALLOWED_USERS,
    CONF_API_URL,
    CONF_BOT_NAME,
    CONF_BOT_USERNAME,
    CONF_CA_FILE,
    CONF_ONLY_RECIPIENTS,
    CONF_POLLING,
    CONF_RECIPIENTS,
    CONF_REPLY_ID,
    CONF_SSL_MODE,
    CONF_TOKEN,
    DEFAULT_API_URL,
    DOMAIN,
    SSL_AUTO,
    SSL_CUSTOM,
    SSL_INSECURE,
    SSL_MODES,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_OPTIONS = {
    CONF_RECIPIENTS: {},
    CONF_POLLING: True,
    CONF_ONLY_RECIPIENTS: True,
    CONF_REPLY_ID: True,
    CONF_ALLOWED_USERS: [],
}


def _ssl_selector(advanced: bool, current: str | None = None) -> SelectSelector:
    # "insecure" is only offered in advanced mode (or if already selected)
    modes = [m for m in SSL_MODES if m != SSL_INSECURE or advanced or current == SSL_INSECURE]
    return SelectSelector(
        SelectSelectorConfig(options=modes, mode=SelectSelectorMode.DROPDOWN, translation_key="ssl_mode")
    )


async def _validate(hass: HomeAssistant, data: dict[str, Any]) -> tuple[MaxApi | None, dict[str, Any], dict[str, str]]:
    """Return (api, me, errors)."""
    from . import async_create_api  # avoid import cycle at module load

    errors: dict[str, str] = {}
    if data.get(CONF_SSL_MODE) == SSL_CUSTOM and not data.get(CONF_CA_FILE):
        return None, {}, {CONF_CA_FILE: "ca_file_missing"}
    try:
        api = await async_create_api(hass, data)
    except CaBundleError as err:
        _LOGGER.warning("CA certificates: %s", err)
        if data.get(CONF_SSL_MODE) == SSL_CUSTOM:
            missing = "not found" in str(err)
            return None, {}, {CONF_CA_FILE: "ca_file_missing" if missing else "ca_file_invalid"}
        return None, {}, {"base": "ca_download_failed"}
    try:
        me = await api.get_me()
    except MaxAuthError:
        errors[CONF_TOKEN] = "invalid_auth"
    except MaxSSLError as err:
        _LOGGER.warning("%s", err)
        errors["base"] = "ssl_error"
    except MaxApiError as err:
        _LOGGER.warning("%s", err)
        errors["base"] = "cannot_connect"
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Unexpected error")
        errors["base"] = "unknown"
    if errors:
        await api.close()
        return None, {}, errors
    return api, me, {}


def _parse_manual(text: str | None) -> tuple[dict[str, dict[str, Any]], bool]:
    """Parse comma/space separated IDs. Returns (recipients, ok)."""
    result: dict[str, dict[str, Any]] = {}
    if not text:
        return result, True
    for raw in text.replace(";", ",").replace("\n", ",").split(","):
        raw = raw.strip()
        if not raw:
            continue
        tgt = parse_target(raw)
        if tgt is None:
            return {}, False
        key = recipient_key(*tgt)
        result[key] = {"type": tgt[0], "id": tgt[1], "name": f"MAX {key}"}
    return result, True


def _pick_schema(found: dict[str, dict[str, Any]], exclude: set[str]) -> vol.Schema:
    options = [
        SelectOptionDict(value=key, label=f"{rc['name']}  [{key}]")
        for key, rc in found.items()
        if key not in exclude
    ]
    schema: dict[Any, Any] = {}
    if options:
        schema[vol.Optional("selected", default=[o["value"] for o in options])] = SelectSelector(
            SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST)
        )
    schema[vol.Optional("manual")] = TextSelector()
    schema[vol.Optional("refresh", default=False)] = BooleanSelector()
    return vol.Schema(schema)


class MaxNotifyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._me: dict[str, Any] = {}
        self._api: MaxApi | None = None
        self._found: dict[str, dict[str, Any]] = {}
        self._marker: int | None = None
        self._primed = False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MaxNotifyOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_TOKEN: user_input[CONF_TOKEN].strip(),
                CONF_SSL_MODE: user_input.get(CONF_SSL_MODE, SSL_AUTO),
                CONF_CA_FILE: (user_input.get(CONF_CA_FILE) or "").strip(),
                CONF_API_URL: (user_input.get(CONF_API_URL) or DEFAULT_API_URL).strip(),
            }
            api, me, errors = await _validate(self.hass, data)
            if not errors and api:
                await self.async_set_unique_id(str(me.get("user_id")))
                if self._async_current_entries() and any(
                    e.unique_id == self.unique_id for e in self._async_current_entries()
                ):
                    await api.close()
                self._abort_if_unique_id_configured()
                data[CONF_BOT_NAME] = me.get("first_name") or me.get("name") or "MAX bot"
                data[CONF_BOT_USERNAME] = me.get("username") or ""
                self._data, self._me, self._api = data, me, api
                return await self.async_step_recipients()

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_TOKEN): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                        vol.Required(CONF_SSL_MODE, default=SSL_AUTO): _ssl_selector(self.show_advanced_options),
                        vol.Optional(CONF_CA_FILE): TextSelector(),
                        vol.Optional(CONF_API_URL, default=DEFAULT_API_URL): TextSelector(),
                    }
                ),
                user_input,
            ),
            errors=errors,
        )

    async def async_step_recipients(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._api is not None
        wants_refresh = user_input is None or (
            user_input.get("refresh") and not (user_input.get("manual") or "").strip()
        )
        if not wants_refresh:
            manual, ok = _parse_manual(user_input.get("manual"))
            if not ok:
                errors["manual"] = "bad_id"
            else:
                recipients = {k: self._found[k] for k in user_input.get("selected", []) if k in self._found}
                recipients.update({k: v for k, v in manual.items() if k not in recipients})
                await self._api.close()
                options = dict(DEFAULT_OPTIONS)
                options[CONF_RECIPIENTS] = recipients
                return self.async_create_entry(
                    title=f"MAX: {self._data[CONF_BOT_NAME]}", data=self._data, options=options
                )
        else:
            try:
                found, self._marker = await async_discover_chats(
                    self._api, self._me.get("user_id"), self._marker, reply=self._primed
                )
                self._found.update(found)
                self._primed = True
            except MaxApiError as err:
                _LOGGER.warning("Cannot read updates: %s", err)
                errors["base"] = "updates_failed"

        username = self._data.get(CONF_BOT_USERNAME)
        return self.async_show_form(
            step_id="recipients",
            data_schema=_pick_schema(self._found, set()),
            errors=errors,
            description_placeholders={
                "bot": f"@{username}" if username else self._data.get(CONF_BOT_NAME, ""),
                "count": str(len(self._found)),
            },
        )

    # ------------------------------------------------------------ reauth

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            data = {**entry.data, CONF_TOKEN: user_input[CONF_TOKEN].strip()}
            api, me, errors = await _validate(self.hass, data)
            if not errors and api:
                await api.close()
                await self.async_set_unique_id(str(me.get("user_id")))
                self._abort_if_unique_id_mismatch(reason="wrong_bot")
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {vol.Required(CONF_TOKEN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))}
            ),
            errors=errors,
        )


def _parse_user_ids(text: str | None) -> list[int] | None:
    ids: list[int] = []
    for raw in (text or "").replace(";", ",").replace("\n", ",").split(","):
        raw = raw.strip()
        if not raw:
            continue
        if raw.lower().startswith("user:"):
            raw = raw[5:].strip()
        try:
            ids.append(int(raw))
        except ValueError:
            return None
    return ids


class MaxNotifyOptionsFlow(OptionsFlow):
    """Manage recipients and settings."""

    def __init__(self) -> None:
        self._found: dict[str, dict[str, Any]] = {}
        self._marker: int | None = None
        self._primed = False

    def _options(self) -> dict[str, Any]:
        opts = {**DEFAULT_OPTIONS, **self.config_entry.options}
        opts[CONF_RECIPIENTS] = dict(opts.get(CONF_RECIPIENTS) or {})
        return opts

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=["add_recipients", "remove_recipients", "settings"],
        )

    async def _discover(self) -> str | None:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return "not_loaded"
        bot = entry.runtime_data
        self._found.update(bot.known_chats)
        if not entry.options.get(CONF_POLLING, True):
            try:
                found, self._marker = await async_discover_chats(
                    bot.api, bot.bot_id, self._marker, reply=self._primed
                )
                self._found.update(found)
                self._primed = True
            except MaxApiError as err:
                _LOGGER.warning("Cannot read updates: %s", err)
                return "updates_failed"
        return None

    async def async_step_add_recipients(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        opts = self._options()
        current: dict[str, Any] = opts[CONF_RECIPIENTS]
        wants_refresh = user_input is None or (
            user_input.get("refresh") and not (user_input.get("manual") or "").strip()
        )
        if not wants_refresh:
            manual, ok = _parse_manual(user_input.get("manual"))
            if not ok:
                errors["manual"] = "bad_id"
            else:
                for key in user_input.get("selected", []):
                    if key in self._found:
                        current[key] = self._found[key]
                for key, rc in manual.items():
                    current.setdefault(key, rc)
                opts[CONF_RECIPIENTS] = current
                return self.async_create_entry(data=opts)
        else:
            err = await self._discover()
            if err:
                errors["base"] = err

        username = self.config_entry.data.get(CONF_BOT_USERNAME)
        return self.async_show_form(
            step_id="add_recipients",
            data_schema=_pick_schema(self._found, set(current)),
            errors=errors,
            description_placeholders={
                "bot": f"@{username}" if username else self.config_entry.data.get(CONF_BOT_NAME, ""),
                "count": str(len([k for k in self._found if k not in current])),
            },
        )

    async def async_step_remove_recipients(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        opts = self._options()
        current: dict[str, Any] = opts[CONF_RECIPIENTS]
        if user_input is not None:
            for key in user_input.get("remove", []):
                current.pop(key, None)
            opts[CONF_RECIPIENTS] = current
            return self.async_create_entry(data=opts)
        options = [
            SelectOptionDict(value=key, label=f"{rc.get('name', key)}  [{key}]")
            for key, rc in current.items()
        ]
        if not options:
            return self.async_abort(reason="no_recipients")
        return self.async_show_form(
            step_id="remove_recipients",
            data_schema=vol.Schema(
                {
                    vol.Optional("remove", default=[]): SelectSelector(
                        SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST)
                    )
                }
            ),
        )

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        opts = self._options()
        entry = self.config_entry
        if user_input is not None:
            allowed = _parse_user_ids(user_input.get(CONF_ALLOWED_USERS))
            if allowed is None:
                errors[CONF_ALLOWED_USERS] = "bad_id"
            new_data = {
                **entry.data,
                CONF_SSL_MODE: user_input[CONF_SSL_MODE],
                CONF_CA_FILE: (user_input.get(CONF_CA_FILE) or "").strip(),
                CONF_API_URL: (user_input.get(CONF_API_URL) or DEFAULT_API_URL).strip(),
            }
            changed = any(
                new_data.get(k) != entry.data.get(k) for k in (CONF_SSL_MODE, CONF_CA_FILE, CONF_API_URL)
            )
            if changed and not errors:
                api, _me, errors = await _validate(self.hass, new_data)
                if api:
                    await api.close()
            if not errors:
                if changed:
                    self.hass.config_entries.async_update_entry(entry, data=new_data)
                for key in (CONF_POLLING, CONF_ONLY_RECIPIENTS, CONF_REPLY_ID):
                    opts[key] = user_input[key]
                opts[CONF_ALLOWED_USERS] = allowed or []
                return self.async_create_entry(data=opts)

        current_mode = entry.data.get(CONF_SSL_MODE, SSL_AUTO)
        schema = vol.Schema(
            {
                vol.Required(CONF_POLLING): BooleanSelector(),
                vol.Required(CONF_ONLY_RECIPIENTS): BooleanSelector(),
                vol.Optional(CONF_ALLOWED_USERS): TextSelector(),
                vol.Required(CONF_REPLY_ID): BooleanSelector(),
                vol.Required(CONF_SSL_MODE): _ssl_selector(self.show_advanced_options, current_mode),
                vol.Optional(CONF_CA_FILE): TextSelector(),
                vol.Optional(CONF_API_URL): TextSelector(),
            }
        )
        suggested = {
            CONF_POLLING: opts[CONF_POLLING],
            CONF_ONLY_RECIPIENTS: opts[CONF_ONLY_RECIPIENTS],
            CONF_ALLOWED_USERS: ", ".join(str(u) for u in opts.get(CONF_ALLOWED_USERS) or []),
            CONF_REPLY_ID: opts[CONF_REPLY_ID],
            CONF_SSL_MODE: current_mode,
            CONF_CA_FILE: entry.data.get(CONF_CA_FILE, ""),
            CONF_API_URL: entry.data.get(CONF_API_URL, DEFAULT_API_URL),
            **(user_input or {}),
        }
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )
