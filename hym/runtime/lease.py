from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import TextIO


def safe_id(value: str) -> str:
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in value)


class DeviceBusyError(RuntimeError):
    pass


class DeviceLease:
    """用进程锁保证同一设备只被一个 Worker 操作。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._file: TextIO | None = None

    @classmethod
    def for_device(cls, state_dir: Path, device_id: str) -> DeviceLease:
        return cls(state_dir / ".locks" / f"{safe_id(device_id)}.lock")

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            lock_file.close()
            raise DeviceBusyError(f"设备已有任务在运行: {self.path.stem}") from error
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(str(os.getpid()))
        lock_file.flush()
        self._file = lock_file

    def release(self) -> None:
        if self._file is None:
            return
        fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        self._file.close()
        self._file = None

    def __enter__(self) -> DeviceLease:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()
