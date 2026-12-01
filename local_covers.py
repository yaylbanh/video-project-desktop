"""Read-only cover previews from the local movie library."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable
import warnings

from PIL import Image, ImageOps

from hongguo_watch import parse_title


FolderPaths = Iterable[str | Path] | str | Path | None
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_PREFERRED_STEMS = {"cover": 0, "folder": 1, "poster": 2}


def _ordered_folders(folder_paths: FolderPaths) -> list[Path]:
    if folder_paths is None:
        return []
    if isinstance(folder_paths, (str, Path)):
        folder_paths = [folder_paths]
    folders = []
    seen = set()
    for value in folder_paths:
        if not isinstance(value, (str, Path)) or not str(value).strip():
            continue
        try:
            folder = Path(value).expanduser()
            key = os.path.normcase(str(folder.absolute()))
            if key in seen:
                continue
            seen.add(key)
            exists = folder.is_dir()
        except (OSError, ValueError):
            continue
        season = parse_title(folder.name, folder=True).get("season") or 0
        folders.append((exists, season, folder))
    # Keep input order for equally ranked folders. Project numbers are not seasons.
    folders.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [folder for _exists, _season, folder in folders]


def folder_display_name(folder_paths: FolderPaths) -> str:
    """Keep the recognizable project number and name of the newest local season.

    Existing folders take precedence over missing historical paths. If every
    folder is missing, its highest-season name remains useful for identification.
    """
    folders = _ordered_folders(folder_paths)
    return folders[0].name if folders else ""


def _images_in(folder: Path) -> list[Path]:
    try:
        children = list(folder.iterdir())
    except OSError:
        return []
    images = []
    for child in children:
        if child.suffix.casefold() not in _IMAGE_SUFFIXES:
            continue
        try:
            if child.is_file():
                images.append(child)
        except OSError:
            continue
    return sorted(images, key=lambda image: (
        _PREFERRED_STEMS.get(image.stem.casefold(), 10), image.name.casefold(),
    ))


def find_local_cover(folder_paths: FolderPaths) -> tuple[Path, Path] | None:
    """Find a readable direct-child image, preferring the newest available season.

    Corrupt images and inaccessible/missing folders fall back to the next
    candidate. This helper makes no requests and never creates local files.
    """
    for folder in _ordered_folders(folder_paths):
        for image_path in _images_in(folder):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", Image.DecompressionBombWarning)
                    with Image.open(image_path) as image:
                        image.load()
            except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
                continue
            return folder, image_path
    return None


def render_local_thumbnail(image_path: str | Path, size: tuple[int, int] = (64, 84)) -> Image.Image:
    """Return a detached RGB thumbnail with padding; close every source handle."""
    if len(size) != 2 or any(not isinstance(value, int) or value <= 0 for value in size):
        raise ValueError("Kích thước ảnh thu nhỏ phải gồm hai số nguyên dương.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(image_path) as source:
            with ImageOps.exif_transpose(source) as image:
                image.thumbnail(size, Image.Resampling.LANCZOS)
                with image.convert("RGBA") as pixels:
                    canvas = Image.new("RGB", size, "#fff7ed")
                    position = ((size[0] - pixels.width) // 2, (size[1] - pixels.height) // 2)
                    canvas.paste(pixels, position, pixels)
    return canvas
