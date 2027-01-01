"""Обёртка над yt-dlp: получение информации и скачивание (целиком / отрезок / глава)."""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time

import yt_dlp
from yt_dlp.utils import download_range_func

import chunkfeed  # noqa: F401  (подменяет чтение ffmpeg с YouTube)
import sponsor
import ytmusic
import translate
from utils import safe_name

log = logging.getLogger("ytcut.dl")

COOKIES = os.getenv("YTDLP_COOKIES") or ""
PROXY = os.getenv("YTDLP_PROXY") or ""
# Точная (покадровая) обрезка требует перекодирования — на слабом сервере это очень медленно,
# поэтому только для коротких отрезков и с быстрым пресетом x264. Длиннее — копирование без
# перекодирования (начало выравнивается по ближайшему ключевому кадру, ±1–3 с).
PRECISE_CUT_MAX = float(os.getenv("PRECISE_CUT_MAX_SEC", "60"))
PRECISE_PRESET = os.getenv("PRECISE_CUT_PRESET", "superfast")
# Потолок качества в режиме «Авто» (вручную можно выбрать выше)
AUTO_MAX_HEIGHT = int(os.getenv("AUTO_MAX_HEIGHT", "720"))
AUDIO_BITRATE = 192  # kbps mp3

# --- YouTube: сетевой маршрут ---
# Список маршрутов через запятую, используются по порядку, если предыдущий получил отказ:
#   direct | v4 | v6 | warp (SOCKS WARP на 127.0.0.1:40000) | URL прокси (напр. socks5://127.0.0.1:41080)
YT_ROUTES = [r.strip() for r in os.getenv("YT_ROUTES", "direct").split(",") if r.strip()]
# Клиенты YouTube (player_client), пусто — по умолчанию yt-dlp
YT_CLIENTS = [c.strip() for c in os.getenv("YT_PLAYER_CLIENTS", "").split(",") if c.strip()]
# Доп. extractor-args для YouTube в формате «ie:key=v1,v2; ie2:key=v»
YT_EXTRA_ARGS = os.getenv("YT_EXTRACTOR_ARGS", "")
WARP_SOCKS = os.getenv("WARP_SOCKS", "socks5://127.0.0.1:40000")
YT_RE = re.compile(r"^https?://([a-z0-9-]+\.)*(youtube\.com|youtu\.be|youtube-nocookie\.com)/", re.I)

STD_HEIGHTS = [144, 240, 360, 480, 720, 1080, 1440, 2160]


class Cancelled(Exception):
    pass


def is_youtube(url: str) -> bool:
    return bool(YT_RE.match(url or ""))


def is_bot_block(e: BaseException) -> bool:
    t = str(e).lower()
    return "not a bot" in t or "sign in to confirm" in t or "http error 429" in t


def _route_opts(route: str) -> dict:
    if route in ("", "direct"):
        return {}
    if route == "v4":
        return {"source_address": "0.0.0.0"}
    if route == "v6":
        return {"source_address": "::"}
    if route == "warp":
        return {"proxy": WARP_SOCKS, "source_address": "0.0.0.0"}
    if route == "warp6":
        return {"proxy": WARP_SOCKS.replace("socks5://", "socks5h://")}
    return {"proxy": route}


def _extractor_args() -> dict:
    args: dict = {}
    if YT_CLIENTS:
        args["youtube"] = {"player_client": YT_CLIENTS}
    for chunk in filter(None, (c.strip() for c in YT_EXTRA_ARGS.split(";"))):
        ie, _, kv = chunk.partition(":")
        k, _, v = kv.partition("=")
        if ie and k:
            args.setdefault(ie.strip(), {})[k.strip()] = [x.strip() for x in v.split(",")]
    return args


