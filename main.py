import subprocess
import sys

try:
    import yt_dlp
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "yt-dlp"])
    import yt_dlp
import asyncio
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
from pathlib import Path

import aiohttp
import yt_dlp
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
DB_PATH = os.getenv("DB_PATH", "bot.db")
MAX_DURATION_MIN = int(os.getenv("MAX_DURATION_MIN", "30"))
# ALLOWED_USERS=123,456 : бот отвечает только этим пользователям (пусто = всем)
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x}

MAX_FILE_BYTES = 49 * 1024 * 1024  # лимит Telegram для ботов: 50 МБ
PAGE = 10  # треков на странице списка
ARTIST_TRACKS_LIMIT = 200  # сколько треков исполнителя загружать
HAS_FFMPEG = shutil.which("ffmpeg") is not None
SC_LINK = re.compile(r"https?://(?:[a-z0-9-]+\.)?soundcloud\.com/\S+", re.I)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("scbot")

# ---------------------------------------------------------------- база данных
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS tracks(
        id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL,
        title TEXT DEFAULT '', artist TEXT DEFAULT '', duration INTEGER DEFAULT 0,
        file_id TEXT);
    CREATE TABLE IF NOT EXISTS artists(
        id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, name TEXT DEFAULT '',
        tracks INTEGER DEFAULT 0, followers INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS settings(user_id INTEGER PRIMARY KEY, mode TEXT);
    CREATE TABLE IF NOT EXISTS fav(
        user_id INTEGER, track_id INTEGER, PRIMARY KEY(user_id, track_id));
    CREATE TABLE IF NOT EXISTS playlists(
        id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, UNIQUE(user_id, name));
    CREATE TABLE IF NOT EXISTS pl_tracks(
        playlist_id INTEGER, track_id INTEGER, PRIMARY KEY(playlist_id, track_id));
    """
)


def norm_url(url: str) -> str:
    return url.split("?")[0].split("#")[0].rstrip("/")


def upsert_track(url: str, title: str = "", artist: str = "", duration: int = 0) -> int:
    row = db.execute("SELECT id, title FROM tracks WHERE url=?", (url,)).fetchone()
    if row:
        if title and not row["title"]:
            db.execute(
                "UPDATE tracks SET title=?, artist=?, duration=? WHERE id=?",
                (title, artist, duration, row["id"]),
            )
            db.commit()
        return row["id"]
    cur = db.execute(
        "INSERT INTO tracks(url, title, artist, duration) VALUES(?,?,?,?)",
        (url, title, artist, duration),
    )
    db.commit()
    return cur.lastrowid


def get_track(tid: int) -> sqlite3.Row:
    return db.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()


def upsert_artist(url: str, name: str, tracks: int = 0, followers: int = 0) -> int:
    db.execute(
        "INSERT INTO artists(url, name, tracks, followers) VALUES(?,?,?,?) "
        "ON CONFLICT(url) DO UPDATE SET name=excluded.name, tracks=excluded.tracks, "
        "followers=excluded.followers",
        (url, name, tracks, followers),
    )
    db.commit()
    return db.execute("SELECT id FROM artists WHERE url=?", (url,)).fetchone()[0]


def get_mode(uid: int) -> str:
    row = db.execute("SELECT mode FROM settings WHERE user_id=?", (uid,)).fetchone()
    return row[0] if row else "tracks"


def set_mode(uid: int, mode: str) -> None:
    db.execute(
        "INSERT INTO settings(user_id, mode) VALUES(?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode",
        (uid, mode),
    )
    db.commit()


def is_fav(uid: int, tid: int) -> bool:
    return db.execute("SELECT 1 FROM fav WHERE user_id=? AND track_id=?", (uid, tid)).fetchone() is not None


def toggle_fav(uid: int, tid: int) -> bool:
    if is_fav(uid, tid):
        db.execute("DELETE FROM fav WHERE user_id=? AND track_id=?", (uid, tid))
        added = False
    else:
        db.execute("INSERT INTO fav(user_id, track_id) VALUES(?,?)", (uid, tid))
        added = True
    db.commit()
    return added


def user_playlists(uid: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT p.id, p.name, COUNT(pt.track_id) AS c FROM playlists p "
        "LEFT JOIN pl_tracks pt ON pt.playlist_id = p.id "
        "WHERE p.user_id=? GROUP BY p.id ORDER BY p.id",
        (uid,),
    ).fetchall()


def own_playlist(uid: int, plid: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM playlists WHERE id=? AND user_id=?", (plid, uid)).fetchone()


# ---------------------------------------------------------------- списки (очереди)
# Ключ списка: "fav", "pl<id>" (берутся из БД) или "s<hex>" (поиск, треки исполнителя; в памяти).
LISTS: dict[str, list[int]] = {}
TITLES: dict[str, str] = {}
PENDING: dict[int, int] = {}  # user_id -> track_id (0 = просто создать плейлист), ждём название


def new_list(ids: list[int], title: str) -> str:
    key = "s" + secrets.token_hex(3)
    LISTS[key] = ids
    TITLES[key] = title
    while len(LISTS) > 300:
        old = next(iter(LISTS))
        LISTS.pop(old)
        TITLES.pop(old, None)
    return key


def resolve(uid: int, key: str) -> list[int]:
    if key == "fav":
        rows = db.execute("SELECT track_id FROM fav WHERE user_id=? ORDER BY rowid DESC", (uid,)).fetchall()
        return [r[0] for r in rows]
    if key.startswith("pl") and key[2:].isdigit():
        rows = db.execute(
            "SELECT pt.track_id FROM pl_tracks pt JOIN playlists p ON p.id = pt.playlist_id "
            "WHERE p.id=? AND p.user_id=? ORDER BY pt.rowid",
            (int(key[2:]), uid),
        ).fetchall()
        return [r[0] for r in rows]
    return LISTS.get(key, [])


# ---------------------------------------------------------------- клавиатуры и списки
def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def fmt_dur(sec: int) -> str:
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}" if sec else ""


def fmt_num(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def label(t: sqlite3.Row) -> str:
    name = t["title"] or t["url"]
    if t["artist"]:
        name += f" — {t['artist']}"
    d = fmt_dur(t["duration"])
    if d:
        name += f" ({d})"
    return "🎵 " + (name if len(name) <= 60 else name[:59] + "…")


def list_title(uid: int, key: str, n: int) -> str:
    if key == "fav":
        return f"❤️ Избранное: {n} тр."
    if key.startswith("pl") and key[2:].isdigit():
        pl = own_playlist(uid, int(key[2:]))
        name = pl["name"] if pl else "плейлист"
        return f"📁 {name}: {n} тр." if n else f"📁 {name}: пока пусто"
    return TITLES.get(key, "Список")


def render_list(uid: int, key: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    ids = resolve(uid, key)
    pages = max(1, -(-len(ids) // PAGE))
    page = min(max(page, 0), pages - 1)
    b = InlineKeyboardBuilder()
    for off, tid in enumerate(ids[page * PAGE : (page + 1) * PAGE]):
        b.row(btn(label(get_track(tid)), f"p:{key}:{page * PAGE + off}"))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(btn("◀️", f"pg:{key}:{page - 1}"))
        nav.append(btn(f"{page + 1}/{pages}", "noop"))
        if page < pages - 1:
            nav.append(btn("▶️", f"pg:{key}:{page + 1}"))
        b.row(*nav)
    if key.startswith("pl") and key[2:].isdigit():
        b.row(btn("🗑 Удалить плейлист", f"dl:{key[2:]}"))
    return list_title(uid, key, len(ids)), b.as_markup()


def player_kb(uid: int, tid: int, key: str, idx: int, n: int) -> InlineKeyboardMarkup:
    row = []
    if idx > 0:
        row.append(btn("⏮", f"g:{key}:{idx - 1}"))
    row.append(btn("💔" if is_fav(uid, tid) else "❤️", f"f:{tid}:{key}:{idx}"))
    row.append(btn("➕", f"a:{tid}"))
    if idx < n - 1:
        row.append(btn("⏭", f"g:{key}:{idx + 1}"))
    rows = [row]
    if key.startswith("pl"):
        rows.append([btn("➖ Убрать из плейлиста", f"r:{tid}:{key}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


MODE_TRACKS = "🎵 Треки"
MODE_ARTISTS = "👤 Исполнители"
MODE_TEXTS = {MODE_TRACKS, MODE_ARTISTS, "✅ " + MODE_TRACKS, "✅ " + MODE_ARTISTS}


def mode_kb(mode: str) -> ReplyKeyboardMarkup:
    t = ("✅ " if mode == "tracks" else "") + MODE_TRACKS
    a = ("✅ " if mode == "artists" else "") + MODE_ARTISTS
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t), KeyboardButton(text=a)]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Что ищем?",
    )


# ---------------------------------------------------------------- SoundCloud (yt-dlp)
def _entry(e: dict, fallback_url: str = "") -> dict:
    url = e.get("webpage_url") or e.get("url") or fallback_url
    return {
        "url": norm_url(url),
        "title": e.get("title") or "",
        "artist": e.get("uploader") or "",
        "duration": int(e.get("duration") or 0),
    }


def _search_sync(query: str, limit: int = 20) -> list[dict]:
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        t = _entry(e)
        if "soundcloud.com" in t["url"]:
            out.append(t)
    return out


def _artists_sync(query: str, limit: int = 10) -> list[dict]:
    """Поиск исполнителей. Берём у yt-dlp уже готовый client_id SoundCloud
    и обращаемся к поиску пользователей SoundCloud."""
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        ie = ydl.get_info_extractor("Soundcloud")
        ie.initialize()
        # _call_api сам добавляет client_id и обновляет его при ответе 401/403
        data = ie._call_api(
            "https://api-v2.soundcloud.com/search/users",
            "artist-search",
            note="Searching artists",
            query={"q": query, "limit": limit},
            headers=getattr(ie, "_HEADERS", None) or {},
        )
    out = []
    for u in data.get("collection") or []:
        url = u.get("permalink_url")
        if not url or not int(u.get("track_count") or 0):
            continue
        out.append(
            {
                "url": norm_url(url),
                "name": u.get("username") or u.get("full_name") or url.rsplit("/", 1)[-1],
                "tracks": int(u.get("track_count") or 0),
                "followers": int(u.get("followers_count") or 0),
            }
        )
    return out


def _resolve_sync(url: str, limit: int = ARTIST_TRACKS_LIMIT) -> tuple[list[dict], str | None]:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "playlistend": limit,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("entries"):
        return [_entry(e) for e in info["entries"] if e], info.get("title")
    return [_entry(info, url)], None


def _download_sync(url: str, outdir: Path) -> tuple[dict, Path | None]:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bestaudio[ext=mp3]/bestaudio/best",
        "outtmpl": str(outdir / "%(id)s.%(ext)s"),
        "max_filesize": MAX_FILE_BYTES,
    }
    if HAS_FFMPEG:
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = [p for p in outdir.iterdir() if p.is_file() and p.suffix != ".part"]
    return info, (max(files, key=lambda p: p.stat().st_size) if files else None)


_oembed_cache: dict[str, dict] = {}


def slug_title(url: str) -> str:
    return url.rsplit("/", 1)[-1].replace("-", " ")


async def _enrich(session: aiohttp.ClientSession, t: dict) -> None:
    """Если yt-dlp не отдал название или автора, берём их из публичного oEmbed SoundCloud."""
    if t["title"] and t["artist"]:
        return
    data = _oembed_cache.get(t["url"])
    if data is None:
        try:
            async with session.get(
                "https://soundcloud.com/oembed",
                params={"format": "json", "url": t["url"]},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as r:
                data = await r.json() if r.status == 200 else {}
        except Exception:
            data = {}
        _oembed_cache[t["url"]] = data
    t["title"] = t["title"] or data.get("title") or slug_title(t["url"])
    t["artist"] = t["artist"] or data.get("author_name") or ""


async def enrich_all(tracks: list[dict]) -> None:
    async with aiohttp.ClientSession() as s:
        await asyncio.gather(*(_enrich(s, t) for t in tracks))


# ---------------------------------------------------------------- отправка трека
DL_SEM = asyncio.Semaphore(2)


async def send_track(bot: Bot, chat_id: int, uid: int, tid: int, key: str, idx: int, n: int) -> None:
    t = get_track(tid)
    kb = player_kb(uid, tid, key, idx, n)

    if t["file_id"]:  # уже отправляли раньше: повторная отправка мгновенная
        try:
            await bot.send_audio(chat_id, t["file_id"], reply_markup=kb)
            return
        except TelegramBadRequest:
            pass

    if t["duration"] and t["duration"] > MAX_DURATION_MIN * 60:
        await bot.send_message(chat_id, f"Трек длиннее {MAX_DURATION_MIN} мин, не буду его качать.")
        return

    status = await bot.send_message(chat_id, f"⏳ Загружаю: {label(t)}")
    tmp = Path(tempfile.mkdtemp(prefix="scbot_"))
    try:
        async with DL_SEM:
            info, path = await asyncio.to_thread(_download_sync, t["url"], tmp)
        if not path or path.stat().st_size > MAX_FILE_BYTES:
            await bot.send_message(chat_id, "Файл не загрузился или больше 50 МБ (лимит Telegram для ботов).")
            return
        title = info.get("title") or t["title"]
        artist = info.get("uploader") or t["artist"]
        dur = int(info.get("duration") or t["duration"] or 0)
        db.execute("UPDATE tracks SET title=?, artist=?, duration=? WHERE id=?", (title, artist, dur, tid))
        db.commit()

        if path.suffix.lower() in (".mp3", ".m4a"):
            msg = await bot.send_audio(
                chat_id, FSInputFile(path), title=title, performer=artist, duration=dur, reply_markup=kb
            )
            db.execute("UPDATE tracks SET file_id=? WHERE id=?", (msg.audio.file_id, tid))
            db.commit()
        else:  # без ffmpeg формат может быть неподходящим для плеера Telegram
            await bot.send_document(chat_id, FSInputFile(path), caption=f"{title} — {artist}", reply_markup=kb)
    except Exception:
        log.exception("send_track failed for %s", t["url"])
        await bot.send_message(chat_id, "Не удалось загрузить трек 😕 Возможно, он закрыт или недоступен в регионе.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            await status.delete()
        except TelegramBadRequest:
            pass


# ---------------------------------------------------------------- бот
dp = Dispatcher()


class Access(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if ALLOWED and (user is None or user.id not in ALLOWED):
            return None
        return await handler(event, data)


dp.update.outer_middleware(Access())

HELP = (
    "Привет! Я плеер SoundCloud в чате 🎧\n\n"
    "Выберите, что искать, кнопками внизу:\n"
    "🎵 Треки: пишете название, получаете список треков.\n"
    "👤 Исполнители: пишете имя, выбираете исполнителя и видите все его треки.\n\n"
    "Также можно прислать ссылку на трек, плейлист или профиль SoundCloud.\n"
    "Под каждым треком кнопки: ⏮ ❤️ ➕ ⏭\n\n"
    "/track название — разовый поиск треков\n"
    "/artist имя — разовый поиск исполнителя\n"
    "/fav — избранное\n"
    "/lists — плейлисты\n"
    "/newlist название — создать плейлист\n\n"
    "Всё хранится у меня и привязано к вашему Telegram, вход в SoundCloud не нужен."
)


async def send_list(m: Message, uid: int, key: str) -> None:
    text, kb = render_list(uid, key)
    await m.answer(text, reply_markup=kb)


@dp.message(CommandStart())
async def cmd_start(m: Message) -> None:
    await m.answer(HELP, reply_markup=mode_kb(get_mode(m.from_user.id)))


@dp.message(F.text.in_(MODE_TEXTS))
async def on_mode(m: Message) -> None:
    mode = "artists" if MODE_ARTISTS in m.text else "tracks"
    set_mode(m.from_user.id, mode)
    hint = "Напишите имя исполнителя 👤" if mode == "artists" else "Напишите название трека 🎵"
    await m.answer(hint, reply_markup=mode_kb(mode))


@dp.message(Command("cancel"))
async def cmd_cancel(m: Message) -> None:
    PENDING.pop(m.from_user.id, None)
    await m.answer("Ок, отменено.")


@dp.message(Command("track"))
async def cmd_track(m: Message, command: CommandObject) -> None:
    q = (command.args or "").strip()
    if q:
        await handle_search(m, q[:100])
    else:
        await m.answer("Напишите так: /track название")


@dp.message(Command("artist"))
async def cmd_artist(m: Message, command: CommandObject) -> None:
    q = (command.args or "").strip()
    if q:
        await handle_artist_search(m, q[:100])
    else:
        await m.answer("Напишите так: /artist имя")


@dp.message(Command("fav"))
async def cmd_fav(m: Message) -> None:
    uid = m.from_user.id
    if not resolve(uid, "fav"):
        await m.answer("Избранное пусто. Нажмите ❤️ под любым треком.")
        return
    await send_list(m, uid, "fav")


@dp.message(Command("lists"))
async def cmd_lists(m: Message) -> None:
    rows = user_playlists(m.from_user.id)
    b = InlineKeyboardBuilder()
    for r in rows:
        b.row(btn(f"📁 {r['name']} ({r['c']})", f"pl:{r['id']}"))
    b.row(btn("➕ Новый плейлист", "np:0"))
    await m.answer("Ваши плейлисты:" if rows else "Плейлистов пока нет.", reply_markup=b.as_markup())


@dp.message(Command("newlist"))
async def cmd_newlist(m: Message, command: CommandObject) -> None:
    name = (command.args or "").strip()[:50]
    if not name:
        PENDING[m.from_user.id] = 0
        await m.answer("Напишите название плейлиста (или /cancel).")
        return
    await create_playlist(m, m.from_user.id, name, 0)


async def create_playlist(m: Message, uid: int, name: str, tid: int) -> None:
    row = db.execute("SELECT id FROM playlists WHERE user_id=? AND name=?", (uid, name)).fetchone()
    if row:
        plid = row[0]
    else:
        plid = db.execute("INSERT INTO playlists(user_id, name) VALUES(?,?)", (uid, name)).lastrowid
    if tid:
        db.execute("INSERT OR IGNORE INTO pl_tracks(playlist_id, track_id) VALUES(?,?)", (plid, tid))
    db.commit()
    await m.answer(f"Плейлист «{name}» готов" + (", трек добавлен ✅" if tid else ". Открыть: /lists"))


async def handle_search(m: Message, q: str) -> None:
    status = await m.answer("🔎 Ищу треки…")
    try:
        tracks = await asyncio.to_thread(_search_sync, q)
        await enrich_all(tracks)
    except Exception:
        log.exception("search failed")
        await status.edit_text("Поиск не удался, попробуйте позже.")
        return
    if not tracks:
        await status.edit_text("Ничего не нашёл 🤷")
        return
    ids = [upsert_track(**t) for t in tracks]
    key = new_list(ids, f"Треки по запросу «{q}». Нажмите на трек:")
    text, kb = render_list(m.from_user.id, key)
    await status.edit_text(text, reply_markup=kb)


async def handle_artist_search(m: Message, q: str) -> None:
    status = await m.answer("🔎 Ищу исполнителей…")
    try:
        artists = await asyncio.to_thread(_artists_sync, q)
    except Exception:
        log.exception("artist search failed")
        await status.edit_text(
            "Поиск исполнителей сейчас не работает. Пришлите ссылку на профиль SoundCloud, "
            "например soundcloud.com/имя, и я покажу его треки."
        )
        return
    if not artists:
        await status.edit_text("Исполнителей не нашёл 🤷 Попробуйте написать имя иначе.")
        return
    b = InlineKeyboardBuilder()
    for a in artists:
        aid = upsert_artist(a["url"], a["name"], a["tracks"], a["followers"])
        text = f"👤 {a['name']} · {a['tracks']} тр. · {fmt_num(a['followers'])} подп."
        b.row(btn(text if len(text) <= 60 else text[:59] + "…", f"ar:{aid}"))
    await status.edit_text(f"Исполнители по запросу «{q}». Выберите:", reply_markup=b.as_markup())


async def handle_link(m: Message, url: str) -> None:
    status = await m.answer("🔗 Смотрю ссылку…")
    try:
        tracks, title = await asyncio.to_thread(_resolve_sync, norm_url(url))
        await enrich_all(tracks)
    except Exception:
        log.exception("resolve failed")
        await status.edit_text("Не удалось открыть ссылку.")
        return
    if not tracks:
        await status.edit_text("По ссылке ничего не нашлось.")
        return
    ids = [upsert_track(**t) for t in tracks]
    await status.delete()
    if len(ids) == 1:
        await send_track(m.bot, m.chat.id, m.from_user.id, ids[0], "-", 0, 1)
    else:
        key = new_list(ids, f"{title or 'Плейлист'}: {len(ids)} тр.")
        await send_list(m, m.from_user.id, key)


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message) -> None:
    uid = m.from_user.id
    text = m.text.strip()
    if uid in PENDING:
        await create_playlist(m, uid, text[:50], PENDING.pop(uid))
        return
    link = SC_LINK.search(text)
    if link:
        await handle_link(m, link.group(0))
    elif get_mode(uid) == "artists":
        await handle_artist_search(m, text[:100])
    else:
        await handle_search(m, text[:100])


# ---------------------------------------------------------------- кнопки
@dp.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery) -> None:
    await cb.answer()


@dp.callback_query(F.data.startswith("ar:"))
async def cb_artist(cb: CallbackQuery) -> None:
    row = db.execute("SELECT * FROM artists WHERE id=?", (int(cb.data.split(":")[1]),)).fetchone()
    if not row:
        await cb.answer("Исполнитель не найден, повторите поиск.", show_alert=True)
        return
    await cb.answer()
    status = await cb.message.answer(f"⏳ Загружаю треки: {row['name']}…")
    try:
        tracks, _ = await asyncio.to_thread(_resolve_sync, row["url"] + "/tracks")
    except Exception:
        log.exception("artist tracks failed")
        await status.edit_text("Не удалось загрузить треки исполнителя.")
        return
    for t in tracks:
        t["artist"] = t["artist"] or row["name"]
        t["title"] = t["title"] or slug_title(t["url"])
    if not tracks:
        await status.edit_text("У этого исполнителя нет доступных треков.")
        return
    ids = [upsert_track(**t) for t in tracks]
    note = f" (показаны последние {ARTIST_TRACKS_LIMIT})" if len(ids) >= ARTIST_TRACKS_LIMIT else ""
    key = new_list(ids, f"👤 {row['name']}: {len(ids)} тр.{note}")
    text, kb = render_list(cb.from_user.id, key)
    await status.edit_text(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("pg:"))
async def cb_page(cb: CallbackQuery) -> None:
    _, key, page = cb.data.split(":")
    if not resolve(cb.from_user.id, key):
        await cb.answer("Список устарел, повторите поиск.", show_alert=True)
        return
    text, kb = render_list(cb.from_user.id, key, int(page))
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await cb.answer()


@dp.callback_query(F.data.startswith(("p:", "g:")))
async def cb_play(cb: CallbackQuery) -> None:
    _, key, idx = cb.data.split(":")
    idx = int(idx)
    ids = resolve(cb.from_user.id, key)
    if idx >= len(ids):
        await cb.answer("Список устарел, повторите поиск.", show_alert=True)
        return
    await cb.answer()
    await send_track(cb.bot, cb.message.chat.id, cb.from_user.id, ids[idx], key, idx, len(ids))


@dp.callback_query(F.data.startswith("f:"))
async def cb_fav(cb: CallbackQuery) -> None:
    _, tid, key, idx = cb.data.split(":")
    tid, idx = int(tid), int(idx)
    uid = cb.from_user.id
    added = toggle_fav(uid, tid)
    n = len(resolve(uid, key)) or 1
    try:
        await cb.message.edit_reply_markup(reply_markup=player_kb(uid, tid, key, idx, n))
    except TelegramBadRequest:
        pass
    await cb.answer("Добавлено в избранное ❤️" if added else "Убрано из избранного")


@dp.callback_query(F.data.startswith("a:"))
async def cb_add_menu(cb: CallbackQuery) -> None:
    tid = int(cb.data.split(":")[1])
    b = InlineKeyboardBuilder()
    for r in user_playlists(cb.from_user.id):
        b.row(btn(f"📁 {r['name']}", f"ap:{r['id']}:{tid}"))
    b.row(btn("➕ Новый плейлист", f"np:{tid}"))
    await cb.message.answer("Добавить в плейлист:", reply_markup=b.as_markup())
    await cb.answer()


@dp.callback_query(F.data.startswith("ap:"))
async def cb_add(cb: CallbackQuery) -> None:
    _, plid, tid = cb.data.split(":")
    pl = own_playlist(cb.from_user.id, int(plid))
    if not pl:
        await cb.answer("Плейлист не найден", show_alert=True)
        return
    db.execute("INSERT OR IGNORE INTO pl_tracks(playlist_id, track_id) VALUES(?,?)", (pl["id"], int(tid)))
    db.commit()
    await cb.answer(f"Добавлено в «{pl['name']}» ✅")
    try:
        await cb.message.delete()
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("np:"))
async def cb_new_playlist(cb: CallbackQuery) -> None:
    PENDING[cb.from_user.id] = int(cb.data.split(":")[1])
    await cb.message.answer("Напишите название нового плейлиста (или /cancel).")
    await cb.answer()


@dp.callback_query(F.data.startswith("pl:"))
async def cb_open_playlist(cb: CallbackQuery) -> None:
    plid = int(cb.data.split(":")[1])
    if not own_playlist(cb.from_user.id, plid):
        await cb.answer("Плейлист не найден", show_alert=True)
        return
    await send_list(cb.message, cb.from_user.id, f"pl{plid}")
    await cb.answer()


@dp.callback_query(F.data.startswith("r:"))
async def cb_remove(cb: CallbackQuery) -> None:
    _, tid, key = cb.data.split(":")
    if not key[2:].isdigit() or not own_playlist(cb.from_user.id, int(key[2:])):
        await cb.answer("Плейлист не найден", show_alert=True)
        return
    db.execute("DELETE FROM pl_tracks WHERE playlist_id=? AND track_id=?", (int(key[2:]), int(tid)))
    db.commit()
    await cb.answer("Убрано из плейлиста")


@dp.callback_query(F.data.startswith("dl:"))
async def cb_delete_ask(cb: CallbackQuery) -> None:
    plid = cb.data.split(":")[1]
    b = InlineKeyboardBuilder()
    b.row(btn("Да, удалить", f"dy:{plid}"), btn("Отмена", "dn"))
    await cb.message.answer("Удалить плейлист? Сами треки в других местах останутся.", reply_markup=b.as_markup())
    await cb.answer()


@dp.callback_query(F.data.startswith("dy:"))
async def cb_delete(cb: CallbackQuery) -> None:
    plid = int(cb.data.split(":")[1])
    if own_playlist(cb.from_user.id, plid):
        db.execute("DELETE FROM pl_tracks WHERE playlist_id=?", (plid,))
        db.execute("DELETE FROM playlists WHERE id=?", (plid,))
        db.commit()
    await cb.message.edit_text("Плейлист удалён.")
    await cb.answer()


@dp.callback_query(F.data == "dn")
async def cb_cancel(cb: CallbackQuery) -> None:
    await cb.message.delete()
    await cb.answer()


async def main() -> None:
    bot = Bot(BOT_TOKEN)
    await bot.set_my_commands(
        [
            BotCommand(command="track", description="Найти треки"),
            BotCommand(command="artist", description="Найти исполнителя"),
            BotCommand(command="fav", description="Избранное"),
            BotCommand(command="lists", description="Плейлисты"),
            BotCommand(command="newlist", description="Создать плейлист"),
            BotCommand(command="start", description="Помощь"),
        ]
    )
    if not HAS_FFMPEG:
        log.warning("ffmpeg не найден: часть треков может прийти файлом, а не аудио. Установите ffmpeg.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
