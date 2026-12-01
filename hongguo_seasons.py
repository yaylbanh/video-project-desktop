"""Read-only season choices from verified catalogue records.

This module does not discover episodes or imply that a source can be downloaded.
Only seasons present in the supplied catalogue are returned. Callers must leave
conflicting versions unselected until the user chooses the intended source ID.
"""
from __future__ import annotations

from collections import defaultdict
import ntpath
import re

from hongguo_watch import parse_title


def _source(movie: dict) -> dict | None:
    if not isinstance(movie, dict):
        return None
    series_id, title = movie.get("series_id"), movie.get("title")
    if (not isinstance(series_id, str) or not re.fullmatch(r"[0-9]{1,32}", series_id)
            or not isinstance(title, str) or not title.strip()):
        return None
    parsed = parse_title(title)
    if not parsed["base_title"]:
        return None
    return {**movie, **parsed, "series_id": series_id}


def collect_seasons(anchor_movie: dict, catalogue: list[dict], watch_details: dict | None = None) -> list[dict]:
    """Return actual exact-family source choices in numeric season order.

    Each record retains source metadata and adds ``season`` (None if the title
    has no explicit season), ``conflict``, ``conflicting_ids``, ``is_local`` and
    ``local_folders``. Local means a recorded library match, not a filesystem or
    completeness check. No default selection is made. The anchor's known format
    scopes candidates to that format; without one, different formats remain
    separate conflicting choices. Missing season numbers are never filled in.
    """
    anchor = _source(anchor_movie)
    if anchor is None:
        return []
    family = anchor["base_title"]
    content_type = anchor.get("content_type")
    by_id = {}
    for raw in [*catalogue, anchor_movie]:
        source = _source(raw)
        if source is None or source["base_title"] != family:
            continue
        if content_type and source.get("content_type") != content_type:
            continue
        # The selected anchor is the latest verified record for its own ID.
        by_id[source["series_id"]] = source
    groups = defaultdict(list)
    for source in by_id.values():
        groups[source["season"]].append(source["series_id"])

    details = watch_details or {}
    entries = details.get("entries", [])
    links = defaultdict(list)
    for match in details.get("confirmed", []):
        if isinstance(match, dict) and match.get("folder_path"):
            links[str(match.get("series_id", ""))].append(match["folder_path"])
    result = []
    for source in by_id.values():
        season = source["season"]
        conflicts = sorted(groups[season]) if len(groups[season]) > 1 else []
        folders = list(links[source["series_id"]])
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("folder_path"), str):
                continue
            path = entry["folder_path"]
            if not path:
                continue
            local_id = entry.get("series_id")
            if local_id:
                if str(local_id) == source["series_id"]:
                    folders.append(path)
                continue
            if conflicts:
                continue
            local = parse_title(entry.get("title") or entry.get("folder_name") or ntpath.basename(path),
                                folder=not bool(entry.get("title")))
            if local["base_title"] == family and local["season"] == season:
                folders.append(path)
        unique = {}
        for path in folders:
            if isinstance(path, str) and path:
                unique.setdefault(ntpath.normcase(ntpath.normpath(path)), path)
        result.append({**source, "conflict": bool(conflicts), "conflicting_ids": conflicts,
                       "local_folders": list(unique.values()), "is_local": bool(unique)})
    return sorted(result, key=lambda record: (record["season"] is None, record["season"] or 0,
                                               record["title"], record["series_id"]))