# --- Российские сайты: свой список маршрутов, например прокси с российским IP ---
RU_ROUTES = [r.strip() for r in os.getenv("RU_ROUTES", "").split(",") if r.strip()]
RU_TLDS = ("ru", "su", "xn--p1ai", "рф")
RU_HOSTS = ("vk.com", "vk.me", "vk.cc", "userapi.com", "vkuser.net", "vk-cdn.net", "mycdn.me",
            "premier.one", "okko.tv", "more.tv", "ivi.tv", "kion.ru", "wink.ru", "start.ru",
            "yandex.net", "yastatic.net", "kinopoisk.ru", "dzen.ru")
GEO_HINTS = ("geo", "your country", "your region", "not available in", "unavailable in", "403", "451",
             "forbidden", "timed out", "connection reset", "unable to connect", "proxy", "регион", "стран")


def is_ru(url: str) -> bool:
    from urllib.parse import urlparse
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if host.rsplit(".", 1)[-1] in RU_TLDS:
        return True
    return any(host == h or host.endswith("." + h) for h in RU_HOSTS)


def is_unavailable(e: BaseException | None) -> bool:
    """Так YouTube отвечает и на видео, которого нет только в стране этого выхода."""
    return "this video is not available" in str(e).lower()


def should_try_next(e: BaseException, route: str) -> bool:
    """Пробовать следующий маршрут? Для YouTube — при проверке на бота; для остальных сайтов —
    при гео-блокировке/сетевых ошибках, а после неудачного российского выхода — всегда."""
    if is_bot_block(e) or is_unavailable(e):
        return True
    t = str(e).lower()
    if "private video" in t or "unsupported url" in t:
        return False
    if route in RU_ROUTES:
        return True
    return any(h in t for h in GEO_HINTS)


def routes_for(url: str, preferred: str | None = None) -> list[str]:
    if not is_youtube(url):
        rs = (RU_ROUTES + ["default"]) if is_ru(url) else (["default"] + RU_ROUTES)
        if preferred and preferred in rs:
            rs.remove(preferred)
            rs.insert(0, preferred)
        return list(dict.fromkeys(rs))
    rs = list(YT_ROUTES) or ["direct"]
    if preferred and preferred in rs:
        rs.remove(preferred)
        rs.insert(0, preferred)
    return list(dict.fromkeys(rs))


# --- WARP exit replacement right after a bot-check (sudo rule /etc/sudoers.d/ytcut-warp-fix) ---
WARP_RETRIES = int(os.getenv("WARP_RETRIES", "2"))
_warp_lock = threading.Lock()


def _warp_fix() -> bool:
    """Ask the watchdog to swap the WARP exit for one YouTube accepts. True if it succeeded."""
    import subprocess
    with _warp_lock:
        try:
            r = subprocess.run(["sudo", "-n", "/usr/local/sbin/warp-yt-watchdog", "fix"],
                               capture_output=True, text=True, timeout=200)
            log.info("warp fix rc=%s: %s", r.returncode, (r.stdout or r.stderr).strip().replace("\n", " | ")[:300])
            return r.returncode == 0
        except Exception as e:  # noqa: BLE001
            log.warning("warp fix failed: %s", e)
            return False


def _expand(routes: list[str]) -> list[str]:
    """warp gets extra attempts; each retry is preceded by a WARP exit fix."""
    out: list[str] = []
    for r in routes:
        out.append(r)
        if r == "warp":
            out += ["warp+fix"] * WARP_RETRIES
    return out


def _real(route: str) -> str:
    if route == "warp+fix":
        if not _warp_fix():
            raise _SkipRoute()
        return "warp"
    return route


class _SkipRoute(Exception):
    pass


def _base_opts(url: str = "", route: str = "default") -> dict:
    o = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "noprogress": True,
    }
    if COOKIES and os.path.exists(COOKIES):
        o["cookiefile"] = COOKIES
    if PROXY:
        o["proxy"] = PROXY
    if is_youtube(url):
        o.update(_route_opts(route))
    elif route not in ("", "default", "direct"):
        o.update(_route_opts(route))
        ea = _extractor_args()
        if ea:
            o["extractor_args"] = ea
    return o


# ---------------------------------------------------------------- info

