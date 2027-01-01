"""Telegram-бот: скачивание видео по ссылке целиком, отрезком или по главам (чат + Mini App)."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (BotCommand, CallbackQuery, Chat, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, MenuButtonWebApp, Message, User, WebAppInfo)
from urllib.parse import quote

import alerts
import downloader as dl
import sponsor
import translate
from utils import (find_url, find_urls, fmt_size, fmt_time, parse_ranges, plural, short_error, youtube_start)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ytcut")

# ---------------------------------------------------------------- config
TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")
WEB_HOST = os.getenv("WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.getenv("WEB_PORT", "8090"))
API_SERVER = os.getenv("TG_API_SERVER", "")  # локальный telegram-bot-api => лимит 2 ГБ
WORK_DIR = os.getenv("WORK_DIR", "/tmp/ytcut")
MAX_PARALLEL = int(os.getenv("MAX_PARALLEL", "1"))
MAX_QUEUE_PER_USER = int(os.getenv("MAX_QUEUE_PER_USER", "5"))
# YouTube просит подтвердить, что это не бот: через сколько минут пробовать снова (10, 30 и 60 минут от отказа)
RETRY_WAIT = (10, 20, 30)
MAX_WAITING = 10  # отложенных видео на человека
MAX_LINKS = int(os.getenv("MAX_LINKS", "10"))  # ссылок в одном сообщении
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x}
LIMIT_MB = 2000 if API_SERVER else 50
LIMIT = LIMIT_MB * 1024 * 1024 - 512 * 1024  # небольшой запас до лимита Telegram
# Файлы больше лимита: ссылка с нашего сервера и/или отправка частями
PUBLIC_URL = (os.getenv("PUBLIC_URL") or WEBAPP_URL).rstrip("/")
SHARE_DIR = os.getenv("SHARE_DIR", "/home/ubuntu/ytcut/share")
LINK_TTL_H = float(os.getenv("LINK_TTL_HOURS", "24"))
MAX_DOWNLOAD = int(os.getenv("MAX_DOWNLOAD_MB", "4096")) * 1024 * 1024
MIN_FREE_DISK = int(os.getenv("MIN_FREE_DISK_MB", "3072")) * 1024 * 1024

session = AiohttpSession(api=TelegramAPIServer.from_base(API_SERVER, is_local=True)) if API_SERVER else AiohttpSession()
bot = Bot(TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)
SEM = asyncio.Semaphore(MAX_PARALLEL)


def allowed(uid: int) -> bool:
    return not ALLOWED or uid in ALLOWED


def esc(s) -> str:
    return html.escape(str(s or ""))


# ---------------------------------------------------------------- state

@dataclass
class Req:
    id: str
    user_id: int
    info: dict
    mode: str = "video"
    height: int | None = None  # None = авто (лучшее, что влезет в лимит Telegram)
    selected: set[int] = field(default_factory=set)
    translated: str = ""  # русская озвучка поверх оригинала: usual | live (живые голоса)


@dataclass
class Job:
    id: str
    user_id: int
    chat_id: int
    info: dict
    mode: str
    height: int | None
    sections: list  # [(start, end, label)] или [None] = целиком
    no_ads: bool = False  # вырезать рекламу по SponsorBlock
    translated: str = ""  # русская озвучка поверх оригинала: usual | live (живые голоса)
    glue: bool = False  # склеить отрезки в один файл
    attempt: int = 0  # сколько раз уже откладывали
    cancel: threading.Event = field(default_factory=threading.Event)


REQS: dict[str, Req] = {}
JOBS: dict[str, Job] = {}
AWAIT_RANGE: dict[int, str] = {}  # user_id -> req_id
BATCHES: dict[str, dict] = {}  # несколько ссылок в одном сообщении
WAITING: dict[str, dict] = {}  # отложенные из-за проверки YouTube, копия в WAITING_FILE
WAITING_FILE = os.path.join(WORK_DIR, "waiting.json")
SPLITTING: set[str] = set()  # токены файлов, которые сейчас режутся


def new_id() -> str:
    return secrets.token_urlsafe(6)


def store_req(r: Req):
    if len(REQS) > 3000:
        for k in list(REQS)[:1000]:
            REQS.pop(k, None)
    REQS[r.id] = r


def user_jobs(uid: int) -> int:
    return sum(1 for j in JOBS.values() if j.user_id == uid)


# ---------------------------------------------------------------- jobs

def _bar(pct: float) -> str:
    n = int(pct / 10 + 1e-9)
    return "█" * n + "░" * (10 - n)


def progress_text(job: Job, prog: dict, label: str, idx: int, n: int) -> str:
    head = f"<b>{esc(job.info['title'][:80])}</b>"
    if label:
        head += f"\n✂️ {esc(label)}"
    if n > 1:
        head += f"\n📦 {'Отрезок' if job.glue else 'Файл'} {idx + 1} из {n}"
    ph = prog.get("phase")
    now = time.time()
    if ph == "download":
        done = prog.get("done") or 0
        total, approx = prog.get("total"), False
        fi, fn = prog.get("frag_i"), prog.get("frag_n")
        pct = None
        if total:
            pct = done * 100 / total
        elif fn and fi:
            pct = fi * 100 / fn
        elif prog.get("est"):
            total, approx = prog["est"], True
            pct = done * 100 / total
        if pct is not None:
            pct = max(0.0, min(99.0 if approx else 100.0, pct))
            line = f"⬇️ Скачиваю {_bar(pct)} {'≈' if approx else ''}{pct:.0f}%"
            line += f"\n{fmt_size(done)}" + (f" из {'~' if approx else ''}{fmt_size(total)}" if total else "")
        else:
            line = f"⬇️ Скачиваю… {fmt_size(done)}"
        sp = prog.get("speed")
        if sp:
            line += f" · {fmt_size(sp)}/с"
            eta = prog.get("eta")
            if not eta and total and total > done:
                eta = (total - done) / sp
            if eta and 0 < eta < 4 * 3600:
                line += f"\n⏳ Осталось ~{fmt_time(eta)}"
    elif ph == "processing":
        el = now - (prog.get("t_proc") or now)
        line = f"⚙️ Обрабатываю… {fmt_time(el)}"
        if prog.get("pp") == "FFmpegExtractAudio":
            line = f"🎵 Сохраняю в MP3… {fmt_time(el)}"
    elif ph == "translate":
        line = f"🗣 Жду перевод от Яндекса… {fmt_time(now - prog['t_tr'])}"
    elif ph == "mix":
        line = "🗣 Накладываю перевод…"
    elif ph == "ads":
        line = "🚫 Вырезаю рекламу…"
    elif ph == "upload":
        el = now - (prog.get("t_up") or now)
        line = "📤 Отправляю в Telegram"
        if prog.get("size"):
            line += f" ({fmt_size(prog['size'])})"
        line += f"… {fmt_time(el)}"
    else:
        line = "⬇️ Начинаю скачивание…"
    return f"{head}\n\n{line}"


def cancel_kb(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"x:{job_id}")]])


async def safe_edit(msg: Message, text: str, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except TelegramBadRequest:
        pass


async def progress_loop(status: Message, job: Job, prog: dict, label: str, idx: int, n: int):
    last = ""
    while True:
        txt = progress_text(job, prog, label, idx, n)
        if txt != last:
            await safe_edit(status, txt, cancel_kb(job.id))
            last = txt
        await asyncio.sleep(3)


def make_caption(info: dict, label: str = "", rng: tuple | None = None, extra: str = "") -> str:
    """HTML-подпись гарантированно короче лимита Telegram (1024)."""
    if info.get("is_music"):
        who = info.get("artist") or info.get("uploader") or ""
        what = info.get("track") or info["title"]
        cap = f"🎵 <b>{esc((who + ' — ' if who else '') + what)[:150]}</b>"
        if info.get("album"):
            yr = f" ({info['release_year']})" if info.get("release_year") else ""
            cap += f"\n💿 {esc(info['album'][:120])}{yr}"
    else:
        cap = f"🎬 <b>{esc(info['title'][:150])}</b>"
    if label:
        cap += f"\n✂️ {esc(label[:150])}"
    if rng:
        cap += f"\n⏱ {fmt_time(rng[0])} – {fmt_time(rng[1])}"
    if extra:
        cap += f"\n{extra}"
    url = info.get("music_url") or info.get("url") or ""
    if len(url) <= 300:
        cap += f"\n🔗 {esc(url)}"
    return cap


async def send_file(chat_id: int, mode: str, path: str, caption: str, performer: str | None = None,
                    info: dict | None = None, label: str = "", cancel: threading.Event | None = None) -> Message:
    meta = await asyncio.to_thread(dl.probe, path)
    if mode == "audio":
        title = os.path.splitext(os.path.basename(path))[0][:64]
        thumb = None
        if info:
            thumb, title, performer = await asyncio.to_thread(dl.prepare_audio, path, info, label)
        if cancel and cancel.is_set():
            raise dl.Cancelled()
        return await bot.send_audio(chat_id, FSInputFile(path), caption=caption,
                                    title=title, performer=performer or None, duration=meta.get("duration"),
                                    thumbnail=FSInputFile(thumb) if thumb else None,
                                    request_timeout=1800)
    if cancel and cancel.is_set():
        raise dl.Cancelled()
    try:
        return await bot.send_video(chat_id, FSInputFile(path), caption=caption, supports_streaming=True,
                                    width=meta.get("width"), height=meta.get("height"),
                                    duration=meta.get("duration"), request_timeout=1800)
    except TelegramEntityTooLarge:
        raise
    except TelegramBadRequest:
        if cancel and cancel.is_set():
            raise dl.Cancelled()
        return await bot.send_document(chat_id, FSInputFile(path), caption=caption, request_timeout=1800)


DROPPING: set[asyncio.Task] = set()  # держит ссылки, иначе задачи может убрать сборщик мусора


async def drop_sent(sending: asyncio.Task):
    """Удаляет из чата файл, который дошёл уже после отмены."""
    try:
        msg = await sending
    except Exception:  # noqa: BLE001 — не отправился, удалять нечего
        return
    try:
        await msg.delete()
    except Exception:  # noqa: BLE001
        log.exception("cancelled file not deleted: chat %s", msg.chat.id)


async def send_or_cancel(job: Job, sending: asyncio.Task):
    """Ждёт отправку. При отмене освобождает очередь сразу: начатую загрузку сервер Bot API прервать не умеет."""
    while not sending.done():
        await asyncio.wait([sending], timeout=0.5)
        if job.cancel.is_set() and not sending.done():
            t = asyncio.create_task(drop_sent(sending))
            DROPPING.add(t)
            t.add_done_callback(DROPPING.discard)
            raise dl.Cancelled()
    await sending


async def remove_ads(job: Job, path: str, rng: tuple | None, prog: dict) -> str:
    """Вырезает рекламу из готового файла. Возвращает строку для подписи; при сбое файл остаётся целым."""
    segs = await asyncio.to_thread(sponsor.segments, job.info)
    if segs is None:
        return "⚠️ Не удалось узнать, где реклама, поэтому она осталась"
    ads = sponsor.within(segs, rng)
    if not ads:
        return "🚫 Рекламу здесь никто не отметил, вырезать нечего"
    prog.update(phase="ads")
    try:
        cut = await asyncio.to_thread(sponsor.cut, path, ads, rng)
    except Exception:  # noqa: BLE001
        if not job.cancel.is_set():
            log.exception("sponsor cut failed: job %s", job.id)
        return "⚠️ Не удалось вырезать рекламу"
    if cut < 1:
        return "🚫 Весь отрезок отмечен как реклама, оставил как есть"
    return f"🚫 Вырезал рекламу: {fmt_time(cut)}"


async def add_voice(job: Job, voice: asyncio.Task, path: str, rng: tuple | None, prog: dict) -> str:
    """Дожидается озвучки и накладывает её. Возвращает строку для подписи; при сбое файл остаётся с оригиналом."""
    prog.update(phase="translate", t_tr=time.time())
    try:
        voice_path, live = await voice
        prog.update(phase="mix")
        await asyncio.to_thread(translate.mix, path, voice_path, rng)
    except Exception as e:  # noqa: BLE001
        if not job.cancel.is_set():
            log.exception("translate failed: job %s", job.id)
        why = "" if "ffmpeg" in str(e) else f" ({esc(short_error(e))})"
        return f"⚠️ Без перевода{why}"
    kind = "живой голос" if live else "обычный голос (живой для этого ролика недоступен)" if job.translated == "live" else ""
    return "🗣 Русская озвучка: Яндекс" + (f", {kind}" if kind else "")


# ---------------------------------------------------------------- большие файлы

def share_dir(token: str) -> str:
    return os.path.join(SHARE_DIR, token)


def load_share(token: str) -> tuple[dict | None, str | None]:
    d = share_dir(token)
    try:
        with open(os.path.join(d, ".meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        files = [x for x in os.listdir(d) if not x.startswith(".")]
    except (OSError, ValueError):
        return None, None
    return (meta, os.path.join(d, files[0])) if files else (None, None)


async def offer_big(chat_id: int, user_id: int, mode: str, path: str, caption: str, performer: str | None):
    """Файл больше лимита: кладём в раздачу, даём ссылку и кнопку «частями»."""
    token = secrets.token_urlsafe(12)
    d = share_dir(token)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, os.path.basename(path))
    await asyncio.to_thread(shutil.move, path, dst)
    size = os.path.getsize(dst)
    with open(os.path.join(d, ".meta.json"), "w", encoding="utf-8") as f:
        json.dump({"user_id": user_id, "chat_id": chat_id, "mode": mode, "caption": caption,
                   "performer": performer, "created": time.time()}, f, ensure_ascii=False)
    rows = []
    if PUBLIC_URL:
        rows.append([InlineKeyboardButton(text=f"🔗 Скачать файл ({fmt_size(size)})", url=f"{PUBLIC_URL}/f/{token}")])
    parts = max(2, math.ceil(size / (LIMIT * 0.85)))
    rows.append([InlineKeyboardButton(text=f"✂️ Прислать сюда частями (~{parts} шт.)", callback_data=f"sp:{token}")])
    text = f"{caption}\n\n📦 Файл {fmt_size(size)}: Telegram не даёт ботам отправлять больше {fmt_size(LIMIT_MB * 1024 * 1024)}."
    if PUBLIC_URL:
        text += f"\nСкачайте по ссылке (действует {LINK_TTL_H:g} ч) или получите частями."
    await bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                           disable_web_page_preview=True)


async def run_split(token: str, meta: dict, path: str):
    chat_id = meta["chat_id"]
    out = os.path.join(WORK_DIR, f"split_{token}")
    # в JOBS — чтобы работали кнопка «Отмена» и /cancel
    job = Job(new_id(), meta["user_id"], chat_id, {}, meta.get("mode", "video"), None, [])
    JOBS[job.id] = job
    status = None
    sent = 0
    try:
        status = await bot.send_message(chat_id, "✂️ Режу файл на части…", reply_markup=cancel_kb(job.id))
        async with SEM:
            if job.cancel.is_set():
                raise dl.Cancelled()
            cutting = asyncio.create_task(asyncio.to_thread(dl.split_file, path, LIMIT, out))
            while not cutting.done():
                await asyncio.wait([cutting], timeout=0.5)
                if job.cancel.is_set():
                    dl.kill_ffmpeg(out)
            parts = await cutting
            n = len(parts)
            for i, p in enumerate(parts, 1):
                if job.cancel.is_set():
                    raise dl.Cancelled()
                await safe_edit(status, f"📤 Отправляю часть {i} из {n}…", cancel_kb(job.id))
                await send_or_cancel(job, asyncio.create_task(
                    send_file(chat_id, job.mode, p, f"📦 <b>Часть {i} из {n}</b>\n" + meta.get("caption", ""),
                              meta.get("performer"), cancel=job.cancel)))
                sent += 1
        try:
            await status.delete()
        except TelegramBadRequest:
            pass
    except Exception as e:  # noqa: BLE001
        if job.cancel.is_set():
            text = f"❌ Отменено. Успел отправить: {plural(sent, 'часть', 'части', 'частей')}"
        else:
            log.exception("split %s failed", token)
            text = f"❌ Не удалось отправить частями: {esc(short_error(e))}"
        if status:
            await safe_edit(status, text)
    finally:
        shutil.rmtree(out, ignore_errors=True)
        SPLITTING.discard(token)
        JOBS.pop(job.id, None)


async def share_janitor():
    """Удаляет просроченные файлы раздачи и следит за свободным местом."""
    while True:
        try:
            os.makedirs(SHARE_DIR, exist_ok=True)
            now = time.time()
            dirs = []
            for t in os.listdir(SHARE_DIR):
                d = share_dir(t)
                if not os.path.isdir(d) or t in SPLITTING:
                    continue
                age = now - os.path.getmtime(d)
                if age > LINK_TTL_H * 3600:
                    shutil.rmtree(d, ignore_errors=True)
                else:
                    dirs.append((age, d))
            for _, d in sorted(dirs, reverse=True):  # самые старые первыми
                if shutil.disk_usage(SHARE_DIR).free >= MIN_FREE_DISK:
                    break
                shutil.rmtree(d, ignore_errors=True)
        except Exception:  # noqa: BLE001
            log.exception("janitor")
        await asyncio.sleep(1800)


async def stop_on_cancel(job: Job, folder: str):
    """После отмены останавливает ffmpeg в папке отрезка: скачивание, перевод, вырезание рекламы."""
    while True:
        await asyncio.sleep(1)
        if job.cancel.is_set():
            await asyncio.to_thread(dl.kill_ffmpeg, folder)


def save_waiting():
    tmp = WAITING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(WAITING, f, ensure_ascii=False)
    os.replace(tmp, WAITING_FILE)


def load_waiting():
    try:
        with open(WAITING_FILE, encoding="utf-8") as f:
            WAITING.update(json.load(f))
    except FileNotFoundError:
        pass
    except ValueError:
        log.exception("waiting.json")


async def put_off(e: BaseException, status: Message, user_id: int, attempt: int, title: str, what: dict) -> bool:
    """YouTube не пускает: отложить и попробовать позже. False — откладывать нечего или попытки кончились."""
    if "not a bot" in str(e):
        alerts.alert("yt", "⚠️ ClipCut: YouTube просит подтвердить «не бот» через все выходы. Видео ставлю в очередь и пробую "
                           "ещё три раза за час. Снова напишу, когда заработает или через 6 часов.")
    if (not dl.is_bot_block(e) or attempt >= len(RETRY_WAIT)
            or sum(w["user_id"] == user_id for w in WAITING.values()) >= MAX_WAITING):
        return False
    wid = new_id()
    WAITING[wid] = {"user_id": user_id, "chat_id": status.chat.id, "msg_id": status.message_id,
                    "at": time.time() + RETRY_WAIT[attempt] * 60, "attempt": attempt + 1, **what}
    save_waiting()
    site = "YouTube" if "not a bot" in str(e) or "youtube" in str(e).lower() else "Сайт"
    log.info("put off %s: try %s in %s min", wid, attempt + 1, RETRY_WAIT[attempt])
    await safe_edit(status, f"<b>{esc(title[:80])}</b>\n\n🕒 {site} пока не пускает бота. Попробую снова через "
                            f"{RETRY_WAIT[attempt]} минут, ничего нажимать не нужно.\n"
                            f"Попытка {attempt + 1} из {len(RETRY_WAIT)}.", cancel_kb(wid))
    return True


def dump_msg(m: Message) -> dict:
    """Сообщение со ссылкой для WAITING: при повторе оно обрабатывается заново."""
    return {"message": m.model_dump(mode="json", exclude_none=True, include={
        "message_id", "date", "chat", "from_user", "text", "entities"})}


async def put_off_web(user: dict, url: str, e: BaseException) -> bool:
    """Отказ в Mini App: карточка видео придёт в чат, когда YouTube пустит."""
    uid = int(user["id"])
    if not dl.is_bot_block(e):
        return False
    if any(w["user_id"] == uid and w.get("message", {}).get("text") == url for w in WAITING.values()):
        return True  # повторное нажатие
    m = Message(message_id=0, date=int(time.time()), chat=Chat(id=uid, type="private"), text=url,
                from_user=User(id=uid, is_bot=False, first_name=user.get("first_name") or "-"))
    try:
        status = await bot.send_message(uid, "🕒", disable_web_page_preview=True)
    except (TelegramBadRequest, TelegramForbiddenError):  # чат с ботом не открыт
        return False
    if await put_off(e, status, uid, 0, url, dump_msg(m)):
        return True
    await status.delete()
    return False


async def retry_one(w: dict):
    try:
        await bot.delete_message(w["chat_id"], w["msg_id"])
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    if "job" in w:
        job = Job(new_id(), w["user_id"], w["chat_id"], attempt=w["attempt"], **w["job"])
        JOBS[job.id] = job
        await run_job(job)
    else:
        await on_text(Message.model_validate(w["message"]).as_(bot), attempt=w["attempt"])


async def retry_loop():
    while True:
        try:
            for wid in [k for k, w in WAITING.items() if w["at"] <= time.time()]:
                w = WAITING.pop(wid)
                save_waiting()
                asyncio.create_task(retry_one(w))
        except Exception:  # noqa: BLE001
            log.exception("retry")
        await asyncio.sleep(15)


async def run_job(job: Job):
    title = job.info["title"]
    try:
        status = await bot.send_message(
            job.chat_id,
            f"<b>{esc(title[:80])}</b>\n\n⏳ В очереди…" if SEM.locked() else f"<b>{esc(title[:80])}</b>\n\n⬇️ Начинаю…",
            reply_markup=cancel_kb(job.id), disable_web_page_preview=True,
            disable_notification=job.attempt > 0)
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        log.warning("cannot message %s: %s", job.chat_id, e)
        JOBS.pop(job.id, None)
        return
    n = len(job.sections)
    total = sum(s[1] - s[0] for s in job.sections) if job.glue else None
    parts, glued_notes = [], []
    sent = 0
    performer = job.info.get("uploader") or None
    voice, voice_dir = None, os.path.join(WORK_DIR, f"{job.id}_ru")
    try:
        async with SEM:
            if job.translated:  # готовится, пока скачивается видео; одна на все отрезки
                voice = asyncio.create_task(asyncio.to_thread(translate.voice, job.info, voice_dir, job.cancel,
                                                              job.translated == "live"))
            for i, sec in enumerate(job.sections):
                if job.cancel.is_set():
                    raise dl.Cancelled()
                tmp = os.path.join(WORK_DIR, f"{job.id}_{i}")
                if sec:
                    start, end, label = sec
                    name = f"{title} [{label}]" if label else f"{title} [{fmt_time(start)}-{fmt_time(end)}]"
                    rng = (start, end)
                else:
                    label, name, rng = "", title, None
                if job.glue:
                    name = title
                height = job.height
                if job.mode == "video" and height is None:  # авто: лучшее, что влезет в лимит
                    height = dl.pick_height(job.info, "video", total or ((rng[1] - rng[0]) if rng else None), LIMIT)
                try:
                    est = dl.estimate(job.info, job.mode, height, (rng[1] - rng[0]) if rng else None)
                except Exception:  # noqa: BLE001
                    est = None
                prog: dict = {"phase": "start", "est": est}
                ticker = asyncio.create_task(progress_loop(status, job, prog, label, i, n))
                stopper = asyncio.create_task(stop_on_cancel(job, tmp))
                try:
                    path = await asyncio.to_thread(dl.download, job.info["url"], tmp, job.mode,
                                                   height, rng, name, prog, job.cancel,
                                                   job.info.get("route"),
                                                   # склейке нужны одинаково нарезанные куски
                                                   fast=bool(total and total > dl.PRECISE_CUT_MAX))
                    notes = [await add_voice(job, voice, path, rng, prog)] if voice else []
                    if job.no_ads and not job.cancel.is_set():
                        notes.append(await remove_ads(job, path, rng, prog))
                    if job.cancel.is_set():
                        raise dl.Cancelled()
                    if job.glue:
                        parts.append(path)
                        glued_notes += notes
                        if i < n - 1:
                            continue
                        path = await asyncio.to_thread(dl.glue, parts)
                        notes = dict.fromkeys(glued_notes)
                        label = " + ".join(f"{fmt_time(a)}–{fmt_time(b)}" for a, b, _ in job.sections)
                        rng = None
                    cap = make_caption(job.info, label, rng, "\n".join(notes))
                    prog.update(phase="upload", t_up=time.time(), size=os.path.getsize(path))
                    if os.path.getsize(path) > LIMIT:
                        await offer_big(job.chat_id, job.user_id, job.mode, path, cap, performer)
                    else:
                        try:
                            await send_or_cancel(job, asyncio.create_task(
                                send_file(job.chat_id, job.mode, path, cap, performer,
                                          info=job.info, label=label, cancel=job.cancel)))
                        except TelegramEntityTooLarge:
                            await offer_big(job.chat_id, job.user_id, job.mode, path, cap, performer)
                    sent += 1
                    if job.info.get("is_youtube"):
                        alerts.clear("yt", "✅ ClipCut: YouTube снова отдаёт видео.")
                finally:
                    ticker.cancel()
                    stopper.cancel()
                    if not job.glue:
                        shutil.rmtree(tmp, ignore_errors=True)
        try:
            await status.delete()
        except TelegramBadRequest:
            await safe_edit(status, "✅ Готово")
    except Exception as e:  # noqa: BLE001
        if job.cancel.is_set() or isinstance(e, dl.Cancelled):
            await safe_edit(status, f"❌ Отменено" + (f". Успел отправить: {plural(sent, 'файл', 'файла', 'файлов')}" if sent else ""))
        elif not await put_off(e, status, job.user_id, job.attempt, title, {"job": {
                "info": job.info, "mode": job.mode, "height": job.height, "glue": job.glue,
                "sections": job.sections if job.glue else job.sections[sent:],  # отправленное не повторяем
                "no_ads": job.no_ads, "translated": job.translated}}):
            log.exception("job %s failed", job.id)
            await safe_edit(status, f"<b>{esc(title[:80])}</b>\n\n❌ {esc(short_error(e))}")
    finally:
        if voice:
            job.cancel.set()  # скачивание могло сорваться раньше, чем готова озвучка
            await asyncio.wait([voice])
            voice.exception()  # уже показана в подписи
            shutil.rmtree(voice_dir, ignore_errors=True)
        for p in parts:
            shutil.rmtree(os.path.dirname(p), ignore_errors=True)
        shutil.rmtree(os.path.join(WORK_DIR, f"{job.id}_{len(parts)}"), ignore_errors=True)  # недокачанный
        JOBS.pop(job.id, None)


def enqueue(user_id: int, chat_id: int, info: dict, mode: str, height: int | None, sections: list,
            qlimit: int | None = None, translated: str = "", glue: bool = False) -> str | None:
    """Возвращает текст ошибки или None при успехе. Вырезать ли рекламу — выбор пользователя."""
    if info.get("is_live"):
        return "Прямые трансляции не поддерживаются."
    qlimit = qlimit or MAX_QUEUE_PER_USER
    if user_jobs(user_id) >= qlimit:
        return f"У вас в очереди уже {plural(qlimit, 'видео', 'видео', 'видео')}. Дождитесь, пока я их скачаю."
    lengths = [(s[1] - s[0]) if s else None for s in sections or [None]]
    for secs in [sum(lengths)] if glue else lengths:
        h = height
        if mode == "video" and h is None:
            h = dl.pick_height(info, "video", secs, LIMIT)
        est = dl.estimate(info, mode, h, secs)
        if est and est > MAX_DOWNLOAD:
            return (f"Слишком большой файл (~{fmt_size(est)}), максимум {fmt_size(MAX_DOWNLOAD)}. "
                    "Выберите качество ниже, аудио или отрезок короче.")
    if shutil.disk_usage(WORK_DIR).free < MIN_FREE_DISK // 2:
        return "На сервере закончилось место. Попробуйте позже."
    job = Job(new_id(), user_id, chat_id, info, mode, height, sections or [None],
              no_ads=bool(info.get("is_youtube")) and sponsor.enabled(user_id),
              translated=translated if info.get("can_translate") else "", glue=glue)
    if job.translated == "live" and not info.get("can_live"):
        job.translated = "usual"
    JOBS[job.id] = job
    asyncio.create_task(run_job(job))
    return None


# ---------------------------------------------------------------- card (чат)

def ads_text(info: dict) -> str:
    segs = info.get("ads")
    if segs is None:
        return "Вырежу рекламу, если зрители её отметили"
    if not segs:
        return "Рекламу в этом ролике никто не отметил"
    return f"Вырежу рекламу: {fmt_time(sum(b - a for a, b in segs))}, {plural(len(segs), 'вставка', 'вставки', 'вставок')}"


def card_text(r: Req) -> str:
    i = r.info
    t = f"<b>{esc(i['title'][:200])}</b>\n"
    meta = []
    if i.get("uploader"):
        meta.append(f"👤 {esc(i['uploader'][:60])}")
    if i.get("duration"):
        meta.append(f"⏱ {fmt_time(i['duration'])}")
    if meta:
        t += " · ".join(meta) + "\n"
    if i.get("was_clip"):
        t += ("💿 Звук из клипа, обложка от трека: сам трек скачать не удалось\n" if i.get("clip_sound") else
              "💿 Нашёл трек вместо клипа. Нужен клип? Замените в ссылке music на www\n")
    if i.get("chapters"):
        t += f"📑 Глав: {len(i['chapters'])}\n"
    if r.mode == "audio":
        q, h = "🎵 Аудио MP3", None
    elif r.height:
        q, h = f"🎬 Видео {r.height}p", r.height
    else:
        h = dl.pick_height(i, "video", None, LIMIT)
        q = "🎬 Видео, авто" + (f" ({h}p)" if h else "")
    est = dl.estimate(i, r.mode, h, None)
    t += f"\nФормат: {q}" + (f" · ~{fmt_size(est)} целиком" if est else "")
    if est and est > LIMIT:
        t += f"\n📦 Больше {LIMIT_MB} МБ придёт ссылкой" + (" или частями" if PUBLIC_URL else " частями")
    if i.get("is_youtube") and not i.get("is_track") and sponsor.enabled(r.user_id):
        t += "\n🚫 " + ads_text(i)
    if r.translated:
        t += "\n🗣 Добавлю русскую озвучку" + (" живым голосом" if r.translated == "live" else "")
        t += ". Это может занять несколько минут"
    t += "\n\n<i>Нужен только кусок? Пришлите время, например</i> <code>1:20-2:45</code>"
    return t


def card_kb(r: Req) -> InlineKeyboardMarkup:
    rows = []
    rows.append([
        InlineKeyboardButton(text=("✅ " if r.mode == "video" else "") + "🎬 Видео", callback_data=f"m:{r.id}:video"),
        InlineKeyboardButton(text=("✅ " if r.mode == "audio" else "") + "🎵 Аудио", callback_data=f"m:{r.id}:audio"),
    ])
    if r.mode == "video" and r.info.get("heights"):
        row = [InlineKeyboardButton(text=("✅ " if r.height is None else "") + "Авто", callback_data=f"q:{r.id}:auto")]
        for h in r.info["heights"]:
            est = dl.estimate(r.info, "video", h, None)
            mark = "✅ " if h == r.height else ""
            big = " 📦" if est and est > LIMIT else ""
            row.append(InlineKeyboardButton(text=f"{mark}{h}p{big}", callback_data=f"q:{r.id}:{h}"))
            if len(row) == 4:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
    rows.append([
        InlineKeyboardButton(text="⬇️ Скачать целиком", callback_data=f"full:{r.id}"),
        InlineKeyboardButton(text="✂️ Вырезать кусок", callback_data=f"cut:{r.id}"),
    ])
    if r.info.get("chapters"):
        rows.append([InlineKeyboardButton(text=f"📑 Главы ({len(r.info['chapters'])})", callback_data=f"ch:{r.id}:0")])
    song = r.info.get("is_track")  # песне не нужны вырезание рекламы и перевод
    if r.info.get("is_youtube") and not song:
        on = sponsor.enabled(r.user_id)
        rows.append([InlineKeyboardButton(text=("✅ " if on else "▫️ ") + "Вырезать рекламу", callback_data=f"ad:{r.id}")])
    if r.info.get("can_translate") and not song:
        kinds = {"usual": "🗣 Перевод", "live": "🗣 Перевод живым голосом"} if r.info.get("can_live") else {"usual": "🗣 Перевести на русский"}
        rows.append([InlineKeyboardButton(text=("✅ " if r.translated == k else "▫️ ") + name,
                                          callback_data=f"tr:{r.id}:{k}") for k, name in kinds.items()])
    if WEBAPP_URL:
        rows.append([InlineKeyboardButton(text="📱 Открыть в Mini App",
                                          web_app=WebAppInfo(url=f"{WEBAPP_URL}/?u={quote(r.info['url'], safe='')}"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


CH_PAGE = 8


def chapters_kb(r: Req, page: int) -> InlineKeyboardMarkup:
    chs = r.info["chapters"]
    pages = max(1, (len(chs) + CH_PAGE - 1) // CH_PAGE)
    page = max(0, min(page, pages - 1))
    rows = []
    for idx in range(page * CH_PAGE, min(len(chs), (page + 1) * CH_PAGE)):
        c = chs[idx]
        mark = "✅" if idx in r.selected else "▫️"
        title = c["title"] if len(c["title"]) <= 34 else c["title"][:33] + "…"
        rows.append([InlineKeyboardButton(text=f"{mark} {fmt_time(c['start'])} {title}",
                                          callback_data=f"ct:{r.id}:{idx}:{page}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"ch:{r.id}:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"ch:{r.id}:{page + 1}"))
    if nav:
        rows.append(nav)
    all_sel = len(r.selected) == len(chs)
    rows.append([InlineKeyboardButton(text="☑️ Снять все" if all_sel else "☑️ Выбрать все",
                                      callback_data=f"ca:{r.id}:{page}")])
    if r.selected:
        k = len(r.selected)
        rows.append([InlineKeyboardButton(text=f"⬇️ Скачать выбранные ({k}) по отдельности", callback_data=f"cg:{r.id}:sep")])
        if k > 1:
            rows.append([InlineKeyboardButton(text="📦 Одним файлом (от первой до последней)", callback_data=f"cg:{r.id}:one")])
    rows.append([InlineKeyboardButton(text="↩️ Назад", callback_data=f"b:{r.id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chapters_text(r: Req) -> str:
    sel = sorted(r.selected)
    secs = sum(r.info["chapters"][i]["end"] - r.info["chapters"][i]["start"] for i in sel)
    h = None if r.mode == "audio" else (r.height or dl.pick_height(r.info, "video", secs, LIMIT))
    est = dl.estimate(r.info, r.mode, h, secs) if sel else None
    t = f"<b>{esc(r.info['title'][:150])}</b>\n\n📑 Отметьте главы для скачивания."
    if sel:
        t += f"\nВыбрано: {len(sel)} · {fmt_time(secs)}" + (f" · ~{fmt_size(est)}" if est else "")
    return t


async def edit_card(msg: Message, text: str, kb: InlineKeyboardMarkup):
    try:
        if msg.photo:
            await msg.edit_caption(caption=text[:1024], reply_markup=kb)
        else:
            await msg.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            log.warning("edit_card: %s", e)


# ---------------------------------------------------------------- handlers

HELP = (
    "Пришлите ссылку на видео: YouTube, VK, RuTube, TikTok, Instagram, X или почти любой другой сайт.\n\n"
    "✂️ <b>Только кусок.</b> Добавьте время после ссылки: <code>https://youtu.be/… 1:20-2:45</code>. "
    "Несколько кусков через запятую склею в один файл. <code>5:00-</code> значит «до конца».\n\n"
    "🎵 <b>Только звук.</b> Нажмите «Аудио», пришлю MP3. По ссылке из YouTube Music постараюсь найти трек с обложкой.\n\n"
    "📑 <b>Главы.</b> Если они есть в ролике на YouTube, можно скачать только нужные.\n\n"
    "🚫 <b>Без рекламы.</b> Вырежу рекламу внутри ролика на YouTube, если её отметили зрители (данные SponsorBlock).\n\n"
    "🗣 <b>Перевод.</b> Добавлю русскую озвучку от Яндекса, для роликов до 4 часов.\n\n"
    f"🔗 <b>Сразу несколько.</b> До {MAX_LINKS} ссылок в одном сообщении.\n\n"
    "Отменить всё: /cancel"
)


@router.message(CommandStart())
async def cmd_start(m: Message):
    if not allowed(m.from_user.id):
        return await m.answer(f"⛔ Доступ закрыт. Ваш ID: <code>{m.from_user.id}</code>")
    kb = None
    if WEBAPP_URL:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📱 Открыть Mini App", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await m.answer("👋 Скачиваю видео по ссылке: целиком или только нужный кусок.\n\n" + HELP, reply_markup=kb)


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(HELP)


@router.message(Command("cancel"))
async def cmd_cancel(m: Message):
    AWAIT_RANGE.pop(m.from_user.id, None)
    n = 0
    for j in JOBS.values():
        if j.user_id == m.from_user.id:
            j.cancel.set()
            n += 1
    for wid in [k for k, w in WAITING.items() if w["user_id"] == m.from_user.id]:
        WAITING.pop(wid)
        n += 1
    save_waiting()
    await m.answer(f"Отменил: {plural(n, 'загрузку', 'загрузки', 'загрузок')}" if n else "Сейчас ничего не скачивается.")


@router.message(F.text)
async def on_text(m: Message, attempt: int = 0):
    uid = m.from_user.id
    if not allowed(uid):
        return await m.answer(f"⛔ Доступ закрыт. Ваш ID: <code>{uid}</code>")
    links = find_urls(m.text, [e.url for e in (m.entities or []) if e.type == "text_link" and e.url])
    if len(links) > 1:
        AWAIT_RANGE.pop(uid, None)
        return await handle_many(m, links[:MAX_LINKS], len(links), attempt)
    url = links[0][0] if links else None
    if not url:
        rid = AWAIT_RANGE.get(uid)
        if rid and rid in REQS:
            return await handle_range(m, REQS[rid], m.text)
        return await m.answer("Пришлите ссылку на видео. Что я умею: /help")

    AWAIT_RANGE.pop(uid, None)
    rest = m.text.replace(url, " ").strip()
    wait = await m.answer("🔍 Ищу видео…", disable_notification=attempt > 0)
    try:
        # время в сообщении или в ссылке относится к клипу, тогда его и берём
        timed = parse_ranges(rest) or youtube_start(url)
        info = await asyncio.to_thread(dl.get_info if timed else dl.get_info_track, url)
    except Exception as e:  # noqa: BLE001
        log.info("info failed for %s: %s", url, e)
        if not await put_off(e, wait, uid, attempt, url, dump_msg(m)):
            await safe_edit(wait, f"❌ {esc(short_error(e))}")
        return

    r = Req(new_id(), uid, info, mode="audio" if info.get("is_track") else "video")
    store_req(r)

    if rest and parse_ranges(rest):
        await wait.delete()
        return await handle_range(m, r, rest)

    yt_t = youtube_start(url)
    await wait.delete()
    text = card_text(r)
    if yt_t:
        text += f"\n<i>В ссылке указано время {fmt_time(yt_t)}. Чтобы вырезать с него, пришлите</i> <code>{fmt_time(yt_t)}-{fmt_time(yt_t + 60)}</code>"
    AWAIT_RANGE[uid] = r.id
    if info.get("thumbnail") and len(text) <= 1024:
        try:
            return await m.answer_photo(info["thumbnail"], caption=text, reply_markup=card_kb(r))
        except TelegramBadRequest:
            pass
    await m.answer(text, reply_markup=card_kb(r), disable_web_page_preview=True)


async def handle_range(m: Message, r: Req, text: str):
    rngs = parse_ranges(text)
    if not rngs:
        return await m.answer("Не понял время. Пример: <code>1:20-2:45</code> или <code>5:00-</code> (до конца). "
                              "Несколько отрезков через запятую склею в один файл.")
    secs, why = range_sections(r.info, rngs)
    if why:
        return await m.answer(f"⚠️ {esc(why[:1].upper() + why[1:])}")
    # height=None — авто: качество подберётся под длину отрезка
    err = enqueue(r.user_id, m.chat.id, r.info, r.mode, r.height, secs, translated=r.translated, glue=len(secs) > 1)
    if err:
        await m.answer(f"⚠️ {err}")
    AWAIT_RANGE[r.user_id] = r.id  # можно прислать ещё отрезки


# ---------------------------------------------------------------- несколько ссылок

def range_section(info: dict, rng: tuple) -> tuple[tuple | None, str | None]:
    start, end = rng
    dur = info.get("duration")
    if end is None:
        if not dur:
            return None, "длительность неизвестна — укажите конец отрезка"
        end = dur
    if dur:
        end = min(end, dur)
    if dur and start >= dur:
        return None, f"видео длится {fmt_time(dur)}"
    if start < 0 or end - start < 1:
        return None, "конец отрезка должен быть позже начала"
    return (start, end, ""), None


def range_sections(info: dict, rngs: list) -> tuple[list, str | None]:
    out = []
    for rng in rngs:
        sec, why = range_section(info, rng)
        if why:
            return [], why if len(rngs) == 1 else f"отрезок с {fmt_time(rng[0])}: {why}"
        out.append(sec)
    return out, None


def batch_text(b: dict) -> str:
    items = b["items"]
    t = f"🔗 <b>Ссылок: {len(items)}</b>"
    if b["total"] > len(items):
        t += f" (взял первые {len(items)} из {b['total']})"
    t += "\n\n"
    for n, it in enumerate(items, 1):
        if it.get("later"):
            t += f"{n}. 🕒 {esc(it['url'][:70])}\n      <i>повторю позже</i>\n"
            continue
        if it.get("err"):
            t += f"{n}. ❌ {esc(it['url'][:70])}\n      <i>{esc(it['err'][:150])}</i>\n"
            continue
        i = it["info"]
        line = f"{n}. <b>{esc(i['title'][:90])}</b>"
        if i.get("duration"):
            line += f" · {fmt_time(i['duration'])}"
        if it.get("note"):
            line += f"\n      {it['note']}"
        t += line + "\n"
    rest = [it for it in items if it.get("rid") and not it.get("note")]
    if rest:
        t += ("\n<b>Все видео</b> и <b>Все аудио</b> скачают оставшиеся целиком.\n"
              "<b>⚙️</b> с номером: выбрать качество, кусок или главы.")
    elif any(it.get("rid") for it in items):
        t += "\n<b>⚙️</b> с номером: открыть видео."
    return t


def batch_kb(bid: str, b: dict) -> InlineKeyboardMarkup:
    items = b["items"]
    rows = []
    if any(it.get("rid") and not it.get("note") for it in items):
        rows.append([InlineKeyboardButton(text="🎬 Все видео", callback_data=f"ba:{bid}:video"),
                     InlineKeyboardButton(text="🎵 Все аудио", callback_data=f"ba:{bid}:audio")])
    row = []
    for n, it in enumerate(items):
        if it.get("rid"):
            row.append(InlineKeyboardButton(text=f"⚙️ {n + 1}", callback_data=f"bc:{bid}:{n}"))
            if len(row) == 5:
                rows.append(row)
                row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def handle_many(m: Message, links: list, total: int, attempt: int = 0):
    uid = m.from_user.id
    wait = await m.answer(f"🔍 Ищу видео… 1/{len(links)}", disable_notification=attempt > 0)
    items = []
    blocked, block = [], None  # YouTube не пустил: эти ссылки повторим вместе
    for k, (url, tail) in enumerate(links, 1):
        if k > 1:
            await safe_edit(wait, f"🔍 Ищу видео… {k}/{len(links)}")
        try:
            info = await asyncio.to_thread(dl.get_info if tail and parse_ranges(tail) else dl.get_info_track, url)
        except Exception as e:  # noqa: BLE001
            log.info("info failed for %s: %s", url, e)
            items.append({"url": url, "err": short_error(e)})
            if dl.is_bot_block(e):
                blocked.append((items[-1], f"{url} {tail}"))
                block = e
            continue
        r = Req(new_id(), uid, info, mode="audio" if info.get("is_track") else "video")
        store_req(r)
        it = {"url": url, "info": info, "rid": r.id}
        rngs = parse_ranges(tail) if tail else None
        if rngs:
            secs, why = range_sections(info, rngs)
            if secs:
                why = enqueue(uid, m.chat.id, info, "video", None, secs, qlimit=MAX_QUEUE_PER_USER + MAX_LINKS,
                              glue=len(secs) > 1)
            it["note"] = ("✂️ " + " + ".join(f"{fmt_time(a)}–{fmt_time(b)}" for a, b, _ in secs) + " в очереди" if not why
                          else f"⚠️ {esc(why)}")
        items.append(it)
    if blocked:
        alone = len(blocked) == len(items)
        status = wait if alone else await m.answer("🕒", disable_notification=True)
        again = m.model_copy(update={"text": "\n".join(t for _, t in blocked), "entities": None})
        if await put_off(block, status, uid, attempt, f"Ссылок: {len(blocked)}", dump_msg(again)):
            if alone:
                return
            for it, _ in blocked:
                it["later"] = True
        elif not alone:
            await status.delete()
    if len(BATCHES) > 300:
        for key in list(BATCHES)[:100]:
            BATCHES.pop(key, None)
    bid = new_id()
    b = BATCHES[bid] = {"uid": uid, "items": items, "total": total}
    await safe_edit(wait, batch_text(b), batch_kb(bid, b))


async def get_batch(c: CallbackQuery, bid: str) -> dict | None:
    b = BATCHES.get(bid)
    if not b or b["uid"] != c.from_user.id:
        await c.answer("Список устарел. Пришлите ссылки ещё раз.", show_alert=True)
        return None
    return b


@router.callback_query(F.data.startswith("ba:"))
async def cb_batch_all(c: CallbackQuery):
    _, bid, mode = c.data.split(":")
    if not (b := await get_batch(c, bid)):
        return
    ok, errs = 0, []
    for it in b["items"]:
        if not it.get("rid") or it.get("note"):
            continue
        r = REQS.get(it["rid"])
        if not r:
            continue
        m = mode
        err = enqueue(r.user_id, c.message.chat.id, r.info, m, None, [None], qlimit=MAX_QUEUE_PER_USER + MAX_LINKS,
                      translated=r.translated)
        if err:
            it["note"] = f"⚠️ {esc(err)}"
            errs.append(err)
        else:
            it["note"] = "⬇️ " + ("аудио" if m == "audio" else "видео") + " в очереди"
            ok += 1
    await safe_edit(c.message, batch_text(b), batch_kb(bid, b))
    await c.answer(f"В очереди: {ok}" + (f", не удалось: {len(errs)}" if errs else ""), show_alert=bool(errs))


@router.callback_query(F.data.startswith("bc:"))
async def cb_batch_card(c: CallbackQuery):
    _, bid, n = c.data.split(":")
    if not (b := await get_batch(c, bid)):
        return
    it = b["items"][int(n)]
    r = REQS.get(it.get("rid") or "")
    if not r:
        return await c.answer("Кнопки устарели. Пришлите ссылку ещё раз.", show_alert=True)
    await c.answer()
    AWAIT_RANGE[r.user_id] = r.id
    text = card_text(r)
    if r.info.get("thumbnail") and len(text) <= 1024:
        try:
            return await c.message.answer_photo(r.info["thumbnail"], caption=text, reply_markup=card_kb(r))
        except TelegramBadRequest:
            pass
    await c.message.answer(text, reply_markup=card_kb(r), disable_web_page_preview=True)


async def get_req(c: CallbackQuery, rid: str) -> Req | None:
    r = REQS.get(rid)
    if not r or r.user_id != c.from_user.id:
        await c.answer("Кнопки устарели. Пришлите ссылку ещё раз.", show_alert=True)
        return None
    return r


@router.callback_query(F.data == "noop")
async def cb_noop(c: CallbackQuery):
    await c.answer()


@router.callback_query(F.data.startswith("x:"))
async def cb_cancel(c: CallbackQuery):
    job = JOBS.get(c.data[2:])
    if job and job.user_id == c.from_user.id:
        job.cancel.set()
        await c.answer("Отменяю…")
    elif WAITING.get(c.data[2:], {}).get("user_id") == c.from_user.id:
        WAITING.pop(c.data[2:])
        save_waiting()
        await c.answer("Отменено")
        await safe_edit(c.message, "❌ Отменено")
    else:
        await c.answer("Это видео уже скачано или отменено.")


@router.callback_query(F.data.startswith("m:"))
async def cb_mode(c: CallbackQuery):
    _, rid, mode = c.data.split(":")
    if not (r := await get_req(c, rid)):
        return
    r.mode = mode
    await edit_card(c.message, card_text(r), card_kb(r))
    await c.answer()


@router.callback_query(F.data.startswith("q:"))
async def cb_quality(c: CallbackQuery):
    _, rid, h = c.data.split(":")
    if not (r := await get_req(c, rid)):
        return
    r.height = None if h == "auto" else int(h)
    await edit_card(c.message, card_text(r), card_kb(r))
    await c.answer("Авто: лучшее, что влезет в Telegram" if h == "auto" else f"{h}p")


@router.callback_query(F.data.startswith("ad:"))
async def cb_ads(c: CallbackQuery):
    if not (r := await get_req(c, c.data[3:])):
        return
    on = not sponsor.enabled(r.user_id)
    sponsor.set_enabled(r.user_id, on)
    await edit_card(c.message, card_text(r), card_kb(r))
    await c.answer("Буду вырезать рекламу" if on else "Рекламу не трогаю")


@router.callback_query(F.data.startswith("tr:"))
async def cb_translate(c: CallbackQuery):
    _, rid, kind = c.data.split(":")
    if not (r := await get_req(c, rid)):
        return
    r.translated = "" if r.translated == kind else kind
    await edit_card(c.message, card_text(r), card_kb(r))
    await c.answer("Добавлю русскую озвучку" if r.translated else "Оставлю оригинал")


@router.callback_query(F.data.startswith("full:"))
async def cb_full(c: CallbackQuery):
    if not (r := await get_req(c, c.data[5:])):
        return
    h = r.height if r.mode == "audio" or r.height else dl.pick_height(r.info, "video", None, LIMIT)
    est = dl.estimate(r.info, r.mode, h, None)
    err = enqueue(r.user_id, c.message.chat.id, r.info, r.mode, r.height, [None], translated=r.translated)
    if err:
        return await c.answer(err, show_alert=True)
    if est and est > LIMIT:
        how = "ссылкой или частями" if PUBLIC_URL else "частями"
        await c.answer(f"В очереди. Файл ~{fmt_size(est)} это больше лимита Telegram, пришлю {how}.", show_alert=True)
    else:
        await c.answer("Добавлено в очередь")


@router.callback_query(F.data.startswith("cut:"))
async def cb_cut(c: CallbackQuery):
    if not (r := await get_req(c, c.data[4:])):
        return
    AWAIT_RANGE[c.from_user.id] = r.id
    dur = r.info.get("duration")
    await c.message.answer(
        "✂️ Пришлите время отрезка одним сообщением:\n"
        "<code>1:20-2:45</code> · <code>1:02:03-1:05:00</code> · <code>90-150</code> · <code>5:00-</code> (до конца)"
        + (f"\nДлительность видео: {fmt_time(dur)}" if dur else "")
        + "\n\nНесколько отрезков через запятую склею в один файл: <code>1:20-2:45, 5:00-6:10</code>. "
        "Отдельными сообщениями — придут отдельными файлами.")
    await c.answer()


@router.callback_query(F.data.startswith("ch:"))
async def cb_chapters(c: CallbackQuery):
    _, rid, page = c.data.split(":")
    if not (r := await get_req(c, rid)):
        return
    await edit_card(c.message, chapters_text(r), chapters_kb(r, int(page)))
    await c.answer()


@router.callback_query(F.data.startswith("ct:"))
async def cb_chapter_toggle(c: CallbackQuery):
    _, rid, idx, page = c.data.split(":")
    if not (r := await get_req(c, rid)):
        return
    idx = int(idx)
    r.selected.symmetric_difference_update({idx})
    await edit_card(c.message, chapters_text(r), chapters_kb(r, int(page)))
    await c.answer()


@router.callback_query(F.data.startswith("ca:"))
async def cb_chapter_all(c: CallbackQuery):
    _, rid, page = c.data.split(":")
    if not (r := await get_req(c, rid)):
        return
    n = len(r.info["chapters"])
    r.selected = set() if len(r.selected) == n else set(range(n))
    await edit_card(c.message, chapters_text(r), chapters_kb(r, int(page)))
    await c.answer()


@router.callback_query(F.data.startswith("cg:"))
async def cb_chapter_go(c: CallbackQuery):
    _, rid, how = c.data.split(":")
    if not (r := await get_req(c, rid)):
        return
    if not r.selected:
        return await c.answer("Ничего не выбрано")
    chs = r.info["chapters"]
    sel = sorted(r.selected)
    if how == "one":
        a, b = chs[sel[0]], chs[sel[-1]]
        label = a["title"] if a is b else f"{a['title']} … {b['title']}"
        sections = [(a["start"], b["end"], label)]
    else:
        sections = [(chs[i]["start"], chs[i]["end"], f"{i + 1:02d}. {chs[i]['title']}") for i in sel]
    err = enqueue(r.user_id, c.message.chat.id, r.info, r.mode, r.height, sections, translated=r.translated)
    await c.answer(err or f"В очереди: {plural(len(sections), 'файл', 'файла', 'файлов')}", show_alert=bool(err))


@router.callback_query(F.data.startswith("sp:"))
async def cb_split(c: CallbackQuery):
    token = c.data[3:]
    meta, path = load_share(token)
    if not meta or meta.get("user_id") != c.from_user.id:
        return await c.answer("Файл уже удалён. Скачайте видео заново.", show_alert=True)
    if token in SPLITTING:
        return await c.answer("Уже режу этот файл…")
    SPLITTING.add(token)
    await c.answer("Режу на части…")
    asyncio.create_task(run_split(token, meta, path))


@router.callback_query(F.data.startswith("b:"))
async def cb_back(c: CallbackQuery):
    if not (r := await get_req(c, c.data[2:])):
        return
    await edit_card(c.message, card_text(r), card_kb(r))
    await c.answer()


# ---------------------------------------------------------------- startup

async def main():
    os.makedirs(WORK_DIR, exist_ok=True)
    load_waiting()
    for p in os.listdir(WORK_DIR):  # хвосты прошлых запусков
        if p == os.path.basename(WAITING_FILE):
            continue
        shutil.rmtree(os.path.join(WORK_DIR, p), ignore_errors=True)

    os.makedirs(SHARE_DIR, exist_ok=True)
    asyncio.create_task(share_janitor())
    asyncio.create_task(retry_loop())

    import web
    runner = await web.start(bot, TOKEN, WEB_HOST, WEB_PORT, allowed, enqueue,
                             {"limit": LIMIT, "limit_mb": LIMIT_MB, "max": MAX_DOWNLOAD,
                              "links": bool(PUBLIC_URL), "auto_max": dl.AUTO_MAX_HEIGHT}, SHARE_DIR, put_off_web)

    await bot.set_my_commands([
        BotCommand(command="start", description="Начать"),
        BotCommand(command="help", description="Как пользоваться"),
        BotCommand(command="cancel", description="Отменить мои загрузки"),
    ])
    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="✂️ Cut", web_app=WebAppInfo(url=WEBAPP_URL)))
        except TelegramBadRequest as e:
            log.warning("menu button: %s", e)
    me = await bot.get_me()
    log.info("bot @%s started, limit %s MB, webapp=%s", me.username, LIMIT_MB, WEBAPP_URL or "-")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
