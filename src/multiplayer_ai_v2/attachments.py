import base64
import re

from .models import Attachment, ContentPart, HubError

TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".py",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".csv",
        ".tsv",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".html",
        ".css",
        ".sql",
        ".rs",
        ".go",
        ".java",
        ".c",
        ".h",
        ".cpp",
        ".xml",
    }
)


def content_parts(
    prompt: str, attachments: tuple[Attachment, ...], *, byte_limit: int, count_limit: int
) -> tuple[ContentPart, ...]:
    if len(attachments) > count_limit or sum(len(a.content) for a in attachments) > byte_limit:
        raise HubError("Attachments exceed the configured count or size limit")
    parts = [ContentPart("text", text=prompt)] if prompt.strip() else []
    for attachment in attachments:
        name = re.sub(r"[^A-Za-z0-9._-]", "_", attachment.name)[:100] or "attachment"
        suffix = "." + name.rsplit(".", 1)[-1].lower()
        data = attachment.content
        mime = None
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif data.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            mime = "image/webp"
        if mime:
            parts.append(
                ContentPart(
                    "image", name=name, mime_type=mime, data=base64.b64encode(data).decode("ascii")
                )
            )
        elif suffix == ".pdf" and data.startswith(b"%PDF-"):
            parts.append(
                ContentPart(
                    "file",
                    name=name,
                    mime_type="application/pdf",
                    data=base64.b64encode(data).decode("ascii"),
                )
            )
        elif suffix in TEXT_EXTENSIONS and b"\0" not in data:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise HubError("Text attachments must be UTF-8") from None
            parts.append(ContentPart("text", text=f"Attached file {name}:\n{text}"))
        else:
            raise HubError(
                "Supported attachments are PNG/JPEG/GIF/WebP images, PDFs, and UTF-8 text/code"
            )
    if not parts:
        raise HubError("Send a question or an attachment")
    return tuple(parts)