_info_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _fsize(f: dict | None, dur: float | None) -> float | None:
    if not f:
        return None
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return float(s)
    tbr = f.get("tbr")
    if tbr and dur:
        return tbr * 1000 / 8 * dur
    return None


def _summarize(info: dict, url: str) -> dict:
    dur = info.get("duration")
    formats = info.get("formats") or []
    videos = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("height")]
    audios = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best_audio = max(
        audios,
        key=lambda f: (f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0),
        default=None,
    )
    a_size = _fsize(best_audio, dur) or 0

    heights = sorted({int(f["height"]) for f in videos if f["height"] <= 2160})
    if len(heights) > 6:
        std = [h for h in heights if h in STD_HEIGHTS]
        heights = std or heights[-6:]

    sizes: dict[int, float | None] = {}
    for h in heights:
        cand = [f for f in videos if f["height"] <= h]
        if not cand:
            continue
        avc = [f for f in cand if str(f.get("vcodec", "")).startswith("avc1")]
        pool = avc or cand
        v = max(pool, key=lambda f: (f["height"], f.get("tbr") or 0))
        vs = _fsize(v, dur)
        has_audio = v.get("acodec") not in (None, "none")
        sizes[h] = (vs + (0 if has_audio else a_size)) if vs else None

    chapters = [
        {"start": float(c.get("start_time") or 0), "end": float(c.get("end_time") or 0),
         "title": (c.get("title") or f"Глава {i + 1}").strip()}
        for i, c in enumerate(info.get("chapters") or [])
    ]
    extractor = info.get("extractor_key") or info.get("extractor") or ""
    thumb = info.get("thumbnail")
    if extractor.lower().startswith("youtube") and info.get("id"):
        thumb = f"https://i.ytimg.com/vi/{info['id']}/hqdefault.jpg"  # jpg — Telegram не любит webp
    info["thumbnail"] = thumb
    return {
        "id": info.get("id"),
        "url": info.get("webpage_url") or info.get("original_url") or url,
        "title": info.get("title") or "video",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": float(dur) if dur else None,
        "thumbnail": info.get("thumbnail"),
        "extractor": extractor,
        "is_youtube": extractor.lower().startswith("youtube"),
        "language": info.get("language"),
        "is_live": bool(info.get("is_live")),
        "chapters": chapters,
        "heights": heights,
        "sizes": {str(k): v for k, v in sizes.items()},
        "audio_size": (AUDIO_BITRATE * 1000 / 8 * dur) if dur else None,
        **_music_fields(info, url, extractor),
    }


# каждый запрос сведений — это ещё и JavaScript-движок, ~240 МБ: при наплыве остальные ждут.
# Скачивание занимает одно место, чтобы вместе с ffmpeg всё помещалось в память контейнера
INFO_PARALLEL = threading.BoundedSemaphore(int(os.getenv("INFO_PARALLEL", "2")))


def get_info(url: str, ttl: float = 900) -> dict:
    with _cache_lock:
        hit = _info_cache.get(url)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    with INFO_PARALLEL:
        return _get_info(url, ttl)


def _get_info(url: str, ttl: float) -> dict:
    now = time.time()
    with _cache_lock:
        hit = _info_cache.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    last_err: Exception | None = None
    for route in _expand(routes_for(url)):
        try:
            route = _real(route)
        except _SkipRoute:
            continue
        opts = _base_opts(url, route) | {"skip_download": True}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info.get("_type") == "playlist" or info.get("entries") is not None:
                entries = [e for e in (info.get("entries") or []) if e]
                if not entries:
                    raise yt_dlp.utils.DownloadError("Не нашёл видео по ссылке")
                info = entries[0]
                if not info.get("formats") and info.get("url"):
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(info["url"], download=False)
            break
        except yt_dlp.utils.DownloadError as e:
            last_err = last_err if is_unavailable(last_err) else e  # «недоступно» важнее проверки на бота: ждать нечего
            if not should_try_next(e, route):
                raise
            log.info("info %s: route %s failed (%s), next", url, route, str(e)[:80])
    else:
        raise last_err or RuntimeError("no route")
    summary = _summarize(info, url)
    summary["route"] = route
    summary["ads"] = sponsor.segments(summary)  # None — SponsorBlock не ответил
    summary["can_translate"] = translate.available(summary)
    summary["can_live"] = translate.live_available(summary)
    with _cache_lock:
        if len(_info_cache) > 300:
            for k, _ in sorted(_info_cache.items(), key=lambda kv: kv[1][0])[:100]:
                _info_cache.pop(k, None)
        _info_cache[url] = (now, summary)
        _info_cache[summary["url"]] = (now, summary)
    return summary


