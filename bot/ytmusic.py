"""YouTube Music: вместо клипа — сам трек с обложкой (на сайте это переключатель «Песня / Видео»).

Пару к клипу YouTube без входа не отдаёт, поэтому трек ищется среди песен и берётся, только если
совпали название, исполнитель и примерно длина. Любая ошибка — остаёмся на исходной ссылке."""
from __future__ import annotations

import json
import logging
import re
import unicodedata
import urllib.request
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("ytcut.music")
API = "https://music.youtube.com/youtubei/v1/"
SONGS = "EgWKAQIIAWoMEA4QChADEAQQCRAF"  # фильтр поиска «Песни»
# другая запись той же песни: если пометка есть только у одного из двух, это не пара
VERSION = {"live", "remix", "cover", "acoustic", "instrumental", "karaoke", "unplugged", "demo", "nightcore", "slowed", "sped",
           "концерт", "концерте", "ремикс", "кавер", "акустика", "акустический", "караоке", "минус", "инструментал"}


def video_id(url: str) -> str | None:
    u = urlparse(url or "")
    v = parse_qs(u.query).get("v", [""])[0]
    return v if (u.hostname or "").lower() == "music.youtube.com" and re.fullmatch(r"[\w-]{11}", v) else None


def words(s: str) -> list[str]:
    s = unicodedata.normalize("NFKD", (s or "").lower().replace("ё", "е").replace("й", "и"))
    return re.findall(r"\w+", "".join(c for c in s if not unicodedata.combining(c)).replace("'", "").replace("’", ""))


def inside(part: list[str], whole: list[str]) -> bool:
    return bool(part) and any(whole[i:i + len(part)] == part for i in range(len(whole) - len(part) + 1))


def secs(s: str | None) -> int:
    return sum(int(x) * 60 ** i for i, x in enumerate(reversed(s.split(":")))) if s and re.fullmatch(r"[\d:]*\d", s) else 0


def _text(x: dict | None) -> str:
    return "".join(r.get("text", "") for r in (x or {}).get("runs", []))


def _find(x, key: str):
    if isinstance(x, dict):
        if key in x:
            yield x[key]
            return
        x = list(x.values())
    for v in x if isinstance(x, list) else ():
        yield from _find(v, key)


def matches(clip: dict, song: dict) -> bool:
    ct, st = words(clip["title"]), words(song["title"])
    if not any(inside(words(a), words(clip["title"] + " " + clip["by"])) for a in song["artists"]):
        return False
    if VERSION & set(ct) != VERSION & set(st):
        return False
    gap = abs(clip["len"] - song["len"])
    return bool(clip["len"] and song["len"]) and (ct == st and gap <= 90 or inside(st, ct) and gap <= 20)


def _post(path: str, body: dict, proxy: str | None) -> dict:
    body |= {"context": {"client": {"clientName": "WEB_REMIX", "clientVersion": "1.20261214.01.00", "hl": "ru"}}}
    req = urllib.request.Request(API + path + "?prettyPrint=false", json.dumps(body).encode(), {
        "Content-Type": "application/json", "Origin": "https://music.youtube.com", "User-Agent": "Mozilla/5.0"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy} if proxy else {}))
    return json.load(opener.open(req, timeout=8))


def parse_clip(r: dict) -> dict | None:
    p = next(_find(r, "playlistPanelVideoRenderer"), None)
    if not p:
        return None
    return {"title": _text(p.get("title")), "by": _text(p.get("longBylineText")).split("•")[0], "len": secs(_text(p.get("lengthText"))),
            "track": next(_find(p, "musicVideoType"), "") == "MUSIC_VIDEO_TYPE_ATV"}


def parse_songs(r: dict) -> list[dict]:
    out = []
    for i in _find(r, "musicResponsiveListItemRenderer"):
        cols = [_text(next(_find(c, "text"), None)) for c in i.get("flexColumns", [])]
        vid = (i.get("playlistItemData") or {}).get("videoId")
        if vid and len(cols) > 1:
            by = [x.strip() for x in cols[1].split("•")]
            out.append({"id": vid, "title": cols[0], "artists": re.split(r",\s*|\s+и\s+|\s*&\s*", by[0]) + [by[0]], "len": secs(by[-1])})
    return out


def find_track(url: str, proxies: list) -> tuple[str, bool]:
    """(ссылка, это трек). Ссылка меняется, только если вместо клипа нашёлся трек."""
    vid = video_id(url)
    if not vid:
        return url, False
    for proxy in proxies:
        try:
            clip = parse_clip(_post("next", {"videoId": vid}, proxy))
            if not clip or clip["track"]:
                return url, bool(clip)
            songs = parse_songs(_post("search", {"query": f"{clip['by']} {clip['title']}"[:200], "params": SONGS}, proxy))
            hit = next((s for s in songs[:8] if matches(clip, s)), None)
            log.info("clip %s -> track %s", vid, hit and hit["id"])
            return (f"https://music.youtube.com/watch?v={hit['id']}", True) if hit else (url, False)
        except Exception as e:  # noqa: BLE001
            log.info("track for %s via %s: %s", vid, proxy, str(e)[:80])
    return url, False


if __name__ == "__main__":  # проверка правил без сети
    def c(t, by, n): return {"title": t, "by": by, "len": secs(n)}
    def s(t, by, n): return {"title": t, "artists": [by], "len": secs(n)}
    long = c('Petlia Pristrastiya "Cvetok" / Петля Пристрастия "Цветок" (Official video)', "Петля Пристрастия", "5:27")
    assert matches(long, s("Цветок", "Петля Пристрастия", "5:26")) and not matches(long, s("Сатурн", "Петля Пристрастия", "5:26"))
    assert not matches(long, s("Цветок", "Петля Пристрастия", "3:10")) and not matches(long, s("Цветок", "Другая группа", "5:26"))
    assert matches(c("Shape of You", "Ed Sheeran", "4:24"), s("Shape of You", "Ed Sheeran", "3:54"))
    assert not matches(c("Shape of You (Live)", "Ed Sheeran", "3:54"), s("Shape of You", "Ed Sheeran", "3:54"))
    assert not matches(c("Shape of You", "Ed Sheeran", "3:54"), s("Shape of You (Remix)", "Ed Sheeran", "3:54"))
    assert video_id("https://music.youtube.com/watch?v=oXVQgHww8Q4&si=1") == "oXVQgHww8Q4" and not video_id("https://www.youtube.com/watch?v=oXVQgHww8Q4")
    assert secs("1:02:03") == 3723 and secs("") == 0 and secs(None) == 0 and not inside([], ["a"])
    print("ok")
