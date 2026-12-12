"""Constants for the MAX Notify integration."""

from __future__ import annotations

DOMAIN = "max_notify"

DEFAULT_API_URL = "https://platform-api2.max.ru"

# Config entry data keys
CONF_TOKEN = "token"
CONF_API_URL = "api_url"
CONF_SSL_MODE = "ssl_mode"
CONF_CA_FILE = "ca_file"
CONF_BOT_NAME = "bot_name"
CONF_BOT_USERNAME = "bot_username"

# Options keys
CONF_RECIPIENTS = "recipients"
CONF_POLLING = "polling"
CONF_ONLY_RECIPIENTS = "only_recipients"
CONF_REPLY_ID = "reply_id"
CONF_ALLOWED_USERS = "allowed_users"

# SSL modes
SSL_AUTO = "auto"  # certifi + сертификаты Минцифры (скачиваются автоматически)
SSL_CUSTOM = "custom"  # certifi + свой CA-файл
SSL_SYSTEM = "system"  # только certifi (если у MAX снова «обычный» сертификат)
SSL_INSECURE = "insecure"  # без проверки сертификата (не рекомендуется)
SSL_MODES = [SSL_AUTO, SSL_CUSTOM, SSL_SYSTEM, SSL_INSECURE]

# Сертификаты НУЦ Минцифры (официальный сайт Госуслуг)
RU_CA_URLS = [
    "https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt",
    "https://gu-st.ru/content/lending/russian_trusted_sub_ca_pem.crt",
]
RU_CA_STORAGE_FILE = "max_notify_russian_ca.pem"
# SHA-256 (DER) of "Russian Trusted Root CA" — the trust anchor is pinned.
# Sub CA is accepted only if it is signed by this root.
RU_ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"

# Recipient types
RCPT_USER = "user"
RCPT_CHAT = "chat"

# Service names
SERVICE_SEND_MESSAGE = "send_message"

# Events
EVENT_MESSAGE = f"{DOMAIN}_message"
EVENT_CALLBACK = f"{DOMAIN}_callback"

# Formats
FORMAT_PLAIN = "plain"
FORMAT_MARKDOWN = "markdown"
FORMAT_HTML = "html"

MAX_TEXT_LENGTH = 4000
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
KNOWN_CHATS_LIMIT = 200