def get_info_track(url: str) -> dict:
    """Как get_info, но для ссылки YouTube Music вместо клипа по возможности берёт трек с обложкой."""
    proxies = [None if r == "direct" else r for r in routes_for(url) if r == "direct" or "://" in r]
    track, is_track, song = ytmusic.find_track(url, proxies)
    try:
        info = get_info(track)
    except yt_dlp.utils.DownloadError as e:
        if track == url:
            raise
        log.info("track %s failed (%s), back to the clip", track, str(e)[:80])
        info = get_info(url)
        if not song["same_sound"]:
            return info
        # трек в стране выхода не отдают: звук берём из клипа, обложку и подписи — из трека
        return info | {"is_track": True, "was_clip": True, "clip_sound": True, "cover_id": song["id"], "title": song["title"],
                       "track": song["title"], "artist": song["artist"], "uploader": song["artist"], "album": song["album"],
                       "thumbnail": f"https://i.ytimg.com/vi/{song['id']}/hqdefault.jpg"}
    if not is_track:
        return info
    return info | {"is_track": True, "was_clip": track != url} | ({"artist": song["artist"]} if song else {})


def estimate(summary: dict, mode: str, height: int | None, seconds: float | None) -> float | None:
    dur = summary.get("duration")
    if not dur:
        return None
    frac = min(1.0, (seconds or dur) / dur)
    if mode == "audio":
        return (summary.get("audio_size") or 0) * frac or None
    sizes = summary.get("sizes") or {}
    if not sizes:
        return None
    if height is None:
        height = max(int(h) for h in sizes)
    s = sizes.get(str(height))
    return s * frac if s else None


def pick_height(summary: dict, mode: str, seconds: float | None, limit: float, cap: int | None = None) -> int | None:
    """Максимальное качество (не выше cap/AUTO_MAX_HEIGHT), которое по оценке влезает в лимит."""
    cap = cap or AUTO_MAX_HEIGHT
    heights = [h for h in summary.get("heights") or [] if h <= cap] or summary.get("heights") or []
    if not heights:
        return None
    best = heights[0]
    for h in heights:
        est = estimate(summary, mode, h, seconds)
        if est is None or est <= limit * 0.92:
            best = h
    return best


# ---------------------------------------------------------------- download

def download(url: str, out_dir: str, mode: str, height: int | None,
             section: tuple[float, float] | None, name: str,
             progress: dict, cancel: threading.Event, route: str | None = None, fast: bool = False) -> str:
    last_err: Exception | None = None
    queue, repeated = _expand(routes_for(url, route)), set()
    while queue:
        r = queue.pop(0)
        try:
            r = _real(r)
        except _SkipRoute:
            continue
        try:
            with INFO_PARALLEL:
                return _download(url, out_dir, mode, height, section, name, progress, cancel, r, fast)
        except yt_dlp.utils.DownloadError as e:
            if cancel.is_set():
                raise Cancelled() from e
            last_err = last_err if is_unavailable(last_err) else e  # «недоступно» важнее проверки на бота: ждать нечего
            refused = is_youtube(url) and "ffmpeg exited with code 8" in str(e)  # YouTube не отдал файл по этой ссылке
            if not refused and not should_try_next(e, r) and "403" not in str(e):
                raise
            if refused and r not in repeated:  # свежая ссылка через тот же выход обычно проходит
                repeated.add(r)
                queue.insert(0, r)
            log.info("download %s: route %s failed (%s), next", url, r, str(e)[:80])
            for p in glob.glob(os.path.join(glob.escape(out_dir), "*")):
                try:
                    os.remove(p)
                except OSError:
                    pass
    raise last_err or RuntimeError("no route")


