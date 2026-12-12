"""Bot runtime: sending, long polling, incoming events."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Coroutine
from datetime import datetime, timezone
import logging
import os
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store

from .api import MaxApi, MaxApiError, MaxAuthError
from .const import (
    CONF_ALLOWED_USERS,
    CONF_ONLY_RECIPIENTS,
    CONF_POLLING,
    CONF_RECIPIENTS,
    CONF_REPLY_ID,
    DOMAIN,
    EVENT_CALLBACK,
    EVENT_MESSAGE,
    KNOWN_CHATS_LIMIT,
    MAX_UPLOAD_BYTES,
    RCPT_CHAT,
    RCPT_USER,
)
from .utils import (
    build_keyboard,
    compose_text,
    extract_chat,
    id_reply_text,
    is_authorized,
    parse_command,
    plan_messages,
    recipient_key,
    user_display_name,
)

_LOGGER = logging.getLogger(__name__)

UPDATE_TYPES = ["message_created", "message_callback", "bot_started", "bot_added"]
STORAGE_VERSION = 1
DEDUP_TTL = 24 * 3600
DEDUP_MAX = 1000


def _brief(update: dict[str, Any]) -> str:
    """Short description of an update for logs (no message text)."""
    msg = update.get("message") or {}
    return "type=%s mid=%s chat=%s" % (
        update.get("update_type"),
        (msg.get("body") or {}).get("mid"),
        (msg.get("recipient") or {}).get("chat_id") or update.get("chat_id"),
    )


class Attachments:
    """Prepared attachments grouped by kind (MAX has combination rules)."""

    def __init__(self) -> None:
        self.images: list[dict[str, Any]] = []
        self.files: list[dict[str, Any]] = []
        self.keyboard: dict[str, Any] | None = None


async def async_discover_chats(
    api: MaxApi,
    bot_id: int | None,
    marker: int | None,
    reply: bool = True,
    wait: int = 3,
) -> tuple[dict[str, dict[str, Any]], int | None]:
    """Read pending updates without the polling loop; answer /start and /id.

    Returns (found chats, new marker). Without a marker MAX returns only the
    latest update, so keep the returned marker between calls.
    """
    found: dict[str, dict[str, Any]] = {}
    for _ in range(5):
        result = await api.get_updates(marker=marker, timeout=wait, types=UPDATE_TYPES)
        updates = (result or {}).get("updates") or []
        for upd in updates:
            chat = extract_chat(upd, bot_id)
            if not chat:
                continue
            found[recipient_key(chat[0], chat[1])] = {"type": chat[0], "id": chat[1], "name": chat[2]}
            if reply:
                await _maybe_reply_id(api, upd, bot_id)
        new_marker = (result or {}).get("marker")
        if new_marker is not None:
            marker = new_marker
        if not updates:
            break
        wait = 0
    return found, marker


async def _maybe_reply_id(api: MaxApi, upd: dict[str, Any], bot_id: int | None) -> None:
    """Reply with IDs to bot_started, bot_added, /start and /id."""
    utype = upd.get("update_type")
    try:
        if utype == "bot_started":
            uid = (upd.get("user") or {}).get("user_id")
            if uid is not None:
                await api.send_message(user_id=uid, text=id_reply_text("dialog", uid, None))
        elif utype == "bot_added":
            cid = upd.get("chat_id")
            uid = (upd.get("user") or {}).get("user_id")
            if cid is not None:
                await api.send_message(chat_id=cid, text=id_reply_text("chat", uid, cid))
        elif utype == "message_created":
            msg = upd.get("message") or {}
            sender = msg.get("sender") or {}
            if sender.get("is_bot") or sender.get("user_id") == bot_id:
                return
            if parse_command((msg.get("body") or {}).get("text")) not in ("/start", "/id"):
                return
            rcpt = msg.get("recipient") or {}
            ctype = rcpt.get("chat_type") or "dialog"
            uid, cid = sender.get("user_id"), rcpt.get("chat_id")
            text = id_reply_text(ctype, uid, cid)
            if ctype == "dialog":
                await api.send_message(user_id=uid, text=text)
            elif cid is not None:
                await api.send_message(chat_id=cid, text=text)
    except MaxApiError as err:
        _LOGGER.debug("Cannot reply with ID: %s", err)


class MaxBot:
    """One configured MAX bot."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: MaxApi, me: dict[str, Any]) -> None:
        self.hass = hass
        self.entry = entry
        self.api = api
        self.me = me
        self.known_chats: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.entity_map: dict[str, str] = {}  # entity_id -> recipient key
        self._poll_task: asyncio.Task | None = None
        self._last_poll_error: str | None = None
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.state"
        )
        self._marker: int | None = None
        self._seen: OrderedDict[str, float] = OrderedDict()

    # ------------------------------------------------------------ properties

    @property
    def bot_id(self) -> int:
        return int(self.me.get("user_id", 0))

    @property
    def name(self) -> str:
        return self.me.get("first_name") or self.me.get("name") or "MAX bot"

    @property
    def recipients(self) -> dict[str, dict[str, Any]]:
        return dict(self.entry.options.get(CONF_RECIPIENTS, {}))

    @property
    def allowed_users(self) -> list[int]:
        return [int(u) for u in self.entry.options.get(CONF_ALLOWED_USERS, []) or []]

    # ------------------------------------------------------------ sending

    async def async_build_attachments(
        self,
        photos: list[str] | None = None,
        files: list[str] | None = None,
        cameras: list[str] | None = None,
        buttons: Any = None,
    ) -> Attachments:
        att = Attachments()
        try:
            att.keyboard = build_keyboard(buttons)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        if len(cameras or []) + len(photos or []) > 12:
            raise ServiceValidationError("Не больше 12 изображений в одном сообщении")

        for cam in cameras or []:
            from homeassistant.components.camera import async_get_image

            try:
                image = await async_get_image(self.hass, cam)
            except HomeAssistantError as err:
                raise HomeAssistantError(f"Камера {cam}: {err}") from err
            ext = "png" if "png" in (image.content_type or "") else "jpg"
            att.images.append(await self.api.upload(image.content, f"snapshot.{ext}", "image"))

        for photo in photos or []:
            photo = str(photo).strip()
            if photo.startswith(("http://", "https://")):
                att.images.append({"type": "image", "payload": {"url": photo}})
            else:
                data = await self._read_local(photo)
                att.images.append(await self.api.upload(data, os.path.basename(photo), "image"))

        for path in files or []:
            path = str(path).strip()
            data = await self._read_local(path)
            att.files.append(await self.api.upload(data, os.path.basename(path), "file"))
        return att

    async def _read_local(self, path: str) -> bytes:
        if not self.hass.config.is_allowed_path(path):
            raise ServiceValidationError(
                f"Путь {path} не разрешён. Добавьте папку в homeassistant: allowlist_external_dirs"
            )

        def _read() -> bytes:
            size = os.path.getsize(path)
            if size > MAX_UPLOAD_BYTES:
                raise ValueError(f"{size // (1024 * 1024)} МБ")
            with open(path, "rb") as fh:
                return fh.read()

        try:
            return await self.hass.async_add_executor_job(_read)
        except ValueError as err:
            raise ServiceValidationError(
                f"Файл {path} слишком большой ({err}), максимум {MAX_UPLOAD_BYTES // (1024 * 1024)} МБ"
            ) from err
        except OSError as err:
            raise HomeAssistantError(f"Не удалось прочитать {path}: {err}") from err

    async def async_send(
        self,
        targets: list[tuple[str, int]],
        message: str,
        *,
        title: str | None = None,
        fmt: str | None = None,
        notify: bool = True,
        attachments: Attachments | None = None,
        disable_link_preview: bool | None = None,
    ) -> None:
        att = attachments or Attachments()
        try:
            plan = plan_messages(compose_text(message, title, fmt), att.images, att.files, att.keyboard)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

        errors: list[str] = []
        for rtype, rid in targets:
            for idx, part in enumerate(plan):
                try:
                    await self.api.send_message(
                        user_id=rid if rtype == RCPT_USER else None,
                        chat_id=rid if rtype == RCPT_CHAT else None,
                        text=part["text"],
                        fmt=fmt if part["text"] else None,
                        notify=notify and idx == 0,  # sound only once
                        attachments=part["attachments"] or None,
                        disable_link_preview=disable_link_preview,
                    )
                except MaxApiError as err:
                    _LOGGER.error("Cannot send to %s:%s: %s", rtype, rid, err)
                    errors.append(f"{rtype}:{rid}: {err}")
                    break
                if idx < len(plan) - 1:
                    await asyncio.sleep(0.6)  # MAX: max 2 messages/sec per chat
        if errors:
            raise HomeAssistantError(
                f"MAX: не доставлено {len(errors)} из {len(targets)}: " + "; ".join(errors)
            )

    # ------------------------------------------------------------ polling

    async def async_start(self) -> None:
        data = await self._store.async_load() or {}
        self._marker = data.get("marker")
        now = time.time()
        for key, ts in (data.get("seen") or {}).items():
            if now - ts < DEDUP_TTL:
                self._seen[key] = ts
        if self.entry.options.get(CONF_POLLING, True) and self._poll_task is None:
            self._poll_task = self.entry.async_create_background_task(
                self.hass, self._poll_loop(), f"{DOMAIN}_poll_{self.bot_id}"
            )

    async def async_stop(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._poll_task = None
        await self._save_state()
        await self.api.close()

    async def _save_state(self) -> None:
        await self._store.async_save({"marker": self._marker, "seen": dict(self._seen)})

    def _is_duplicate(self, key: str | None) -> bool:
        if not key:
            return False
        now = time.time()
        while self._seen:
            first_key, ts = next(iter(self._seen.items()))
            if now - ts < DEDUP_TTL and len(self._seen) < DEDUP_MAX:
                break
            self._seen.popitem(last=False)
        if key in self._seen:
            return True
        self._seen[key] = now
        return False

    async def _poll_loop(self) -> None:
        backoff = 5
        while True:
            try:
                result = await self.api.get_updates(marker=self._marker, timeout=30, types=UPDATE_TYPES)
            except asyncio.CancelledError:
                raise
            except MaxAuthError:
                _LOGGER.error("Bot token rejected, polling stopped")
                self.entry.async_start_reauth(self.hass)
                return
            except Exception as err:  # noqa: BLE001
                msg = str(err)
                if msg != self._last_poll_error:
                    _LOGGER.warning("Polling error: %s", msg)
                    self._last_poll_error = msg
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
                continue
            if self._last_poll_error:
                _LOGGER.info("Polling restored")
                self._last_poll_error = None
            backoff = 5
            if not isinstance(result, dict):
                continue
            updates = result.get("updates") or []
            for update in updates:
                try:
                    self._handle_update(update)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Error handling update (%s)", _brief(update))
            new_marker = result.get("marker")
            if new_marker is not None and new_marker != self._marker:
                self._marker = new_marker
                await self._save_state()

    # ------------------------------------------------------------ incoming

    def remember(self, rtype: str, rid: int, name: str) -> None:
        key = recipient_key(rtype, rid)
        self.known_chats[key] = {"type": rtype, "id": rid, "name": name}
        self.known_chats.move_to_end(key)
        while len(self.known_chats) > KNOWN_CHATS_LIMIT:
            self.known_chats.popitem(last=False)

    def _spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> None:
        """Run network side effects without blocking the polling loop."""
        self.entry.async_create_background_task(self.hass, coro, name)

    def _authorized(self, user_id: int | None, chat_id: int | None, chat_type: str) -> bool:
        return is_authorized(self.recipients, self.allowed_users, user_id, chat_id, chat_type)

    @callback
    def _handle_update(self, update: dict[str, Any]) -> None:
        utype = update.get("update_type")
        chat = extract_chat(update, self.bot_id)
        if chat:
            self.remember(*chat)

        if utype in ("bot_started", "bot_added"):
            if self.entry.options.get(CONF_REPLY_ID, True):
                self._spawn(_maybe_reply_id(self.api, update, self.bot_id), f"{DOMAIN}_reply")
            return

        if utype == "message_created":
            msg = update.get("message") or {}
            sender = msg.get("sender") or {}
            if sender.get("is_bot"):
                return  # ignore own and other bots
            rcpt = msg.get("recipient") or {}
            body = msg.get("body") or {}
            if self._is_duplicate(f"m:{body.get('mid')}" if body.get("mid") else None):
                return
            text = (body.get("text") or "").strip()
            chat_type = rcpt.get("chat_type") or "dialog"
            user_id = sender.get("user_id")
            chat_id = rcpt.get("chat_id")
            command = parse_command(text)
            if command in ("/start", "/id") and self.entry.options.get(CONF_REPLY_ID, True):
                self._spawn(_maybe_reply_id(self.api, update, self.bot_id), f"{DOMAIN}_reply")

            authorized = self._authorized(user_id, chat_id, chat_type)
            if self.entry.options.get(CONF_ONLY_RECIPIENTS, True) and not authorized:
                return
            args = text.split(maxsplit=1)[1] if command and len(text.split(maxsplit=1)) > 1 else None
            self.hass.bus.async_fire(
                EVENT_MESSAGE,
                {
                    "config_entry_id": self.entry.entry_id,
                    "bot_id": self.bot_id,
                    "text": text,
                    "command": command,
                    "args": args,
                    "user_id": user_id,
                    "user_name": user_display_name(sender),
                    "chat_id": chat_id,
                    "chat_type": chat_type,
                    "message_id": body.get("mid"),
                    "target": _reply_target(chat_type, user_id, chat_id),
                    "authorized": authorized,
                },
            )
            return

        if utype == "message_callback":
            cb = update.get("callback") or {}
            callback_id = cb.get("callback_id")
            if self._is_duplicate(f"c:{callback_id}" if callback_id else None):
                return
            user = cb.get("user") or {}
            msg = update.get("message")
            rcpt = (msg or {}).get("recipient") or {}
            body = (msg or {}).get("body") or {}
            user_id = user.get("user_id")
            chat_id = rcpt.get("chat_id")
            chat_type = rcpt.get("chat_type") or ("dialog" if msg else "unknown")
            authorized = self._authorized(user_id, chat_id, chat_type)
            allowed = authorized or not self.entry.options.get(CONF_ONLY_RECIPIENTS, True)
            if callback_id:
                self._spawn(self._answer(callback_id, allowed), f"{DOMAIN}_answer")
            if not allowed:
                return
            sent_ts = (msg or {}).get("timestamp")
            event: dict[str, Any] = {
                "config_entry_id": self.entry.entry_id,
                "bot_id": self.bot_id,
                "payload": cb.get("payload"),
                "callback_id": callback_id,
                "user_id": user_id,
                "user_name": user_display_name(user),
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_id": body.get("mid"),
                "message_time": datetime.fromtimestamp(sent_ts / 1000, timezone.utc).isoformat()
                if sent_ts
                else None,
                "message_age": round(time.time() - sent_ts / 1000) if sent_ts else None,
                "target": _reply_target(chat_type, user_id, chat_id),
                "authorized": authorized,
            }
            self.hass.bus.async_fire(EVENT_CALLBACK, event)

    async def _answer(self, callback_id: str, allowed: bool) -> None:
        try:
            await self.api.answer_callback(callback_id, "✅ Принято" if allowed else "⛔ Нет доступа")
        except MaxApiError as err:
            _LOGGER.debug("answer_callback failed: %s", err)


def _reply_target(chat_type: str, user_id: int | None, chat_id: int | None) -> str | None:
    if chat_type in ("chat", "channel") and chat_id is not None:
        return recipient_key(RCPT_CHAT, chat_id)
    if user_id is not None:
        return recipient_key(RCPT_USER, user_id)
    return None
