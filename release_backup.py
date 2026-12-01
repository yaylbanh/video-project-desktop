"""Back up portable binaries and a consistent SQLite snapshot while the app runs."""
from pathlib import Path
from contextlib import closing
import shutil
import sqlite3
import sys
import time


def backup_portable(source: Path, destination: Path) -> None:
    source = Path(source).resolve(strict=True)
    destination = Path(destination).resolve()
    if not source.is_dir() or destination == source or destination.is_relative_to(source):
        raise ValueError("Backup destination must be outside the installed app")
    if destination.exists():
        raise FileExistsError(destination)
    ignored = shutil.ignore_patterns("*.lock", "search-browser-cache", "hongguo.sqlite3",
                                     "hongguo.sqlite3-wal", "hongguo.sqlite3-shm")
    shutil.copytree(source, destination, ignore=ignored, symlinks=True)
    database = source / "data/hongguo/hongguo.sqlite3"
    if database.is_file():
        snapshot = destination / database.relative_to(source)
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 30

        def progress(_status, _remaining, _total):
            if time.monotonic() > deadline:
                raise TimeoutError("SQLite backup exceeded 30 seconds")

        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader, closing(sqlite3.connect(snapshot)) as writer:
            reader.backup(writer, pages=256, progress=progress)


if __name__ == "__main__":
    backup_portable(Path(sys.argv[1]), Path(sys.argv[2]))
