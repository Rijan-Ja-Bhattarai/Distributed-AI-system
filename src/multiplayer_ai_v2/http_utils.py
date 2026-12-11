from .models import HubError


async def read_limited(reader, limit: int) -> bytes:
    """Read a whole HTTP body even when it arrives in separate network chunks."""
    chunks, total = [], 0
    while chunk := await reader.read(min(8192, limit - total + 1)):
        total += len(chunk)
        if total > limit:
            raise HubError("Provider HTTP response exceeded its size limit")
        chunks.append(chunk)
    return b"".join(chunks)
