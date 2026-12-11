import pytest

from multiplayer_ai_v2.attachments import content_parts
from multiplayer_ai_v2.interfaces.formatting import split_markdown, strip_mention
from multiplayer_ai_v2.models import Attachment, HubError


def test_remove_only_target_bot_mention():
    assert strip_mention("<@123> hi <@!123> <@999>", 123) == "hi  <@999>"


@pytest.mark.parametrize(
    "text",
    [
        "plain " * 1500,
        "```python\n" + "print('hello')\n" * 500 + "```\nDone",
        "😀" * 4000,
        "x" * 7000,
        "```\n" + "x" * 7000 + "\n```",
        "x" * 1892 + "\n```python\nprint('ok')\n```",
    ],
)
def test_chunks_fit_discord_and_balance_fences(text):
    chunks = split_markdown(text)
    assert all(len(c.encode("utf-16-le")) // 2 <= 1900 for c in chunks)
    assert all(c.count("```") % 2 == 0 for c in chunks)


def test_attachments_are_inline_data_and_sanitized_labels():
    parts = content_parts(
        "Question",
        (
            Attachment("../../script.py", b"print('ok')"),
            Attachment("picture.png", b"\x89PNG\r\n\x1a\n..."),
        ),
        byte_limit=1000,
        count_limit=3,
    )
    assert "../" not in parts[1].text
    assert parts[2].kind == "image"
    assert parts[2].mime_type == "image/png"
    assert not parts[2].data.startswith("http")


@pytest.mark.parametrize(
    "attachment",
    [
        Attachment("picture.png", b"fake image"),
        Attachment("bad.txt", b"\0binary"),
        Attachment("file.zip", b"PK archive"),
        Attachment("bad.pdf", b"not PDF"),
    ],
)
def test_unsupported_attachments_are_rejected(attachment):
    with pytest.raises(HubError):
        content_parts("", (attachment,), byte_limit=1000, count_limit=3)


def test_attachment_limits_apply_to_actual_bytes():
    with pytest.raises(HubError, match="size"):
        content_parts("", (Attachment("x.txt", b"x" * 101),), byte_limit=100, count_limit=3)
