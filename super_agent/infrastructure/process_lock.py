from pathlib import Path
import os
from ..domain.errors import UserError

class StateLock:
    """OS-held lock, released even after a crash; lock file itself is retained."""
    def __init__(self, directory: Path, lock_name: str = "host.lock"):
        directory.mkdir(parents=True, exist_ok=True)
        self.file = (directory / lock_name).open("a+b")
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                if not self.file.read(1):
                    self.file.write(b"0")
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise UserError("state directory is already owned by another host") from exc

    def close(self):
        if not self.file.closed:
            self.file.close()

