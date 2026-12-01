"""Conservative scan filtering before requesting a film's full metadata."""
from __future__ import annotations

import json
import re

from hongguo_labels import atomic_genres, genre_search_terms


def matches_scan_filters(item, *, query="", genre="", excluded_genres=(),
                         over_80_episodes=False, over_100_collects=False, complete=False):
    """Reject proven mismatches; a catalogue card may omit full genre/count data.

    ``complete`` is for full detail or stored records. Missing preview tags
    cannot prove that a required genre is absent, and missing save counts
    cannot prove that a new film is below the requested threshold.
    """
    tags = atomic_genres(item.get("tags"))
    if set(tags).intersection(atomic_genres(excluded_genres)):
        return False
    if genre.strip() and genre.strip() not in tags and complete:
        return False
    needle = query.strip().casefold()
    if needle:
        title = str(item.get("title") or "").casefold()
        tag_text = json.dumps(item.get("tags") or [], ensure_ascii=False).casefold()
        pattern = re.escape(needle).replace("%", ".*").replace("_", ".")
        matched = (re.search(pattern, title, re.S) or re.search(pattern, tag_text, re.S)
                   or set(tags).intersection(genre_search_terms(query)))
        if not matched and complete:
            return False
    for enabled, field, threshold in ((over_80_episodes, "episode_count", 80),
                                       (over_100_collects, "collects", 100)):
        if enabled:
            value = item.get(field)
            if type(value) in (int, float):
                if value <= threshold:
                    return False
            elif complete:
                return False
    return True
