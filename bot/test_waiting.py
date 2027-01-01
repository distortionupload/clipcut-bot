"""Очередь при отказе YouTube: python test_waiting.py (без сети и Telegram)."""
import asyncio, datetime, os, tempfile, time
os.environ.update(BOT_TOKEN="1:test", WORK_DIR=tempfile.mkdtemp(), TG_API_SERVER="")
import main as b
from aiogram.types import Chat, Message, User

log, calls = [], []
BLOCK = b.dl.yt_dlp.utils.DownloadError("Sign in to confirm you’re not a bot")
def msg(text="x"):
    return Message(message_id=5, date=datetime.datetime.now(), chat=Chat(id=7, type="private"),
                   from_user=User(id=7, is_bot=False, first_name="t"), text=text)
class FakeBot:
    id = 1
    async def send_message(self, *a, **k): log.append(a[1]); return msg().as_(self)
    async def delete_message(self, *a): log.append("del")
    async def __call__(self, method, *a, **k):
        log.append(getattr(method, "text", None) or type(method).__name__); return msg().as_(self)
b.bot = FakeBot()
async def edit(m, text, kb=None): log.append(text)
async def sent(*a, **k): log.append("FILE")
b.safe_edit, b.send_file = edit, sent
info = {"title": "T", "url": "https://youtu.be/a", "heights": [], "sizes": {}, "duration": 60}
b.make_caption = lambda *a: ""
def job(**k): return b.Job(b.new_id(), 7, 7, info, "audio", None, [None], **k)

async def due():
    for w in b.WAITING.values(): w["at"] = 0
    b.save_waiting(); b.WAITING.clear(); b.load_waiting()  # как после перезапуска
    w = b.WAITING.pop(next(iter(b.WAITING))); await b.retry_one(w)

def texts():
    """Человек не видит английских ошибок и слов про прокси; формы слов верные."""
    from utils import plural, short_error as e
    assert [plural(n, "файл", "файла", "файлов") for n in (1, 3, 5, 11, 21, 112)] == ["1 файл", "3 файла", "5 файлов", "11 файлов", "21 файл", "112 файлов"]
    for m in ("ERROR: [x] Unable to extract foo; please report", "HTTP Error 403: Forbidden", "Use --cookies for login", "Private video", "", "Video unavailable. This video is not available"):
        t = e(Exception(m)); assert t and not __import__("re").search("[A-Za-z]{4,}", t), t
    assert e(RuntimeError("Яндекс не смог")) == "Яндекс не смог" and "YouTube" in e(BLOCK)
    clip = b.Req("i", 1, {"title": "T", "is_youtube": True, "can_translate": True, "can_live": True, "url": "u", "heights": [], "sizes": {}}, mode="audio")
    names = lambda r: " ".join(x.text for row in b.card_kb(r).inline_keyboard for x in row)
    assert "рекламу" in names(clip) and "Перевод" in names(clip)
    clip.info = clip.info | {"is_track": True}; assert "рекламу" not in names(clip) and "Перевод" not in names(clip)


