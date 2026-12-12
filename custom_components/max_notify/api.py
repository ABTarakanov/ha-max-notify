"""Minimal async client for the MAX messenger Bot API (dev.max.ru)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import random
import ssl
from typing import Any

import aiohttp
import certifi

from .const import RU_CA_URLS, RU_ROOT_SHA256, SSL_CUSTOM, SSL_INSECURE, SSL_SYSTEM

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 30
UPLOAD_TIMEOUT = 300
SEND_ATTEMPTS = 5


class MaxApiError(Exception):
    """Generic API error."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


class MaxAuthError(MaxApiError):
    """Invalid or inactive token."""


class MaxConnectionError(MaxApiError):
    """Network problem."""

    def __init__(self, message: str, *, not_sent: bool = False) -> None:
        super().__init__(message)
        # True when the request certainly did not reach the server (safe to retry)
        self.not_sent = not_sent


class MaxSSLError(MaxConnectionError):
    """TLS certificate cannot be verified."""


class CaBundleError(Exception):
    """CA bundle is missing, unreadable or not trusted."""


# --------------------------------------------------------------------------- SSL


def build_ssl_context(mode: str, ca_files: list[str]) -> ssl.SSLContext | bool:
    """Build an SSL context. Blocking: call from an executor.

    Raises CaBundleError for a missing or unreadable CA file.
    """
    if mode == SSL_INSECURE:
        return False
    ctx = ssl.create_default_context(cafile=certifi.where())
    if mode == SSL_SYSTEM:
        return ctx
    for path in ca_files:
        try:
            ctx.load_verify_locations(cafile=path)
        except FileNotFoundError as err:
            raise CaBundleError(f"CA file not found: {path}") from err
        except (ssl.SSLError, ValueError, OSError) as err:
            if mode == SSL_CUSTOM:
                raise CaBundleError(f"CA file is not readable PEM: {path}: {err}") from err
            raise CaBundleError(f"Stored CA bundle is broken: {err}") from err
    return ctx


def _sha256_der(cert: Any) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding

    return hashlib.sha256(cert.public_bytes(Encoding.DER)).hexdigest()