def kill_ffmpeg(out_dir: str) -> None:
    """Останавливает ffmpeg, который работает в папке этой задачи (сам он при отмене не прерывается)."""
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as f:
                args = f.read().split(b"\0")
            if os.path.basename(args[0]) == b"ffmpeg" and any(os.fsencode(out_dir + os.sep) in a for a in args):
                os.kill(int(p.split("/")[2]), signal.SIGKILL)
        except OSError:  # процесс уже завершился
            pass


def _download(url: str, out_dir: str, mode: str, height: int | None,
              section: tuple[float, float] | None, name: str,
              progress: dict, cancel: threading.Event, route: str, fast: bool = False) -> str:
    os.makedirs(out_dir, exist_ok=True)
    opts = _base_opts(url, route)
    fname = safe_name(name).replace("%", "%%")
    opts["outtmpl"] = os.path.join(out_dir, fname + ".%(ext)s")

    def hook(d: dict):
        if cancel.is_set():
            raise Cancelled()
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            progress.update(phase="download", hooked=bool(done), done=done, total=total,
                            speed=d.get("speed"), eta=d.get("eta"),
                            frag_i=d.get("fragment_index"), frag_n=d.get("fragment_count"))
        elif d.get("status") == "finished":
            progress.update(phase="processing", t_proc=time.time())

    def pp_hook(d: dict):
        if cancel.is_set():
            raise Cancelled()
        if d.get("status") == "started":
            progress.setdefault("t_proc", time.time())
            progress.update(phase="processing", pp=d.get("postprocessor"))

    opts["progress_hooks"] = [hook]
    opts["postprocessor_hooks"] = [pp_hook]

    if mode == "audio":
        # нет отдельной аудиодорожки (Rutube, VK…) — берём самое лёгкое видео со звуком:
        # точная обрезка перекодирует видео, и 1080p на этом сервере режется минутами
        opts["format"] = "ba[ext=m4a]/ba/wa*[vcodec!=none][height>=240]/w"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio", "preferredcodec": "mp3",
            "preferredquality": str(AUDIO_BITRATE),
        }]
    else:
        h = f"[height<={height}]" if height else ""
        opts["format"] = (f"bv*{h}[vcodec^=avc1]+ba[ext=m4a]/bv*{h}+ba/b{h}[ext=mp4]/b{h}"
                          f"/bv*+ba/b[ext=mp4]/b")
        opts["merge_output_format"] = "mp4"

    if section:
        start, end = section
        opts["download_ranges"] = download_range_func(None, [(start, end)])
        precise = not fast and (end - start) <= PRECISE_CUT_MAX
        # без force_keyframes yt-dlp режет через ffmpeg -c copy (быстро, мало памяти)
        opts["force_keyframes_at_cuts"] = precise
        if precise and mode != "audio":
            # по умолчанию ffmpeg взял бы x264 medium — на этом сервере слишком тяжело
            opts["external_downloader_args"] = {
                "ffmpeg_o": ["-preset", PRECISE_PRESET, "-crf", "23", "-threads", "2"]}

    progress.update(phase="start")
    stop = threading.Event()

    def watch():
        # ffmpeg (section cuts, some sites) reports no byte progress: follow the growing file instead
        t0 = None
        while not stop.wait(1.0):
            if progress.get("phase") not in ("start", "download") or progress.get("hooked"):
                continue
            try:
                b = sum(os.path.getsize(f) for f in glob.glob(os.path.join(glob.escape(out_dir), "*")) if os.path.isfile(f))
            except OSError:
                continue
            if b <= 0:
                continue
            t = time.time()
            if t0 is None:
                t0 = t - 1.0
            sp = b / (t - t0)  # average since the first bytes: steadier than per-second
            progress.update(phase="download", done=b, total=None, speed=sp if t - t0 >= 3 else None, eta=None)

    w = threading.Thread(target=watch, daemon=True)
    w.start()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    finally:
        stop.set()
    if cancel.is_set():
        raise Cancelled()

    files = [p for p in glob.glob(os.path.join(glob.escape(out_dir), "*"))
             if os.path.isfile(p) and not p.endswith((".part", ".ytdl", ".temp"))]
    if not files:
        raise RuntimeError("Файл не скачался")
    return max(files, key=os.path.getsize)


