import asyncio
import ctypes
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..models import HubError


@dataclass(repr=False)
class Credentials:
    client_id: str
    host_id: str
    subject: str | None = None
    email: str | None = None
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    id_token: str | None = field(default=None, repr=False)
    expires_at: float = 0
    earliest_refresh_at: float = 0
    scopes: tuple[str, ...] = ()

    def clear_tokens(self) -> None:
        self.access_token = self.refresh_token = self.id_token = None
        self.expires_at = self.earliest_refresh_at = 0


def _dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    """Bind Windows credentials to this OS user's profile without storing another key."""
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    function.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise HubError("Cannot protect/unlock OAuth credentials for this Windows account")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel.LocalFree(target.data)


class CredentialStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._locks: dict[str, asyncio.Lock] = {}

    def _path(self, key: str, suffix: str = ".dat") -> Path:
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,140}", key):
            raise HubError("Invalid credential account label")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.directory / (key + suffix)

    @asynccontextmanager
    async def lock(self, key: str):
        async with self._locks.setdefault(key, asyncio.Lock()):
            path = self._path(key, ".lock")
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"0")
                deadline = time.monotonic() + 15
                while True:
                    try:
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise HubError(
                                "Another process is updating this account; retry shortly"
                            ) from None
                        await asyncio.sleep(0.05)
                yield
            finally:
                os.close(descriptor)

    def _write(self, path: Path, data: bytes) -> None:
        descriptor, temporary = tempfile.mkstemp(prefix=".oauth-", dir=self.directory)
        try:
            with os.fdopen(descriptor, "wb") as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    async def host_id(self) -> str:
        async with self.lock("host"):
            path = self._path("host", ".json")
            if path.exists():
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))["host_id"]
                    uuid.UUID(value.removeprefix("urn:uuid:"))
                    if not value.startswith("urn:uuid:"):
                        raise ValueError
                    return value
                except ValueError, KeyError, TypeError:
                    raise HubError("The persisted host ID is invalid; restore its backup") from None
            value = "urn:uuid:" + str(uuid.uuid4())
            self._write(path, json.dumps({"host_id": value}).encode())
            return value

    def load(self, key: str) -> Credentials | None:
        try:
            path = self._path(key)
            metadata = path.stat()
        except FileNotFoundError:
            return None
        except OSError:
            raise HubError(
                "Cannot access saved OAuth credentials. Check file permissions and run "
                "sign-in and the bot under the same OS account."
            ) from None
        if metadata.st_size > 200_000:
            raise HubError("Credential record is invalid")
        if os.name != "nt" and metadata.st_mode & 0o077:
            raise HubError("OAuth credential files must have owner-only permissions (0600)")
        try:
            data = path.read_bytes()
        except OSError:
            raise HubError(
                "Cannot read saved OAuth credentials. Check file permissions and run "
                "sign-in and the bot under the same OS account."
            ) from None
        if data.startswith(b"AHDPAPI1") and os.name == "nt":
            data = _dpapi(data[8:], decrypt=True)
        elif data.startswith(b"AHJSON1") and os.name != "nt":
            data = data[7:]
        else:
            raise HubError("OAuth credentials belong to another host format; sign in on this host")
        try:
            raw = json.loads(data)
            raw["scopes"] = tuple(raw.get("scopes", []))
            return Credentials(**raw)
        except ValueError, TypeError, KeyError:
            raise HubError("Cannot read the protected OAuth record") from None

    def save(self, key: str, record: Credentials) -> None:
        path = self._path(key)
        data = json.dumps(asdict(record), ensure_ascii=False).encode("utf-8")
        data = b"AHDPAPI1" + _dpapi(data) if os.name == "nt" else b"AHJSON1" + data
        self._write(path, data)

    def labels(self) -> list[str]:
        if not self.directory.exists():
            return []
        return sorted(p.stem for p in self.directory.glob("*.dat"))
