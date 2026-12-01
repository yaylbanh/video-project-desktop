"""Choose one existing application/data directory for both launch methods."""
from __future__ import annotations

from pathlib import Path
import sys


def resolve_app_dir(
    source_dir: Path,
    *,
    frozen: bool = False,
    executable: Path | None = None,
) -> Path:
    """Use an installed portable copy's data when running this source checkout.

    A standalone frozen application always keeps its own directory, including
    when moved to another location. No files or directories are created here.
    """
    if frozen:
        return Path(executable if executable is not None else sys.executable).resolve().parent
    source = Path(source_dir).resolve()
    installed = source / "dist" / "VideoProjectManagerPortable"
    if ((installed / "VideoProjectManagerPortable.exe").is_file()
            and (installed / "data" / "hongguo" / "hongguo.sqlite3").is_file()):
        return installed
    return source
