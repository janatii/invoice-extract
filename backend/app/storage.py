"""Original-file storage. Local folder for now; the interface is what MinIO/S3 would implement later."""
from pathlib import Path

from . import db


class LocalStorage:
    def __init__(self, root: Path):
        self.root = root

    def _p(self, name: str) -> Path:
        p = (self.root / name).resolve()
        if self.root.resolve() not in p.parents:
            raise ValueError("Invalid storage key")
        return p

    def put(self, name: str, data: bytes) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._p(name).write_bytes(data)

    def read(self, name: str) -> bytes:
        return self._p(name).read_bytes()

    def exists(self, name: str) -> bool:
        return self._p(name).exists()

    def path(self, name: str) -> Path:
        """Local path for streaming responses (an object store would return a presigned URL instead)."""
        return self._p(name)

    def delete(self, name: str) -> None:
        self._p(name).unlink(missing_ok=True)


storage = LocalStorage(db.UPLOAD_DIR)