def routes():
    """Видео нет в стране первого выхода: берём следующий; нет нигде — это не отказ «не бот», откладывать нечего."""
    dl, real, old = b.dl, b.dl.yt_dlp.YoutubeDL, b.dl.YT_ROUTES
    err, used = {}, []
    class Y:
        def __init__(self, o): self.p = o.get("proxy", "direct")
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, url, download):
            used.append(self.p)
            if self.p in err: raise dl.yt_dlp.utils.DownloadError(err[self.p])
            return {"id": "v", "title": "T", "webpage_url": url, "extractor_key": "Youtube", "formats": [], "duration": 5}
    gone = "Video unavailable. This video is not available"
    dl.yt_dlp.YoutubeDL, dl.YT_ROUTES, dl.sponsor.segments = Y, ["http://a:1", "http://b:1", "direct"], lambda s: None
    who = lambda **k: dl._music_fields({"id": "v", "track": "T", "artists": ["A", "B", "C"], **k}, "", "Youtube")["artist"]
    assert who(album="L") == "A" and who() == "A, B, C"
    import threading
    busy, peak, lock, orig = [0], [0], threading.Lock(), dl._get_info
    def slow(u, ttl):
        with lock: busy[0] += 1; peak[0] = max(peak[0], busy[0])
        time.sleep(.05)
        with lock: busy[0] -= 1
        return {}
    dl._get_info = slow
    ts = [threading.Thread(target=dl.get_info, args=(f"u{i}",)) for i in range(8)]; [x.start() for x in ts]; [x.join() for x in ts]
    dl._get_info = orig; assert peak[0] == 2, peak  # сведения — не больше двух запросов разом
    tried, fails, real_dl = [], [3], dl._download
    def part(url, out, *a):  # файл не отдали: повтор через тот же выход, потом следующий
        tried.append(a[-2])
        if fails[0]: fails[0] -= 1; raise dl.yt_dlp.utils.DownloadError("ffmpeg exited with code 8")
        return "f"
    dl._download = part; go = lambda: dl.download("https://www.youtube.com/watch?v=3", "/tmp/none", "video", 720, None, "n", {}, threading.Event())
    assert go() == "f" and tried == ["http://a:1", "http://a:1", "http://b:1", "http://b:1"], tried
    fails[0], tried[:] = 99, []
    try: go(); raise SystemExit("нет ошибки")
    except dl.yt_dlp.utils.DownloadError: assert len(tried) == 6
    dl._download = real_dl
    try:
        err["http://a:1"] = gone
        assert dl.get_info("https://www.youtube.com/watch?v=1")["route"] == "http://b:1" and used == ["http://a:1", "http://b:1"]
        err.update({"http://b:1": gone, "direct": "Sign in to confirm you're not a bot"})
        try: dl.get_info("https://www.youtube.com/watch?v=2"); raise SystemExit("нет ошибки")
        except dl.yt_dlp.utils.DownloadError as e: assert not dl.is_bot_block(e)
    finally:
        dl.yt_dlp.YoutubeDL, dl.YT_ROUTES = real, old


async def mini_app(bad):
    """Настоящий HTTP-запрос к Mini App с подписанными initData."""
    import hashlib, hmac, json, urllib.parse, aiohttp, web
    data = {"auth_date": str(int(time.time())), "user": json.dumps({"id": 7, "first_name": "t"})}
    key = hmac.new(b"WebAppData", b"1:test", hashlib.sha256).digest()
    data["hash"] = hmac.new(key, "\n".join(f"{k}={data[k]}" for k in sorted(data)).encode(), hashlib.sha256).hexdigest()
    took = []
    run = await web.start(b.bot, "1:test", "127.0.0.1", 8099, b.allowed, lambda *a, **k: took.append(a), {}, "/tmp", b.put_off_web)
    async with aiohttp.ClientSession() as s:
        async def post(path):
            async with s.post("http://127.0.0.1:8099" + path, json={"initData": urllib.parse.urlencode(data), "url": "https://youtu.be/b"}) as r:
                return r.status, await r.json()
        bad.add("https://youtu.be/b")
        st, j = await post("/api/info"); assert st == 422 and "в чат" in j["error"] and len(b.WAITING) == 1, (st, j)
        bad.clear(); await due(); assert log[-1] == "CARD"
        st, j = await post("/api/download"); assert st == 200 and took, (st, j)
    await run.cleanup()


