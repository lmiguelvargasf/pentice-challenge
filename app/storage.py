import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from tempfile import mkstemp
from threading import Lock

from pydantic import BaseModel


class JsonFile[T: BaseModel]:
    """One writer at a time. Readers see either complete snapshot."""

    def __init__(self, path: Path, model: type[T]):
        self.path = path
        self.model = model
        self._writer = Lock()

    def _load(self) -> tuple[T, str | None]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return self.model(), None
        return self.model.model_validate_json(raw), raw

    async def read(self) -> T:
        snapshot, _ = await asyncio.to_thread(self._load)
        return snapshot

    async def update[R](self, change: Callable[[T], R]) -> R:
        # Keep the lock in the thread doing the I/O. Cancelling the awaiting
        # coroutine cannot release it midway through a read-modify-write.
        def transaction() -> R:
            with self._writer:
                snapshot, original = self._load()
                result = change(snapshot)
                updated = snapshot.model_dump_json(by_alias=True)
                if updated != original:
                    self._replace(updated)
                return result

        return await asyncio.to_thread(transaction)

    def _replace(self, data: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)
