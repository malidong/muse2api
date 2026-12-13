"""Small configuration files written with atomic replacement."""

from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile


def write_atomic_text(path: Path, text: str) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(text)
        temporary.replace(path)
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