async def main():
    fail = [3]
    def download(url, tmp, *a, **k):
        calls.append(1)
        if fail[0]: fail[0] -= 1; raise BLOCK
        os.makedirs(tmp); p = os.path.join(tmp, "f"); open(p, "w").close(); return p
    b.dl.download = download
    told = []; b.alerts._send = told.append
    await b.run_job(job())
    assert len(told) == 1 and "YouTube" in told[0]
    for n, mins in ((1, 10), (2, 20), (3, 30)):
        w = next(iter(b.WAITING.values()))
        assert w["attempt"] == n and abs(w["at"] - time.time() - mins * 60) < 5, w
        await due()
    assert len(told) == 1  # повторы того же отказа админа не дёргают
    assert "FILE" in log and "❌" not in str(log) and not b.WAITING and len(calls) == 4      # успех с последней попытки
    fail[0] = 9; await b.run_job(job())
    for _ in range(3): await due()
    assert not b.WAITING and "❌" in log[-1]                    # после трёх повторов — ошибка
    # часть отрезков уже ушла — повторяем только остаток
    seq = [None, BLOCK]
    def second(url, tmp, *a, **k):
        if (x := seq.pop(0)): raise x
        os.makedirs(tmp); p = os.path.join(tmp, "f"); open(p, "w").close(); return p
    b.dl.download = second
    j = job(); j.sections = [(0, 5, ""), (9, 12, "")]; await b.run_job(j)
    assert next(iter(b.WAITING.values()))["job"]["sections"] == [(9, 12, "")]
    b.WAITING.clear()
    # другая ошибка не откладывается
    def other(*a, **k): raise b.dl.yt_dlp.utils.DownloadError("Private video")
    b.dl.download = other; await b.run_job(job()); assert not b.WAITING and "закрытое" in log[-1]
    # отказ при получении сведений: та же ссылка повторяется и приходит карточка
    res = [BLOCK, None]
    def get_info(url):
        calls.append(url)
        if (x := res.pop(0)): raise x
        return dict(info)
    b.dl.get_info = get_info; b.card_text = lambda r: "CARD"; b.card_kb = lambda r: None
    await b.on_text(msg("https://youtu.be/a").as_(b.bot)); assert len(b.WAITING) == 1
    await due(); assert not b.WAITING and log[-1] == "CARD" and calls[-1] == "https://youtu.be/a", log[-3:]
    # несколько ссылок: одна не открылась — список приходит сразу, её повторяем отдельно
    bad = {"https://youtu.be/b", "https://youtu.be/c"}
    def many(url, ttl=0):
        calls.append(url)
        if url in bad: raise BLOCK
        return dict(info)
    b.dl.get_info = many
    await b.on_text(msg("https://youtu.be/a\nhttps://youtu.be/b 0:05-0:20").as_(b.bot))
    assert len(b.WAITING) == 1 and "повторю позже" in log[-1] and "❌" not in log[-1], log[-2:]
    assert next(iter(b.WAITING.values()))["message"]["text"] == "https://youtu.be/b 0:05-0:20"
    b.WAITING.clear()
    # не открылась ни одна: повтор всех вместе, потом одна открылась, у второй попытка 2
    await b.on_text(msg("https://youtu.be/b\nhttps://youtu.be/c").as_(b.bot))
    assert len(b.WAITING) == 1 and "Ссылок: 2" in log[-1]
    bad.discard("https://youtu.be/b"); await due()
    w = next(iter(b.WAITING.values())); assert w["attempt"] == 2 and w["message"]["text"].strip() == "https://youtu.be/c"
    bad.clear(); await due(); assert not b.WAITING and log[-1] == "CARD"
    # Mini App: повторное нажатие не добавляет вторую запись, карточка приходит в чат
    u = {"id": 7, "first_name": "t"}
    assert await b.put_off_web(u, "https://youtu.be/b", BLOCK) and await b.put_off_web(u, "https://youtu.be/b", BLOCK)
    assert len(b.WAITING) == 1; await due(); assert not b.WAITING and log[-1] == "CARD"
    assert not await b.put_off_web(u, "https://youtu.be/b", ValueError("x"))
    await mini_app(bad)
    # YouTube Music: обычная ссылка даёт трек в MP3, а ссылка со временем — сам клип
    b.dl.ytmusic.find_track = lambda url, px: (url.replace("clip", "song"), True, {"id": "S", "title": "Song", "artist": "A", "album": "B", "same_sound": True}) if "music." in url else (url, False, None)
    shown = []; b.card_text = lambda r: shown.append(r) or "CARD"
    await b.on_text(msg("https://music.youtube.com/watch?v=clip").as_(b.bot))
    assert calls[-1].endswith("song") and shown[-1].mode == "audio" and shown[-1].info["was_clip"]
    bad.add("https://music.youtube.com/watch?v=song")  # трек не отдают: звук клипа с обложкой трека
    await b.on_text(msg("https://music.youtube.com/watch?v=clip").as_(b.bot)); bad.clear(); i = shown[-1].info
    assert i["clip_sound"] and i["cover_id"] == "S" and i["title"] == "Song" and i["url"] == info["url"] and not b.WAITING
    await b.on_text(msg("https://music.youtube.com/watch?v=clip&t=30").as_(b.bot))
    assert calls[-1].endswith("clip&t=30") and shown[-1].mode == "video"
    # /cancel и лимит
    b.WAITING.update({str(i): {"user_id": 7} for i in range(b.MAX_WAITING)})
    assert not await b.put_off(BLOCK, msg(), 7, 0, "t", {})
    await b.cmd_cancel(msg("/cancel").as_(b.bot)); assert not b.WAITING and "10" in log[-1]
    print("ok")
texts()
routes()
asyncio.run(main())
