import re


def strip_mention(text: str, bot_id: int) -> str:
    return re.sub(rf"<@!?{bot_id}>", "", text).strip()


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_markdown(text: str, limit: int = 1900) -> list[str]:
    """Bound Discord messages and close/reopen fenced blocks across chunks."""
    if limit < 40:
        raise ValueError("Message limit must be at least 40")
    chunks = []
    current = ""
    fence: str | None = None
    # Reserve space for the longest reopened fence header and a closing fence.
    for line in text.splitlines(keepends=True):
        is_fence = bool(re.fullmatch(r" {0,3}```[A-Za-z0-9_+.-]{0,24}\s*", line))
        next_fence = None if fence else line.strip()[:30]
        if is_fence:
            # Fence markers must stay whole; splitting a marker corrupts both chunks.
            if _units(current) + _units(line) + 5 > limit and current:
                chunks.append(current.rstrip("\n") + ("\n```" if fence else ""))
                current = (fence + "\n") if fence else ""
            current += line
            fence = next_fence
            continue
        while line:
            reserved = 5 if fence else 0
            budget = limit - _units(current) - reserved
            piece = ""
            used = 0
            for char in line:
                cost = 2 if ord(char) > 0xFFFF else 1
                if used + cost > budget:
                    break
                piece += char
                used += cost
            if not piece:
                chunks.append(current.rstrip("\n") + ("\n```" if fence else ""))
                current = (fence + "\n") if fence else ""
                continue
            current += piece
            line = line[len(piece) :]
            if line:
                chunks.append(current.rstrip("\n") + ("\n```" if fence else ""))
                current = (fence + "\n") if fence else ""
    if current:
        chunks.append(current.rstrip("\n") + ("\n```" if fence else ""))
    return chunks or ["(No response)"]