def glue(paths: list[str]) -> str:
    """Склеивает отрезки одного видео без перекодирования. Результат — на месте первого файла."""
    first = paths[0]
    base, ext = os.path.splitext(first)
    lst, tmp = base + ".ffconcat", base + ".glued" + ext
    with open(lst, "w", encoding="utf-8") as f:
        f.write("ffconcat version 1.0\n")
        for p in paths:
            f.write("file '" + os.path.abspath(p).replace("'", "'\\''") + "'\n")
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
           "-map", "0:v?", "-map", "0:a?", "-c", "copy"]
    if ext.lower() in (".mp4", ".m4a", ".mov"):
        cmd += ["-movflags", "+faststart"]
    r = subprocess.run(cmd + [tmp], capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg: " + (r.stderr or "").strip()[-300:])
    want, got = sum(_duration(p) or 0 for p in paths), _duration(tmp) or 0
    if abs(got - want) > 2 * len(paths):
        raise RuntimeError(f"неожиданная длительность после склейки: {got:.0f} вместо {want:.0f} с")
    os.replace(tmp, first)
    return first


def split_file(path: str, limit: int, out_dir: str) -> list[str]:
    """Режет файл без перекодирования (-c copy) на части не больше limit байт."""
    import math

    os.makedirs(out_dir, exist_ok=True)
    size = os.path.getsize(path)
    dur = _duration(path)
    if not dur:
        raise RuntimeError("Не удалось определить длительность файла")
    ext = os.path.splitext(path)[1] or ".mp4"
    base = safe_name(os.path.splitext(os.path.basename(path))[0], 80).replace("%", "")
    n = max(2, math.ceil(size / (limit * 0.85)))
    for _ in range(5):
        for p in glob.glob(os.path.join(glob.escape(out_dir), "*")):
            os.remove(p)
        seg = dur / n
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", path, "-map", "0:v?", "-map", "0:a?", "-c", "copy",
               "-f", "segment", "-segment_time", f"{seg:.3f}", "-reset_timestamps", "1"]
        if ext.lower() in (".mp4", ".m4a", ".mov"):
            cmd += ["-segment_format_options", "movflags=+faststart"]
        cmd.append(os.path.join(out_dir.replace("%", "%%"), f"{base} (part %02d){ext}"))
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg: " + (r.stderr or "").strip()[-300:])
        parts = sorted(glob.glob(os.path.join(glob.escape(out_dir), "*")))
        if not parts:
            raise RuntimeError("ffmpeg не создал части")
        biggest = max(os.path.getsize(p) for p in parts)
        if biggest <= limit:
            # нумерация с 1 для людей
            out = []
            for i, p in enumerate(parts, 1):
                q = os.path.join(out_dir, f"{base} (part {i} of {len(parts)}){ext}")
                os.replace(p, q)
                out.append(q)
            return out
        n = math.ceil(n * biggest / (limit * 0.85)) + 1
    raise RuntimeError("Не удалось разрезать файл на части нужного размера")


def _duration(path: str) -> float | None:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", path],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out) if out else None
    except (ValueError, subprocess.SubprocessError):
        return None