def validate_ru_bundle(data: bytes) -> bytes:
    """Check a PEM bundle: pinned root must be present, others signed by it.

    Returns the normalized PEM bundle (root first). Raises CaBundleError.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    try:
        certs = x509.load_pem_x509_certificates(data)
    except ValueError as err:
        raise CaBundleError(f"not a PEM certificate: {err}") from err
    root = next((c for c in certs if _sha256_der(c) == RU_ROOT_SHA256), None)
    if root is None:
        raise CaBundleError("Russian Trusted Root CA fingerprint mismatch")
    out = [root.public_bytes(Encoding.PEM)]
    for cert in certs:
        if cert is root:
            continue
        try:
            cert.verify_directly_issued_by(root)
        except Exception as err:  # noqa: BLE001
            raise CaBundleError(f"certificate {cert.subject.rfc4514_string()} is not issued by the pinned root") from err
        out.append(cert.public_bytes(Encoding.PEM))
    return b"".join(out)


async def download_ru_ca(session: aiohttp.ClientSession) -> bytes:
    """Download Russian Trusted Root/Sub CA from gu-st.ru and verify them.

    The download itself may be unverified (gu-st.ru can use the same CA),
    but the root is checked against a pinned SHA-256 fingerprint and the
    sub CA must be signed by that root, so a MITM cannot inject its own CA.
    """
    blobs: list[bytes] = []
    for url in RU_CA_URLS:
        data: bytes | None = None
        for verify in (True, False):
            try:
                async with session.get(
                    url, ssl=True if verify else False, timeout=aiohttp.ClientTimeout(total=30)
                ) as resp:
                    resp.raise_for_status()
                    data = await resp.read()
                break
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                _LOGGER.debug("Download %s (verify=%s) failed: %s", url, verify, err)
        if data is None:
            if url == RU_CA_URLS[0]:
                raise CaBundleError(f"cannot download {url}")
            _LOGGER.warning("Cannot download %s, continuing with the root CA only", url)
            continue
        blobs.append(data.strip() + b"\n")
    return validate_ru_bundle(b"".join(blobs))


# --------------------------------------------------------------------------- API


def _retry_after(resp: aiohttp.ClientResponse) -> float | None:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class MaxApi:
    """MAX Bot API client."""

    def __init__(self, token: str, api_url: str, ssl_ctx: ssl.SSLContext | bool) -> None:
        self._token = token.strip()
        self._base = api_url.rstrip("/")
        self._ssl = ssl_ctx
        self._session: aiohttp.ClientSession | None = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=self._ssl),
                headers={"Authorization": self._token},
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        timeout: float = REQUEST_TIMEOUT,
    ) -> Any:
        url = f"{self._base}{path}"
        clean_params = None
        if params:
            clean_params = {}
            for key, val in params.items():
                if val is None:
                    continue
                if isinstance(val, bool):
                    val = "true" if val else "false"
                elif isinstance(val, (list, tuple)):
                    val = ",".join(str(v) for v in val)
                clean_params[key] = str(val)
        try:
            async with self.session.request(
                method,
                url,
                params=clean_params,
                json=json,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                text = await resp.text()
                try:
                    data: Any = await resp.json(content_type=None) if text else {}
                except ValueError:
                    data = {"message": text[:300]}
                if resp.status == 401:
                    raise MaxAuthError("invalid or inactive token", resp.status)
                code = data.get("code") if isinstance(data, dict) else None
                msg = data.get("message") if isinstance(data, dict) else None
                if resp.status >= 400:
                    raise MaxApiError(
                        f"HTTP {resp.status}: {code or ''} {msg or ''}".strip(),
                        resp.status,
                        code,
                        _retry_after(resp),
                    )
                if isinstance(data, dict) and data.get("success") is False:
                    raise MaxApiError(f"API error: {code or ''} {msg or ''}".strip(), resp.status, code)
                return data
        except (aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError) as err:
            raise MaxSSLError(f"TLS verification failed: {err}") from err
        except aiohttp.ClientConnectorError as err:
            raise MaxConnectionError(f"cannot connect: {err}", not_sent=True) from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MaxConnectionError(f"connection error: {err!r}") from err

    # --- bot info

    async def get_me(self) -> dict[str, Any]:
        return await self._request("GET", "/me")

    # --- messages

    async def send_message(
        self,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        text: str | None = None,
        fmt: str | None = None,
        notify: bool = True,
        attachments: list[dict[str, Any]] | None = None,
        disable_link_preview: bool | None = None,
    ) -> dict[str, Any]:
        if user_id is None and chat_id is None:
            raise MaxApiError("user_id or chat_id required")
        body: dict[str, Any] = {"text": text, "notify": notify}
        if fmt in ("markdown", "html"):
            body["format"] = fmt
        if attachments:
            body["attachments"] = attachments
        params = {
            "user_id": user_id,
            "chat_id": chat_id,
            "disable_link_preview": disable_link_preview,
        }
        delay = 1.0
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                return await self._request("POST", "/messages", params=params, json=body)
            except MaxAuthError:
                raise
            except MaxSSLError:
                raise
            except MaxConnectionError as err:
                # Retry only when the request surely wasn't delivered (no duplicates)
                if not err.not_sent or attempt == SEND_ATTEMPTS:
                    raise
                wait = delay
            except MaxApiError as err:
                retryable = (
                    err.code == "attachment.not.ready"
                    or err.status == 429
                    or (err.status is not None and err.status >= 500)
                )
                if not retryable or attempt == SEND_ATTEMPTS:
                    raise
                wait = err.retry_after if err.retry_after is not None else delay
            await asyncio.sleep(min(wait, 60) + random.uniform(0, 0.5))
            delay = min(delay * 2, 30)
        raise MaxApiError("send failed")

    async def answer_callback(self, callback_id: str, notification: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if notification:
            body["notification"] = notification
        return await self._request("POST", "/answers", params={"callback_id": callback_id}, json=body)

    # --- updates

    async def get_updates(
        self,
        marker: int | None = None,
        timeout: int = 30,
        limit: int = 100,
        types: list[str] | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/updates",
            params={"marker": marker, "timeout": timeout, "limit": limit, "types": types},
            timeout=timeout + 15,
        )

    # --- uploads

    async def upload(self, data: bytes, filename: str, kind: str) -> dict[str, Any]:
        """Upload bytes and return an attachment request dict (kind: image|file)."""
        info = await self._request("POST", "/uploads", params={"type": kind})
        upload_url = info.get("url") if isinstance(info, dict) else None
        if not upload_url:
            raise MaxApiError("upload url missing in response")
        pre_token = info.get("token")

        form = aiohttp.FormData()
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        form.add_field("data", data, filename=filename, content_type=ctype)
        try:
            async with self.session.post(
                upload_url, data=form, timeout=aiohttp.ClientTimeout(total=UPLOAD_TIMEOUT)
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise MaxApiError(f"upload failed: HTTP {resp.status} {text[:200]}", resp.status)
                try:
                    result = await resp.json(content_type=None) if text else {}
                except ValueError:
                    result = {}
        except (aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError) as err:
            raise MaxSSLError(f"TLS error during upload: {err}") from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MaxConnectionError(f"upload error: {err!r}") from err

        if not isinstance(result, dict):
            result = {}
        if kind == "image" and result.get("photos"):
            return {"type": "image", "payload": {"photos": result["photos"]}}
        token = result.get("token") or pre_token
        if not token:
            raise MaxApiError("attachment token missing after upload")
        return {"type": kind, "payload": {"token": token}}
