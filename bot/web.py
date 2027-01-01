"""HTTP-сервер Mini App: статика + API (проверка initData Telegram)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from urllib.parse import parse_qsl, quote

from aiohttp import web

import downloader as dl
import sponsor
from utils import find_url, short_error

log = logging.getLogger("ytcut.web")
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")


def validate_init_data(init_data: str, token: str, max_age: int = 86400) -> dict | None:
    try:
        data = dict(parse_qsl(init_data or "", keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    got = data.pop("hash", None)
    if not got:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got):
        return None
    if time.time() - int(data.get("auth_date", "0")) > max_age:
        return None
    try:
        return json.loads(data.get("user", "{}"))
    except ValueError:
        return None


TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,40}")


async def start(bot, token, host, port, allowed, enqueue, cfg: dict, share_dir: str, put_off):
    async def info_error(user: dict, url: str, e: Exception) -> web.Response:
        text = short_error(e)
        if await put_off(user, url, e):
            text = "🕒 YouTube пока не пускает бота. Попробую ещё несколько раз в течение часа и пришлю карточку видео в чат."
        return web.json_response({"error": text}, status=422)

    async def serve_file(req: web.Request):
        t = req.match_info["token"]
        d = os.path.join(share_dir, t)
        if not TOKEN_RE.fullmatch(t) or not os.path.isdir(d):
            raise web.HTTPNotFound(text="Ссылка устарела или не существует.")
        files = [f for f in os.listdir(d) if not f.startswith(".")]
        if not files:
            raise web.HTTPNotFound(text="Ссылка устарела или не существует.")
        name = files[0]
        return web.FileResponse(os.path.join(d, name), headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            "Cache-Control": "private, no-store",
            "X-Robots-Tag": "noindex",
        })

    async def auth(req: web.Request) -> tuple[dict, dict]:
        try:
            body = await req.json()
        except Exception:  # noqa: BLE001
            raise web.HTTPBadRequest(text="bad json")
        user = validate_init_data(body.get("initData", ""), token)
        if not user or "id" not in user:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "Откройте приложение из Telegram"}),
                                       content_type="application/json")
        if not allowed(int(user["id"])):
            raise web.HTTPForbidden(text=json.dumps({"error": "Доступ закрыт"}), content_type="application/json")
        return body, user

    async def index(_req):
        resp = web.FileResponse(os.path.join(STATIC, "index.html"))
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    async def api_info(req: web.Request):
        body, user = await auth(req)
        url = find_url(body.get("url", ""))
        if not url:
            return web.json_response({"error": "Нужна ссылка на видео"}, status=400)
        try:
            info = await asyncio.to_thread(dl.get_info_track, url)
        except Exception as e:  # noqa: BLE001
            return await info_error(user, url, e)
        return web.json_response(info | cfg | {"no_ads": sponsor.enabled(int(user["id"]))})

    async def api_download(req: web.Request):
        body, user = await auth(req)
        url = find_url(body.get("url", ""))
        if not url:
            return web.json_response({"error": "Нужна ссылка"}, status=400)
        try:
            info = await asyncio.to_thread(dl.get_info, url, 86400)  # выбор уже сделан: свежесть не важна, а отказ его потеряет
        except Exception as e:  # noqa: BLE001
            return await info_error(user, url, e)
        mode = "audio" if body.get("mode") == "audio" else "video"
        height = body.get("height")
        height = int(height) if height and str(height).isdigit() else None
        dur = info.get("duration")
        kind = body.get("kind", "full")
        sections: list = [None]
        if kind == "range":
            try:
                s = max(0.0, float(body.get("start", 0)))
                e = float(body.get("end", 0))
            except (TypeError, ValueError):
                return web.json_response({"error": "Неверное время"}, status=400)
            if dur:
                e = min(e, dur)
            if e - s < 1:
                return web.json_response({"error": "Отрезок слишком короткий"}, status=400)
            sections = [(s, e, "")]
        elif kind == "chapters":
            chs = info.get("chapters") or []
            idx = sorted({int(i) for i in body.get("chapters", []) if 0 <= int(i) < len(chs)})
            if not idx:
                return web.json_response({"error": "Не выбрано ни одной главы"}, status=400)
            if body.get("merge") and len(idx) > 1:
                a, b = chs[idx[0]], chs[idx[-1]]
                sections = [(a["start"], b["end"], f"{a['title']} … {b['title']}")]
            else:
                sections = [(chs[i]["start"], chs[i]["end"], f"{i + 1:02d}. {chs[i]['title']}") for i in idx]
        if info.get("is_youtube") and isinstance(body.get("no_ads"), bool):
            sponsor.set_enabled(int(user["id"]), body["no_ads"])
        err = enqueue(int(user["id"]), int(user["id"]), info, mode, height, sections,
                      translated={"live": "live", "usual": "usual", True: "usual"}.get(body.get("translate"), ""))
        if err:
            return web.json_response({"error": err}, status=429)
        return web.json_response({"ok": True, "files": len(sections)})

    app = web.Application(client_max_size=64 * 1024)
    app.router.add_get("/", index)
    app.router.add_post("/api/info", api_info)
    app.router.add_post("/api/download", api_download)
    app.router.add_get("/f/{token}", serve_file)
    app.router.add_get("/f/{token}/{name}", serve_file)
    app.router.add_static("/static", STATIC)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("web on %s:%s", host, port)
    return runner
