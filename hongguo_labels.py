"""Vietnamese display/search aliases; source labels and IDs stay intact."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable


RANK_NOTES = {
    "推荐榜": "Đề xuất",
    "热播榜": "Thịnh hành",
    "新剧榜": "Phim mới",
    "热搜榜": "Được tìm nhiều",
    "必看榜": "Đáng xem",
    "收藏榜": "Được lưu nhiều",
    "预约榜": "Đăng ký xem trước",
    "臻果榜": "Điểm cao",
}

GENRE_NOTES = {
    "都市": "Đô thị", "逆袭": "Vươn lên", "穿越": "Xuyên không",
    "剧情": "Chính kịch", "系统": "Hệ thống", "脑洞": "Ý tưởng lạ",
    "豪门": "Hào môn", "异界": "Dị giới", "重生": "Trọng sinh",
    "古代": "Cổ đại", "乡村": "Nông thôn", "玄幻": "Huyền huyễn",
    "仙侠": "Tiên hiệp", "异能": "Siêu năng lực", "末世": "Tận thế",
    "恋爱": "Tình yêu", "年代": "Niên đại", "求生": "Sinh tồn",
    "奇幻": "Kỳ ảo", "战斗": "Chiến đấu", "科幻": "Khoa học viễn tưởng",
    "囤物资": "Tích trữ vật tư", "修真": "Tu chân", "修仙": "Tu tiên",
    "架空": "Bối cảnh giả tưởng", "冒险": "Phiêu lưu", "萌宝": "Bé đáng yêu",
    "玄幻仙侠": "Huyền huyễn, tiên hiệp", "校园": "Học đường", "搞笑": "Hài hước",
    "种田": "Làm ruộng", "萌系": "Dễ thương", "热血": "Nhiệt huyết",
    "奇幻脑洞": "Kỳ ảo sáng tạo", "总裁": "Tổng tài", "升级流": "Thăng cấp",
    "职场": "Công sở", "都市爱情": "Tình yêu đô thị", "宫廷": "Cung đình",
    "娱乐圈": "Giới giải trí", "搞笑轻松": "Hài nhẹ nhàng",
    "女性成长": "Phụ nữ trưởng thành", "无限流": "Vượt ải nhiều thế giới",
    "古装": "Cổ trang", "种田经营": "Làm ruộng, kinh doanh",
    "古风爱情": "Tình yêu cổ trang", "战神": "Chiến thần",
    "宫斗宅斗": "Đấu đá hậu cung, gia tộc", "亲情": "Tình thân",
    "反转": "Đảo chiều", "传承觉醒": "Thức tỉnh truyền thừa",
    "民国": "Dân Quốc", "古风权谋": "Mưu quyền cổ trang",
    "奇幻爱情": "Tình yêu kỳ ảo", "打脸反派": "Làm bẽ mặt phản diện",
    "现代": "Hiện đại", "武侠": "Võ hiệp", "成长": "Trưởng thành",
    "家族": "Gia tộc", "无厘头": "Hài phi lý", "日常": "Đời thường",
    "爱情": "Tình yêu", "都市日常": "Đời sống đô thị", "穿书": "Xuyên vào truyện",
    "隐藏大佬": "Nhân vật lớn giấu thân phận", "治愈": "Chữa lành",
    "诡秘": "Bí ẩn kỳ dị", "悬疑": "Bí ẩn", "家庭伦理": "Luân lý gia đình",
    "大男主": "Nam chính trung tâm", "大女主": "Nữ chính trung tâm",
    "玩梗": "Chơi meme", "仙侠爱情": "Tình yêu tiên hiệp",
    "年代爱情": "Tình yêu thời xưa", "谍战": "Chiến tranh gián điệp",
    "圆满结局": "Kết thúc viên mãn", "逆袭翻身": "Lội ngược dòng",
    "逆风翻盘": "Lội ngược dòng", "扮猪吃虎": "Giả yếu thắng mạnh",
    "自我救赎": "Tự cứu rỗi", "都市脑洞": "Đô thị sáng tạo", "家庭": "Gia đình",
    "志怪": "Chuyện kỳ dị", "民俗志怪": "Chuyện kỳ dị dân gian",
    "犯罪": "Tội phạm", "青春甜宠": "Thanh xuân ngọt ngào", "少儿": "Thiếu nhi",
    "悬疑推理": "Bí ẩn, suy luận", "都市玄幻": "Huyền huyễn đô thị",
    "快穿": "Xuyên nhanh", "财产争夺": "Tranh giành tài sản", "绝地逃生": "Thoát hiểm",
    "矛盾和解": "Hóa giải mâu thuẫn", "读心术": "Đọc tâm trí", "任务流": "Làm nhiệm vụ",
    "青春": "Thanh xuân", "战力觉醒": "Thức tỉnh sức mạnh", "揭露阴谋": "Vạch trần âm mưu",
    "催泪": "Cảm động rơi lệ", "法宝神器": "Pháp bảo, thần khí",
    "势力纷争": "Tranh chấp thế lực", "美食": "Ẩm thực", "日久生情": "Lâu ngày sinh tình",
    "先婚后爱": "Cưới trước yêu sau", "闪婚": "Cưới chớp nhoáng", "女强": "Nữ cường",
    "年代创业": "Khởi nghiệp thời xưa", "极品亲戚": "Họ hàng phiền phức",
    "马甲文": "Nhiều thân phận bí mật", "虐渣": "Trừng trị kẻ tệ bạc",
    "家长里短": "Chuyện gia đình", "情感觉醒": "Thức tỉnh tình cảm",
    "直爽女主": "Nữ chính thẳng thắn", "空间": "Không gian", "玄学": "Huyền học",
    "动作": "Hành động", "军事": "Quân sự", "喜剧": "Hài kịch",
    "灾难": "Thảm họa", "盗墓": "Trộm mộ", "星际": "Liên hành tinh",
}


def rank_label(label: str) -> str:
    """Accept a rank name or the full 'group · name' UI label."""
    group, separator, name = label.rpartition(" · ")
    name = name.strip()
    note = RANK_NOTES.get(name)
    annotated = f"{name} ({note})" if note else name
    return f"{group}{separator}{annotated}" if separator else annotated


def atomic_genres(tags: Iterable[str] | str | None) -> list[str]:
    """Split source tag bundles, retaining exact atomic labels for filtering."""
    if isinstance(tags, str):
        tags = [tags]
    parts = []
    for tag in tags or ():
        if not isinstance(tag, str):
            continue
        for part in re.split(r"[/、,，]", tag):
            part = part.strip()
            if part:
                parts.append(part)
    return parts


def genre_labels(tags: Iterable[str] | str | None) -> str:
    """Expand combined source tags without mutating the data used by filters."""
    labels = []
    for part in atomic_genres(tags):
        note = GENRE_NOTES.get(part)
        labels.append(f"{part} ({note})" if note else part)
    return ", ".join(labels)


def normalize_genre_search(text: str) -> str:
    """Normalize Vietnamese case/accents and punctuation to word boundaries."""
    decomposed = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", plain, re.UNICODE))


_GENRE_SEARCH_ALIASES = tuple((raw, normalize_genre_search(note)) for raw, note in GENRE_NOTES.items())


def genre_search_terms(query: str) -> tuple[str, ...]:
    """Map a full alias or a meaningful multiword phrase to exact source tags.

    For example, 'tien hiep' also finds 'Huyền huyễn, tiên hiệp'; 'tu' and
    partial syllables do not expand to every genre containing those letters.
    Ordinary title/Chinese searching remains the store's existing LIKE query.
    """
    normalized = normalize_genre_search(query)
    if not normalized:
        return ()
    phrase = " " in normalized
    needle = f" {normalized} "
    return tuple(raw for raw, alias in _GENRE_SEARCH_ALIASES
                 if normalized == alias or (phrase and needle in f" {alias} "))
