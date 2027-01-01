"""Парсинг времени, ссылок и прочие мелочи."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HMS_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s?)?$", re.IGNORECASE)
_RANGE_SPLIT_RE = re.compile(r"\s*(?:-|–|—|\.\.|\s+до\s+|\s+to\s+|\s+)\s*", re.IGNORECASE)


def find_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    if not m:
        return None
    return m.group(0).rstrip(").,;!?»")


def find_urls(text: str, extra=()) -> list[tuple[str, str]]:
    """Все ссылки по порядку, без повторов: [(url, текст после неё до следующей ссылки)]."""
    text = text or ""
    ms = list(URL_RE.finditer(text))
    out, seen = [], set()
    for i, m in enumerate(ms):
        url = m.group(0).rstrip(").,;!?»")
        tail = text[m.end(): ms[i + 1].start() if i + 1 < len(ms) else len(text)]
        if url not in seen:
            seen.add(url)
            out.append((url, tail.strip()))
    for url in extra:
        if url and url not in seen:
            seen.add(url)
            out.append((url, ""))
    return out


def parse_time(s: str) -> float | None:
    """'83', '1:23', '1:02:03', '1:23.5', '1h2m3s', '2m30s', '90s' -> секунды."""
    s = (s or "").strip().lower().replace(",", ".")
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
        if len(parts) > 3:
            return None
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        total = 0.0
        for n in nums:
            total = total * 60 + n
        return total
    try:
        return float(s)
    except ValueError:
        pass
    m = _HMS_RE.match(s)
    if m and any(m.groups()):
        h, mi, se = m.groups()
        return int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)
    return None


def parse_range(text: str) -> tuple[float, float | None] | None:
    """'1:20-2:45', '1:20 - ', 'с 1:20 до 2:45', '80 165' -> (start, end|None)."""
    t = (text or "").strip().lower()
    t = re.sub(r"^(с|from)\s+", "", t)
    if not t:
        return None
    parts = [p for p in _RANGE_SPLIT_RE.split(t, maxsplit=1)]
    if len(parts) == 1:
        # «1:20-» уже разрезано выше; одиночное время = от него до конца
        st = parse_time(parts[0].rstrip("-–—"))
        return (st, None) if st is not None else None
    a, b = parts[0], parts[1]
    st = parse_time(a) if a else 0.0
    if st is None:
        return None
    if not b or b in ("end", "конец", "конца"):
        return st, None
    en = parse_time(b)
    if en is None:
        return None
    return st, en


def parse_ranges(text: str) -> list[tuple[float, float | None]] | None:
    """'41:27-43:30, 57:42-1:02:26' -> все отрезки по порядку; None, если хоть один не понят."""
    one = parse_range(text)  # сначала целиком: запятая бывает и дробной — «1:20,5-2:45»
    if one:
        return [one]
    out = [parse_range(p) for p in re.split(r"[,;+\n]+|\s+и\s+", text or "") if p.strip()]
    return out if out and all(out) else None


def fmt_time(sec: float | None) -> str:
    if sec is None:
        return "?"
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_size(b: float | None) -> str:
    if not b:
        return "?"
    mb = b / 1024 / 1024
    if mb >= 1024:
        return f"{mb / 1024:.1f} ГБ"
    return f"{mb:.0f} МБ" if mb >= 10 else f"{mb:.1f} МБ"


def youtube_start(url: str) -> float | None:
    """Достаёт t=/start= из ссылки YouTube."""
    try:
        q = parse_qs(urlparse(url).query)
    except ValueError:
        return None
    for key in ("t", "start"):
        if key in q:
            return parse_time(q[key][0])
    return None


def safe_name(name: str, limit: int = 100) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "video").strip(" .")
    name = re.sub(r"\s+", " ", name)
    return (name[:limit].rstrip(" .") or "video")


def plural(n: int, one: str, few: str, many: str) -> str:
    """5 → «5 файлов»"""
    k = many if 11 <= n % 100 <= 14 else one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many
    return f"{n} {k}"


def short_error(e: BaseException) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).strip()
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube сейчас не пускает бота. Попробуйте ещё раз через час."
    if "private video" in low:
        return "Это закрытое видео, скачать его нельзя."
    if "this video is not available" in low or "video unavailable" in low or "has been removed" in low:
        return "Видео удалено или недоступно."
    if any(x in low for x in ("log in", "login", "cookies", "sign in", "registered users")):
        return "Это видео открывается только после входа в аккаунт, боту оно недоступно."
    if "unsupported url" in low:
        return "Этот сайт не поддерживается."
    if "requested format is not available" in low:
        return "Нужный формат недоступен — попробуйте другое качество."
    if "http error 403" in low:
        return "Сайт не отдал видео. Попробуйте ещё раз чуть позже."
    if "is not a valid url" in low:
        return "Это не похоже на ссылку на видео."
    msg = msg.replace("ERROR: ", "")
    # свои ошибки написаны по-русски, чужие английские остаются в журнале
    return msg[:350] if re.search("[а-яё]", msg, re.I) else "Не получилось скачать. Попробуйте ещё раз или пришлите другую ссылку."