def probe(path: str) -> dict:
    """Ширина/высота/длительность через ffprobe (для корректной отправки в Telegram)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration", "-of", "json", path],
            capture_output=True, text=True, timeout=30,
        ).stdout
        data = json.loads(out or "{}")
        st = (data.get("streams") or [{}])[0]
        dur = float((data.get("format") or {}).get("duration") or 0)
        return {"width": st.get("width"), "height": st.get("height"), "duration": int(dur) or None}
    except Exception:
        return {}



# ---------------------------------------------------------------- music: cover + tags

def _music_fields(info: dict, url: str, extractor: str) -> dict:
    """Track/artist/album from YouTube Music metadata; is_music -> caption with a YouTube Music link."""
    yt = extractor.lower().startswith("youtube")
    track = (info.get("track") or "").strip()
    artist = (info.get("artist") or ", ".join(info.get("artists") or []) or info.get("creator") or "").strip()
    if yt and info.get("album") and info.get("artists"):  # дальше в списке авторы текста и музыки
        artist = info["artists"][0].strip()
    is_music = yt and bool(info.get("id")) and (bool(track and artist) or "music.youtube.com" in (url or ""))
    return {
        "track": track, "artist": artist,
        "album": (info.get("album") or "").strip(),
        "release_year": info.get("release_year") or (str(info.get("release_date") or "")[:4] or None),
        "is_music": is_music,
        "music_url": f"https://music.youtube.com/watch?v={info['id']}" if is_music else "",
    }


def _fetch(url: str, path: str) -> bool:
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r, open(path, "wb") as f:
            f.write(r.read())
        return os.path.getsize(path) > 2000
    except Exception:  # noqa: BLE001
        return False


def _cover(info: dict, out_dir: str) -> tuple[str | None, str | None]:
    """(cover 600x600 for ID3, thumb 320x320 for Telegram). YouTube Music art sits as a centred square
    in the 16:9 preview, so a centre square crop gives the album cover."""
    import subprocess
    src = os.path.join(out_dir, "_cover_src.jpg")
    vid = info.get("cover_id") or info.get("id")
    urls = ([f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg", f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"]
            if info.get("is_youtube") and vid else [])
    if info.get("thumbnail"):
        urls.append(info["thumbnail"])
    if not any(_fetch(u, src) for u in urls):
        return None, None
    out = []
    for size, q in ((600, 3), (320, 6)):
        dst = os.path.join(out_dir, f"_cover_{size}.jpg")
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf",
                            f"crop='min(iw,ih)':'min(iw,ih)',scale={size}:{size}", "-frames:v", "1",
                            "-q:v", str(q), dst], capture_output=True, timeout=60)
        out.append(dst if r.returncode == 0 and os.path.exists(dst) else None)
    t = out[1]
    if t and os.path.getsize(t) > 190_000:  # Telegram thumbnail limit 200 KB
        t = None
    return out[0], t


def prepare_audio(path: str, info: dict, label: str = "") -> tuple[str | None, str, str | None]:
    """Embed cover + tags into the mp3. Returns (telegram thumb, title, performer)."""
    base_title = os.path.splitext(os.path.basename(path))[0]
    music = bool(info.get("is_music"))
    title = (info.get("track") or info.get("title") or base_title) if music else base_title
    if music and label:
        title = f"{title} [{label}]"
    performer = (info.get("artist") or info.get("uploader")) if music else (info.get("uploader") or None)
    cover, thumb = None, None
    try:
        cover, thumb = _cover(info, os.path.dirname(path))
    except Exception as e:  # noqa: BLE001
        log.warning("cover failed: %s", e)
    if path.lower().endswith(".mp3"):
        try:
            from mutagen.id3 import ID3, APIC, TALB, TDRC, TIT2, TPE1, ID3NoHeaderError
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("APIC")
            tags["TIT2"] = TIT2(encoding=3, text=title[:200])
            if performer:
                tags["TPE1"] = TPE1(encoding=3, text=performer[:200])
            if music and info.get("album"):
                tags["TALB"] = TALB(encoding=3, text=info["album"][:200])
            if music and info.get("release_year"):
                tags["TDRC"] = TDRC(encoding=3, text=str(info["release_year"]))
            if cover:
                tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=open(cover, "rb").read()))
            tags.save(path, v2_version=3)
        except Exception as e:  # noqa: BLE001
            log.warning("id3 tagging failed: %s", e)
    return thumb, title[:64], (performer or None)
