"""Conservative, local-only title matching for a downloaded drama library.

No fuzzy matches and no guesses from counts of media/subtitle files.  The small
HG ``简介.txt`` export is the only source of a trusted local episode count.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
import unicodedata


HAN = r"\u3400-\u4dbf\u4e00-\u9fff"
_NUMBER = r"[0-9零〇一二两三四五六七八九十百]+"
_SEASON_MARKER = re.compile(r"(?:第\s*|(?=[0-9]))(" + _NUMBER + r")\s*季")
_SEASON = re.compile(r"(?:[（(【\[]\s*)?" + _SEASON_MARKER.pattern + r"\s*(?:[）)】\]]\s*)?$")
_EDITORIAL = re.compile(r"^(?:en|es|pt|pt-br|brazil|brasil|english|spanish|portuguese|co\s+dai|cổ\s+đại|全集|完整版|完结|完)$", re.I)


def _integer(text: str) -> int | None:
    if text.isdigit():
        number = int(text)
        return number if 1 <= number <= 999 else None
    digits = dict(zip("零〇一二两三四五六七八九", [0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9]))
    result, digit = 0, 0
    for character in text:
        if character in digits:
            digit = digits[character]
        elif character in "十百":
            result += (digit or 1) * (10 if character == "十" else 100)
            digit = 0
        else:
            return None
    result += digit
    return result if 1 <= result <= 999 else None


def _clean_title(title: str, *, folder: bool = False) -> str:
    title = unicodedata.normalize("NFKC", title).strip()
    if folder:
        # These are project numbers, including 123.4 and 126-2, never seasons.
        # Do not remove the leading 3 from 3D, nor numbers inside the title.
        title = re.sub(r"^\d{1,9}(?:[.,-]\d{1,9})*[.\s_-]*(?=[" + HAN + r"])", "", title)
        title = re.sub(r"^\d{1,9}(?:[.,-]\d{1,9})*[.\s_-]+(?=[A-Za-z])", "", title)
    def parenthetical(match):
        return "" if _EDITORIAL.fullmatch(match.group(1).strip()) else match.group(0)
    title = re.sub(r"\(([^()]*)\)", parenthetical, title)
    title = re.sub(r"^(?:co\s+dai|cổ\s+đại)\s+", "", title, flags=re.I)
    title = re.sub(r"\s+(?:co\s+dai|cổ\s+đại)$", "", title, flags=re.I)
    title = re.sub(r"(?:[_\s-]+)?(?:全集|完整版|完结)$", "", title)
    return title.strip(" ._-\t")


def normalize_title(title: str) -> str:
    """NFKC + case folding + punctuation/space removal; preserve letters/digits."""
    return "".join(character for character in unicodedata.normalize("NFKC", title).casefold()
                   if unicodedata.category(character)[0] in {"L", "N"})


def _season_parts(cleaned: str) -> tuple[str, int | None]:
    # The source also writes explicit seasons as "第3季！". Punctuation after
    # the season does not name another arc; semantic suffixes remain intact.
    match = _SEASON.search(cleaned.rstrip(" .,!?:;。…、"))
    season = _integer(match.group(1)) if match else None
    base = cleaned[:match.start()] if match and season is not None else cleaned
    return base, season


def readable_family_title(title: str) -> str:
    """Strip a recognized season while retaining the readable source title."""
    return _season_parts(_clean_title(title))[0].strip()


def parse_title(title: str, *, folder: bool = False) -> dict:
    cleaned = _clean_title(title, folder=folder)
    base, season = _season_parts(cleaned)
    return {"title": cleaned, "base_title": normalize_title(base), "season": season,
            "normalized_title": normalize_title(cleaned), "season_evidence": "explicit" if season else None}


def has_later_season_marker(title: str) -> bool:
    """Recognize sequel labels without claiming a family match for named arcs."""
    return any((_integer(match.group(1)) or 1) > 1
               for match in _SEASON_MARKER.finditer(_clean_title(title)))


def _substantial(base: str) -> bool:
    han_count = len(re.findall("[" + HAN + "]", base))
    return han_count >= 6 or sum(character.isalnum() for character in base) >= 12


def _metadata(path: Path) -> dict:
    if path.stat().st_size > 128 * 1024:
        return {}
    raw = path.read_bytes()
    text = None
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            candidate = raw.decode(encoding)
            if re.search(r"^(?:剧名|总集数)\s*[:：]", candidate, re.M):
                text = candidate
                break
        except UnicodeError:
            continue
    if text is None:
        return {}
    fields = {}
    # Never mine IDs or counts from synopsis prose.
    header = re.split(r"^简介\s*[:：]", text, maxsplit=1, flags=re.M)[0]
    for line in header.splitlines():
        match = re.match(r"^\s*([^:：]+)\s*[:：]\s*(.*?)\s*$", line)
        if match:
            fields[match.group(1).strip()] = match.group(2).strip()
    result = {"title": fields.get("剧名", ""), "author": fields.get("作者", ""),
              "source_visible_text": fields.get("上线时间", ""), "metadata_path": str(path)}
    count = fields.get("总集数", "")
    if re.fullmatch(r"[1-9]\d{0,5}(?:\s*集)?", count):
        result["episode_count"] = int(re.match(r"\d+", count).group())
    result["series_id"] = None
    for key in ("series_id", "剧集ID", "短剧ID", "作品ID"):
        value = fields.get(key, "")
        if re.fullmatch(r"\d{10,32}", value):
            result["series_id"] = value
            break
    if result["series_id"] is None:
        for key in ("链接", "来源链接", "原链接", "网址", "URL"):
            match = re.search(r"https://hongguoduanju\.com/detail\?series_id=(\d{10,32})(?:&|$)", fields.get(key, ""))
            if match:
                result["series_id"] = match.group(1)
                break
    return result


def _paired_suffixes(records: list[dict], known_bases: set[str]) -> None:
    """A plain 2..9 is a season only with a separately known exact base title."""
    for record in records:
        if record.get("season") is not None:
            continue
        match = re.fullmatch(r"(.+?)([2-9])", record["title"])
        if not match:
            continue
        base = normalize_title(match.group(1))
        if base in known_bases and _substantial(base):
            record.update(base_title=base, season=int(match.group(2)), season_evidence="paired-title")


class LocalLibrary:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser().resolve()

    def snapshot(self) -> list[dict]:
        if not self.root.is_dir():
            raise ValueError(f"Không tìm thấy thư mục phim: {self.root}")
        entries = []
        for folder in sorted(self.root.iterdir(), key=lambda path: path.name.casefold()):
            if not folder.is_dir() or folder.is_symlink() or folder.name.startswith("."):
                continue
            parsed = parse_title(folder.name, folder=True)
            metadata = {}
            warning = ""
            try:
                direct = folder / "简介.txt"
                if direct.is_file():
                    metadata = _metadata(direct)
                else:
                    # Some HG exports live in a single immediate 'su ...' folder.
                    candidates = []
                    for child in sorted(folder.iterdir(), key=lambda path: path.name.casefold()):
                        if child.is_dir() and not child.is_symlink() and (child / "简介.txt").is_file():
                            candidate = _metadata(child / "简介.txt")
                            if candidate.get("title"):
                                candidate_title = parse_title(candidate["title"])
                                if candidate_title["normalized_title"] == parsed["normalized_title"]:
                                    candidates.append(candidate)
                    fingerprints = {(normalize_title(item["title"]), item.get("series_id"), item.get("episode_count")) for item in candidates}
                    if len(fingerprints) == 1:
                        metadata = candidates[0]
                    elif len(fingerprints) > 1:
                        warning = "Các file giới thiệu trong thư mục có thông tin không thống nhất."
            except (OSError, UnicodeError) as exc:
                warning = str(exc)
            if metadata.get("title"):
                parsed = parse_title(metadata["title"])
            if not parsed["base_title"] or parsed["base_title"].isdigit():
                continue
            entries.append({**parsed, "folder_path": str(folder), "folder_name": folder.name,
                            "series_id": metadata.get("series_id"), "episode_count": metadata.get("episode_count"),
                            "author": metadata.get("author", ""), "source_visible_text": metadata.get("source_visible_text", ""),
                            "metadata_path": metadata.get("metadata_path"), "warning": warning,
                            "confidence": "metadata" if metadata.get("title") else "folder"})
        _paired_suffixes(entries, {entry["base_title"] for entry in entries})
        return entries


def match_catalogue(entries: list[dict], movies: list[dict]) -> dict:
    locals_ = []
    for entry in entries:
        parsed = parse_title(entry.get("title", ""))
        locals_.append({**parsed, **entry})
    sources = []
    seen_source_ids = set()
    for movie in movies:
        source_id = str(movie["series_id"])
        if source_id in seen_source_ids:
            continue
        seen_source_ids.add(source_id)
        name = movie.get("title") or movie.get("series_name") or ""
        parsed = parse_title(name)
        sources.append({**movie, **parsed, "series_id": source_id})
    known_bases = {entry["base_title"] for entry in locals_}
    _paired_suffixes(sources, known_bases)
    _paired_suffixes(locals_, known_bases | {source["base_title"] for source in sources})
    for source in sources:
        source["source_season"] = source["season"]
    source_ids = {source["series_id"]: source for source in sources}
    by_base = defaultdict(list)
    for source in sources:
        by_base[source["base_title"]].append(source)
    local_groups = defaultdict(list)
    for local in locals_:
        local_groups[local["base_title"]].append(local)
    confirmed, families, ambiguous, matched_paths = [], [], [], set()
    for base, group in sorted(local_groups.items()):
        source_group = by_base.get(base, [])
        # Same season with two distinct IDs can be remakes or another format.
        season_ids = defaultdict(set)
        for source in source_group:
            season_ids[source["season"] or 1].add(source["series_id"])
        duplicate_seasons = {season: sorted(ids) for season, ids in season_ids.items() if len(ids) > 1}
        family_safe = bool(source_group) and _substantial(base) and not duplicate_seasons
        maximum = max((local.get("season") or 0 for local in group), default=0)
        ids_for_family = set()
        has_id_match = False
        for local in group:
            source = source_ids.get(str(local.get("series_id"))) if local.get("series_id") else None
            kind = "id" if source else "title"
            # Ambiguous remakes of another season must not hide an exact,
            # unique match of the season already present on this computer.
            # Whole-family safety below remains stricter for new-season alerts.
            if source is None and source_group and _substantial(base):
                eligible = [candidate for candidate in source_group
                            if candidate["season"] == local.get("season")
                            or (local.get("season") is None and candidate["season"] == 1)
                            or (local.get("season") == 1 and candidate["season"] is None)]
                if len(eligible) == 1:
                    source = eligible[0]
            if source is not None:
                has_id_match |= kind == "id"
                matched_paths.add(local["folder_path"])
                ids_for_family.add(source["series_id"])
                if local.get("season") is None and source["season"] == 1:
                    maximum = max(maximum, 1)
                confirmed.append({"folder_path": local["folder_path"], "series_id": source["series_id"],
                                  "match_kind": kind, "local_title": local["title"],
                                  "local_season": local.get("season"), "source_season": source["season"],
                                  "local_episode_count": local.get("episode_count"), "base_title": base})
        if family_safe:
            matched_paths.update(local["folder_path"] for local in group)
        if duplicate_seasons:
            ambiguous_paths = [local["folder_path"] for local in group
                               if (local.get("season") or 1) in duplicate_seasons
                               and local["folder_path"] not in matched_paths]
            ambiguous.append({"base_title": base, "local_folders": ambiguous_paths,
                              "reason": "Nhiều mã phim cùng tên và cùng mùa; cần xác nhận bản phim.",
                              "source_movies": source_group, "conflicting_seasons": duplicate_seasons})
        families.append({"base_title": base, "local_titles": list(dict.fromkeys(local["title"] for local in group)),
                         "local_folders": [local["folder_path"] for local in group], "local_max_season": maximum,
                         "local_series_ids": sorted(ids_for_family | {str(local["series_id"]) for local in group if local.get("series_id")}),
                         "source_movies": source_group, "matched": family_safe,
                         "has_id_match": has_id_match})
    return {"confirmed": confirmed, "families": families,
            "unmatched": [entry for entry in locals_ if entry["folder_path"] not in matched_paths],
            "ambiguous": ambiguous}
