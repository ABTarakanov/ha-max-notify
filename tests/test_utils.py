import pytest

from max_notify.utils import (
    build_keyboard,
    compose_text,
    extract_chat,
    is_authorized,
    parse_command,
    parse_target,
    plan_messages,
    split_text,
)

RCPTS = {"user:1": {}, "chat:-100": {}}


def test_split_text_keeps_content_and_limit():
    text = "a" * 3000 + "\n" + "b" * 3000
    parts = split_text(text)
    assert len(parts) == 2
    assert all(len(p) <= 4000 for p in parts)
    assert "".join(parts) == text.replace("\n", "")


def test_split_text_without_breaks():
    parts = split_text("x" * 9000)
    assert [len(p) for p in parts] == [4000, 4000, 1000]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("user:5", ("user", 5)),
        ("chat:-7", ("chat", -7)),
        (" -77 ", ("chat", -77)),
        ("12", ("user", 12)),
        ("foo", None),
        ("group:1", None),
    ],
)
def test_parse_target(raw, expected):
    assert parse_target(raw) == expected


@pytest.mark.parametrize(
    ("text", "cmd"),
    [("/status now", "/status"), ("/Status@my_bot", "/status"), ("hello", None), ("", None)],
)
def test_parse_command(text, cmd):
    assert parse_command(text) == cmd


def test_keyboard_flat_and_rows():
    kb = build_keyboard([[{"text": "A", "callback": "a"}, {"text": "B", "url": "https://x"}], "C"])
    rows = kb["payload"]["buttons"]
    assert rows[0][0] == {"type": "callback", "text": "A", "payload": "a"}
    assert rows[0][1]["type"] == "link"
    assert rows[1][0]["payload"] == "C"


def test_keyboard_limits():
    with pytest.raises(ValueError):
        build_keyboard([[{"text": str(i)} for i in range(8)]])
    with pytest.raises(ValueError):
        build_keyboard([[{"text": "a", "url": "u"}] * 4])
    with pytest.raises(ValueError):
        build_keyboard([[{"text": "a"}] for _ in range(31)])
    with pytest.raises(ValueError):
        build_keyboard([{"no": "text"}])


def test_compose_text_html_escapes_title():
    assert compose_text("m", "<T>", "html") == "<b>&lt;T&gt;</b>\nm"
    assert compose_text("m", None, "html") == "m"


def test_plan_messages_files_separate_and_keyboard_last():
    img = {"type": "image"}
    f1, f2 = {"type": "file", "n": 1}, {"type": "file", "n": 2}
    kb = {"type": "inline_keyboard"}
    plan = plan_messages("hi", [img], [f1, f2], kb)
    assert plan[0] == {"text": "hi", "attachments": [img]}
    assert plan[1] == {"text": None, "attachments": [f1]}
    assert plan[2] == {"text": None, "attachments": [f2, kb]}


def test_plan_messages_limits():
    with pytest.raises(ValueError):
        plan_messages("x", [{}] * 13, [], None)
    with pytest.raises(ValueError):
        plan_messages("", [], [], None)


def test_extract_chat_ignores_bots():
    upd = {"update_type": "message_created", "message": {"sender": {"user_id": 5, "is_bot": True}, "recipient": {"chat_type": "dialog"}}}
    assert extract_chat(upd) is None


def test_extract_chat_group():
    upd = {"update_type": "message_created", "message": {"sender": {"user_id": 5}, "recipient": {"chat_type": "chat", "chat_id": -100}}}
    assert extract_chat(upd)[:2] == ("chat", -100)


def test_authorization_dialog():
    assert is_authorized(RCPTS, [], 1, None, "dialog")
    assert not is_authorized(RCPTS, [], 2, None, "dialog")


def test_authorization_group_requires_trusted_member():
    # chat is a recipient, but user 2 is a guest
    assert not is_authorized(RCPTS, [], 2, -100, "chat")
    assert is_authorized(RCPTS, [2], 2, -100, "chat")
    assert is_authorized(RCPTS, [], 1, -100, "chat")
    # trusted user in a chat that is not a recipient
    assert not is_authorized(RCPTS, [], 1, -200, "chat")


def test_authorization_unknown_chat():
    assert is_authorized(RCPTS, [], 1, None, "unknown")
    assert not is_authorized(RCPTS, [], 3, None, "unknown")
