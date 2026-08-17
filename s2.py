#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
╔═══════════════════════════════════════════════════════════════════════════╗
║                    AKAZA x Reffer — One-File Edition                       ║
║                                                                            ║
║  Run:  python3 akaza.py                                                   ║
║                                                                            ║
║  Auto-creates venv, installs deps, asks for token/admin on first run.     ║
║  Saves config to config.json — never asks again.                          ║
║                                                                            ║
║  MTProto-only downloads (2GB+ files) · Live dashboard · Multi-archive  ║
╚═══════════════════════════════════════════════════════════════════════════╝
"""

import os
import sys
import subprocess
import json

# ═══════════════════════════════════════════════════════════════════════════
# PART 1: VENV BOOTSTRAP (stdlib only — runs before any imports)
# ═══════════════════════════════════════════════════════════════════════════
CONFIG_FILE = "config.json"
VENV_DIR = "venv"
REQUIREMENTS = [
    "aiogram==3.17.0",
    "aiosqlite==0.20.0",
    "telethon==1.37.0",
    "pyaes==1.6.1",
    "python-dotenv==1.0.1",
    "pyrogram",      # high-speed MTProto download engine
    "tgcrypto",      # C-speed crypto for Pyrogram (big download speed boost)
    "cryptg",        # C-speed crypto for Telethon (faster validation/referrals)
]


def get_venv_python():
    if os.name == 'nt':
        return os.path.join(VENV_DIR, "Scripts", "python.exe")
    return os.path.join(VENV_DIR, "bin", "python")


def ensure_venv():
    if os.path.exists(VENV_DIR):
        return
    print("[*] Creating virtual environment...")
    subprocess.check_call([sys.executable, "-m", "venv", VENV_DIR])
    print("[+] Virtual environment created.")


def ensure_packages():
    venv_python = get_venv_python()
    for pkg in REQUIREMENTS:
        mod = pkg.split("==")[0].replace("-", "_")
        try:
            __import__(mod)
        except ImportError:
            print(f"[*] Installing {pkg} ...")
            subprocess.check_call(
                [venv_python, "-m", "pip", "install", pkg, "-q"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
    print("[+] All dependencies installed.")


def switch_to_venv():
    venv_python = os.path.abspath(get_venv_python())
    if sys.executable != venv_python:
        print("[*] Switching to venv interpreter...")
        os.execv(venv_python, [venv_python] + sys.argv)


def load_or_ask_config():
    bot_token = os.getenv("BOT_TOKEN", "")
    admin_id = os.getenv("ADMIN_ID", "")

    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r') as f:
            cfg = json.load(f)
        bot_token = bot_token or cfg.get("bot_token", "")
        admin_id = admin_id or str(cfg.get("admin_id", ""))

    if not bot_token or bot_token == "YOUR_BOT_TOKEN_HERE":
        bot_token = input("\n🤖 Enter your Bot Token from @BotFather: ").strip()
    if not admin_id:
        admin_id = input("👤 Enter your Telegram User ID (Admin): ").strip()

    if not bot_token or not admin_id:
        print("[-] Bot token and Admin ID are required!")
        sys.exit(1)

    cfg = {
        "bot_token": bot_token,
        "admin_id": int(admin_id),
        "tg_api_id": 33462430,
        "tg_api_hash": "c55be1d2cb63e058d9c64bae4f0c4ec3"
    }
    with open(CONFIG_FILE, 'w') as f:
        json.dump(cfg, f, indent=2)
    print(f"[+] Config saved to {CONFIG_FILE} — you won't be asked again.\n")
    return cfg


# Run bootstrap
ensure_venv()
switch_to_venv()
ensure_packages()

cfg = load_or_ask_config()
os.environ["BOT_TOKEN"] = cfg["bot_token"]
os.environ["ADMIN_ID"] = str(cfg["admin_id"])
os.environ["TG_API_ID"] = str(cfg["tg_api_id"])
os.environ["TG_API_HASH"] = cfg["tg_api_hash"]


# ═══════════════════════════════════════════════════════════════════════════
# PART 2: FULL BOT CODE
# ═══════════════════════════════════════════════════════════════════════════
import asyncio
import io
import shutil
import hashlib
import struct
import zipfile
import logging
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse, parse_qs
from typing import Optional, Dict, Any, List, Tuple

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

from pyaes import AESModeOfOperationECB as _AES_ECB
from telethon import TelegramClient
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import StartBotRequest

# ═══════════════════════════════════════════════════════════════════════════
# CONFIG
# ═══════════════════════════════════════════════════════════════════════════
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
TG_API_ID = int(os.environ["TG_API_ID"])
TG_API_HASH = os.environ["TG_API_HASH"]

FORCE_JOIN_CHANNEL = os.getenv("FORCE_JOIN_CHANNEL", "").strip()

SESSION_TIMEOUT = 15
PAGE_SIZE = 8
MAX_FILE_SIZE = 2 * 1024 * 1024 * 1024  # 2GB

DB_PATH = "akaza_database.db"
TDATA_STORAGE = "tdata_storage"
GLOBAL_TDATA_DIR = "global_tdata"
TEMP_DIR = "temp_uploads"

REFERRAL_LIMITS = {"free": 5, "premium": 15, "premium_plus": 999_999}
GLOBAL_USE_LIMITS = {"free": 1, "premium": 3, "premium_plus": 999_999}

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════
# MTProto CLIENT (shared for downloads + referrals)
# ═══════════════════════════════════════════════════════════════════════════
_mtproto_client: Optional[TelegramClient] = None


async def get_mtproto_client() -> TelegramClient:
    global _mtproto_client
    if _mtproto_client is None:
        raise RuntimeError("MTProto client not initialized.")
    return _mtproto_client


async def init_mtproto():
    global _mtproto_client
    _mtproto_client = TelegramClient(
        MemorySession(), TG_API_ID, TG_API_HASH,
        timeout=30, connection_retries=3, retry_delay=1
    )
    await _mtproto_client.start(bot_token=BOT_TOKEN)
    logger.info("MTProto client connected (unlimited file size)")


# ═══════════════════════════════════════════════════════════════════════════
# FSM STATES
# ═══════════════════════════════════════════════════════════════════════════
class AdminState(StatesGroup):
    waiting_link_name = State()
    waiting_link_url = State()
    waiting_broadcast = State()
    waiting_fwd_broadcast = State()
    waiting_ban_id = State()
    waiting_unban_id = State()
    waiting_settier = State()
    waiting_global_tdata = State()


class UserState(StatesGroup):
    waiting_tdata_choice = State()
    waiting_tdata_upload = State()
    waiting_user_link_name = State()
    waiting_user_link_url = State()


# ═══════════════════════════════════════════════════════════════════════════
# TDATA CRYPTO
# ═══════════════════════════════════════════════════════════════════════════
_DC_IPS = {
    1: "149.154.175.53", 2: "149.154.167.51",
    3: "149.154.175.100", 4: "149.154.167.91", 5: "91.108.56.130"
}


def _aes_ige_decrypt(data, key, iv):
    aes = _AES_ECB(key)
    bs = 16
    iv1, iv2 = iv[:bs], iv[bs:]
    out = bytearray()
    for i in range(0, len(data), bs):
        block = data[i:i+bs]
        xored = bytes(a ^ b for a, b in zip(block, iv2))
        dec = aes.decrypt(xored)
        plain = bytes(a ^ b for a, b in zip(dec, iv1))
        out.extend(plain)
        iv1, iv2 = block, plain
    return bytes(out)


def _tdata_local_key(salt, passcode=b''):
    h = hashlib.sha512(salt + passcode + salt).digest()
    return hashlib.pbkdf2_hmac('sha512', h, salt, 1 if not passcode else 100000, dklen=256)


def _tdata_read_qt_bytes(s):
    l = struct.unpack('>i', s.read(4))[0]
    return b'' if l < 0 else s.read(l)


def _tdata_prepare_aes(ak, mk):
    x = 8
    a = hashlib.sha1(mk[:16]+ak[x:x+32]).digest()
    b = hashlib.sha1(ak[x+32:x+48]+mk[:16]+ak[x+48:x+64]).digest()
    c = hashlib.sha1(ak[x+64:x+96]+mk[:16]).digest()
    d = hashlib.sha1(mk[:16]+ak[x+96:x+128]).digest()
    return a[:8]+b[8:20]+c[4:16], a[8:20]+b[:8]+c[16:20]+d[:8]


def _tdata_decrypt(enc, lk):
    if len(enc) <= 16 or len(enc) % 16 != 0:
        raise ValueError("Bad size")
    mk, ed = enc[:16], enc[16:]
    k, iv = _tdata_prepare_aes(lk, mk)
    dec = _aes_ige_decrypt(ed, k, iv)
    if hashlib.sha1(dec).digest()[:16] != mk:
        raise ValueError("Bad decrypt key")
    dl = struct.unpack('<I', dec[:4])[0]
    return dec[4:4+dl]


def _tdata_read_file(fp):
    with open(fp, 'rb') as f:
        f.read(8)
        d = f.read()
        return d[:-16]


def parse_tdata_session(tdata_path: str):
    raw = _tdata_read_file(os.path.join(tdata_path, "key_datas"))
    s = io.BytesIO(raw)
    salt = _tdata_read_qt_bytes(s)
    key_enc = _tdata_read_qt_bytes(s)
    local_key = _tdata_local_key(salt)
    actual_key = _tdata_decrypt(key_enc, local_key)
    mtp_file = None
    for f in os.listdir(tdata_path):
        if f.lower().startswith("d877f783d5d3ef8c") and f.endswith("s") and not os.path.isdir(os.path.join(tdata_path, f)):
            mtp_file = os.path.join(tdata_path, f)
            break
    if not mtp_file:
        raise FileNotFoundError("MTP data file not found")
    mtp_raw = _tdata_read_file(mtp_file)
    mtp_enc = _tdata_read_qt_bytes(io.BytesIO(mtp_raw))
    mtp_dec = _tdata_decrypt(mtp_enc, actual_key)
    ms = io.BytesIO(mtp_dec)
    if struct.unpack('>i', ms.read(4))[0] != 75:
        raise ValueError("Bad block ID")
    mtp_auth = _tdata_read_qt_bytes(ms)
    ms2 = io.BytesIO(mtp_auth)
    first = struct.unpack('>i', ms2.read(4))[0]
    if first == -1:
        ms2.read(4)
        user_id = struct.unpack('>q', ms2.read(8))[0]
        main_dc = struct.unpack('>i', ms2.read(4))[0]
    else:
        main_dc = first
        user_id = struct.unpack('>i', ms2.read(4))[0]
    count = struct.unpack('>i', ms2.read(4))[0]
    dc_keys = {}
    for _ in range(min(count, 5)):
        dc_id = struct.unpack('>i', ms2.read(4))[0]
        key = ms2.read(256)
        if len(key) == 256:
            dc_keys[dc_id] = key
    return main_dc, user_id, dc_keys


def parse_referral_link(raw_link: str):
    if not raw_link:
        return None, None
    raw_link = raw_link.strip()
    bot_username, start_param = None, ""
    if "t.me/" in raw_link or "telegram.me/" in raw_link:
        parsed = urlparse(raw_link)
        bot_username = parsed.path.strip("/")
        qs = parse_qs(parsed.query)
        if "start" in qs:
            start_param = qs["start"][0]
    else:
        clean = raw_link.replace("@", "").strip()
        if "?start=" in clean:
            parts = clean.split("?start=")
            bot_username, start_param = parts[0], parts[1]
        elif " " in clean:
            parts = clean.split(" ", 1)
            bot_username, start_param = parts[0], parts[1]
        else:
            bot_username = clean
    if bot_username:
        bot_username = bot_username.replace("@", "").strip()
    return bot_username, start_param


# ═══════════════════════════════════════════════════════════════════════════
# DOWNLOAD DASHBOARD (MTProto only — Telethon, up to 2GB)
# ═══════════════════════════════════════════════════════════════════════════
def progress_bar(percent: float, width: int = 18) -> str:
    filled = int(width * percent / 100)
    empty = width - filled
    return "█" * filled + "░" * empty


def fmt_time(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    elif seconds < 3600:
        m = int(seconds // 60)
        s = int(seconds % 60)
        return f"{m}m {s}s"
    else:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        return f"{h}h {m}m"


def fmt_size(bytes_val: int) -> str:
    for unit in ['B', 'KB', 'MB', 'GB']:
        if bytes_val < 1024:
            return f"{bytes_val:.1f}{unit}"
        bytes_val /= 1024
    return f"{bytes_val:.1f}TB"


# ─── High-speed parallel MTProto download engine (Pyrogram) ────────────────
# Direct port of AKAZA X PROXY's proven multi-session downloader:
#   * multiple media sessions straight to the file's DC (exported auth)
#   * chunk-stealing queue shared by all workers
#   * 1MB chunks written with positioned writes
#   * FloodWait-aware retries + sequential fallback
# 100% MTProto — no Bot API file downloads anywhere.
try:
    from pyrogram import Client as PyroClient, raw as pyro_raw
    from pyrogram.file_id import FileId as PyroFileId, FileType as PyroFileType
    from pyrogram.session import Auth as PyroAuth, Session as PyroSession
    from pyrogram.errors import FloodWait as PyroFloodWait
    PYROGRAM_AVAILABLE = True
except Exception:
    PYROGRAM_AVAILABLE = False
    PyroClient = pyro_raw = PyroFileId = PyroFileType = PyroAuth = PyroSession = None
    PyroFloodWait = type("FloodWait", (Exception,), {})

PYRO_PARALLEL_SESSIONS = max(1, int(os.getenv("DL_SESSIONS", "4")))     # media sessions to the file's DC
PYRO_PARALLEL_PER_SESSION = max(1, int(os.getenv("DL_WORKERS", "4")))   # chunk workers per session
PYRO_CHUNK_SIZE = 1024 * 1024                                           # 1MB chunks (proven in AKAZA X PROXY)
PYRO_SLEEP_THRESHOLD = max(0, int(os.getenv("DL_SLEEP_THRESHOLD", "60")))

_pyro_client: Optional["PyroClient"] = None


async def init_pyro():
    """Start the Pyrogram download client (bot token, in-memory session)."""
    global _pyro_client
    if not PYROGRAM_AVAILABLE:
        raise RuntimeError("pyrogram/tgcrypto not installed")
    _pyro_client = PyroClient(
        name="akaza_dl",
        api_id=TG_API_ID,
        api_hash=TG_API_HASH,
        bot_token=BOT_TOKEN,
        in_memory=True,
        no_updates=True,
        workers=8,
        max_concurrent_transmissions=4,
    )
    await _pyro_client.start()
    logger.info("Pyrogram download client connected (high-speed engine)")


def _write_chunk(fd: int, data: bytes, offset: int):
    """Positioned write (os.pwrite on Unix, seek+write fallback on Windows)."""
    if hasattr(os, "pwrite"):
        os.pwrite(fd, data, offset)
    else:
        os.lseek(fd, offset, os.SEEK_SET)
        os.write(fd, data)


async def _open_media_session(client: "PyroClient", dc_id: int):
    """Open a media session for parallel upload.GetFile requests (AKAZA X PROXY port)."""
    home_dc = await client.storage.dc_id()
    test_mode = await client.storage.test_mode()
    if dc_id == home_dc:
        auth_key = await client.storage.auth_key()
    else:
        auth_key = await PyroAuth(client, dc_id, test_mode).create()
    session = PyroSession(client, dc_id, auth_key, test_mode, is_media=True)
    await session.start()
    if dc_id != home_dc:
        exported = await client.invoke(
            pyro_raw.functions.auth.ExportAuthorization(dc_id=dc_id)
        )
        await session.invoke(
            pyro_raw.functions.auth.ImportAuthorization(
                id=exported.id, bytes=exported.bytes
            )
        )
    return session


async def _pyro_parallel_download(client, message, out_path: str, file_size: int,
                                  progress_cb=None) -> str:
    """Download document chunks concurrently across media sessions (AKAZA X PROXY port)."""
    if pyro_raw is None or PyroFileId is None:
        raise RuntimeError("Pyrogram raw media API unavailable")
    media = message.document or getattr(message, "video", None)
    if media is None:
        raise RuntimeError("message has no document media")
    file_id = PyroFileId.decode(media.file_id)
    supported = (
        PyroFileType.DOCUMENT, PyroFileType.VIDEO, PyroFileType.AUDIO,
        PyroFileType.ANIMATION, PyroFileType.VOICE, PyroFileType.VIDEO_NOTE,
    )
    if file_id.file_type not in supported:
        raise RuntimeError("unsupported media type")

    location = pyro_raw.types.InputDocumentFileLocation(
        id=file_id.media_id,
        access_hash=file_id.access_hash,
        file_reference=file_id.file_reference,
        thumb_size=file_id.thumbnail_size or "",
    )
    total_chunks = max(1, (file_size + PYRO_CHUNK_SIZE - 1) // PYRO_CHUNK_SIZE)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "wb") as fh:
        fh.truncate(file_size)
    fd = os.open(out_path, os.O_WRONLY)
    sessions = []
    next_idx = 0
    downloaded = 0
    last_progress = 0
    idx_lock = asyncio.Lock()
    write_lock = asyncio.Lock()

    async def next_chunk():
        nonlocal next_idx
        async with idx_lock:
            if next_idx >= total_chunks:
                return None
            idx = next_idx
            next_idx += 1
            return idx

    async def fetch(session, offset):
        attempts = 0
        while True:
            attempts += 1
            try:
                response = await session.invoke(
                    pyro_raw.functions.upload.GetFile(
                        location=location, offset=offset, limit=PYRO_CHUNK_SIZE
                    ),
                    sleep_threshold=PYRO_SLEEP_THRESHOLD,
                )
            except Exception as exc:
                if PyroFloodWait and isinstance(exc, PyroFloodWait) and attempts < 5:
                    await asyncio.sleep(float(getattr(exc, "value", 5)))
                    continue
                raise
            if isinstance(response, pyro_raw.types.upload.FileCdnRedirect):
                raise RuntimeError("CDN redirect")
            if not isinstance(response, pyro_raw.types.upload.File):
                raise RuntimeError(
                    f"unexpected GetFile response: {type(response).__name__}"
                )
            return response.bytes

    async def worker(session):
        nonlocal downloaded, last_progress
        while True:
            idx = await next_chunk()
            if idx is None:
                return
            chunk = await fetch(session, idx * PYRO_CHUNK_SIZE)
            async with write_lock:
                _write_chunk(fd, chunk, idx * PYRO_CHUNK_SIZE)
                downloaded += len(chunk)
                if progress_cb is not None and (
                    downloaded - last_progress >= 2 * PYRO_CHUNK_SIZE
                    or downloaded >= file_size
                ):
                    last_progress = downloaded
                    await progress_cb(downloaded, file_size)

    try:
        file_id_dc = file_id.dc_id
        opened = await asyncio.gather(
            *[_open_media_session(client, file_id_dc)
              for _ in range(PYRO_PARALLEL_SESSIONS)],
            return_exceptions=True
        )
        for r in opened:
            if isinstance(r, Exception):
                logger.warning("[DL] Media session unavailable: %s", r)
            else:
                sessions.append(r)
        if not sessions:
            raise RuntimeError("no media sessions available")
        tasks = [
            asyncio.create_task(worker(session))
            for session in sessions
            for _ in range(PYRO_PARALLEL_PER_SESSION)
        ]
        try:
            await asyncio.gather(*tasks)
        except Exception:
            for task in tasks:
                task.cancel()
            raise
    finally:
        os.close(fd)
        for session in sessions:
            try:
                await session.stop()
            except Exception:
                pass
    if file_size and os.path.getsize(out_path) != file_size:
        raise RuntimeError(
            f"Incomplete download: got {os.path.getsize(out_path):,} "
            f"of {file_size:,} bytes"
        )
    return out_path


async def mtproto_download_with_progress(message: Message, destination_path: str, status_msg: Message) -> Tuple[bool, str]:
    """Download via the Pyrogram high-speed MTProto engine (AKAZA X PROXY port).
    Parallel multi-session engine for files >= 10MB, sequential otherwise.
    No Bot API downloads are used anywhere."""
    try:
        if _pyro_client is None:
            return False, "Pyrogram download client not initialized"

        # Fetch the message through MTProto (Pyrogram) to get its media
        pyro_msg = await _pyro_client.get_messages(message.chat.id, message.message_id)
        if not pyro_msg or not (pyro_msg.document or getattr(pyro_msg, "video", None)):
            return False, "Message has no media (MTProto)"

        media = pyro_msg.document or pyro_msg.video
        file_size = media.file_size or 0
        total_workers = PYRO_PARALLEL_SESSIONS * PYRO_PARALLEL_PER_SESSION

        start_time = time.time()
        last_update = start_time

        async def _dl_progress(current, total):
            nonlocal last_update
            now = time.time()
            if now - last_update < 2 and current < total:
                return
            last_update = now
            pct = current / total * 100 if total else 0
            elapsed = now - start_time
            speed = current / elapsed if elapsed > 0 else 0
            eta = (total - current) / speed if speed > 0 else 0
            bar = progress_bar(pct)
            try:
                await status_msg.edit_text(
                    f"⏳ <b>MTProto Parallel Download ({total_workers} workers)</b>\n\n"
                    f"{bar} <b>{pct:.1f}%</b>\n\n"
                    f"📦 {fmt_size(current)} / {fmt_size(total)}\n"
                    f"🚀 {fmt_size(speed)}/s\n"
                    f"⏱️ ETA: {fmt_time(eta)}\n\n"
                    f"<i>Pyrogram engine — 2GB+ supported</i>",
                    parse_mode="HTML"
                )
            except Exception:
                pass

        # Parallel engine needs a known size to partition chunks
        used_parallel = False
        if file_size and file_size >= 10 * 1024 * 1024:
            try:
                await _pyro_parallel_download(
                    _pyro_client, pyro_msg, destination_path, file_size,
                    progress_cb=_dl_progress,
                )
                used_parallel = True
            except Exception as parallel_error:
                logger.warning("[DL] Parallel engine failed; falling back: %s", parallel_error)

        if not used_parallel:
            await _pyro_client.download_media(
                message=pyro_msg,
                file_name=destination_path,
                progress=_dl_progress,
            )

        if file_size and os.path.getsize(destination_path) != file_size:
            return False, (f"Size mismatch: got {os.path.getsize(destination_path):,} "
                           f"of {file_size:,} bytes")

        elapsed = time.time() - start_time
        speed = file_size / elapsed if elapsed > 0 and file_size else 0
        try:
            await status_msg.edit_text(
                f"✅ <b>Download Complete!</b>\n\n"
                f"📦 {fmt_size(file_size)} via MTProto ({'parallel' if used_parallel else 'sequential'})\n"
                f"🚀 Avg: {fmt_size(speed)}/s\n"
                f"⏱️ Time: {fmt_time(elapsed)}\n\n"
                f"🔍 Now extracting & scanning sessions...",
                parse_mode="HTML"
            )
        except Exception:
            pass
        return True, ""

    except Exception as e:
        return False, str(e)[:300]


# ═══════════════════════════════════════════════════════════════════════════
# ARCHIVE EXTRACTION (.zip .rar .7z .tar .tar.gz)
# ═══════════════════════════════════════════════════════════════════════════
def extract_archive(archive_path: str, extract_dir: str) -> Tuple[bool, str]:
    ext = os.path.splitext(archive_path)[1].lower()
    if archive_path.lower().endswith('.tar.gz') or archive_path.lower().endswith('.tgz'):
        ext = '.tar.gz'

    try:
        if ext == '.zip':
            with zipfile.ZipFile(archive_path, 'r') as zf:
                zf.extractall(extract_dir)
            return True, ""
        elif ext in ('.rar', '.r00', '.r01'):
            import rarfile
            with rarfile.RarFile(archive_path) as rf:
                rf.extractall(extract_dir)
            return True, ""
        elif ext == '.7z':
            try:
                import py7zr
                with py7zr.SevenZipFile(archive_path, mode='r') as sz:
                    sz.extractall(extract_dir)
                return True, ""
            except ImportError:
                return False, ".7z requires 'py7zr'. Install: pip install py7zr"
        elif ext in ('.tar', '.tar.gz'):
            import tarfile
            mode = 'r:gz' if ext == '.tar.gz' else 'r'
            with tarfile.open(archive_path, mode) as tf:
                tf.extractall(extract_dir)
            return True, ""
        else:
            return False, f"Unsupported format '{ext}'. Use: .zip .rar .7z .tar .tar.gz"
    except Exception as e:
        err = str(e)
        if "unrar" in err.lower() or "tool" in err.lower():
            return False, "RAR extraction requires 'unrar' or 'unrar-free' installed on the system."
        return False, f"Extraction error: {err[:200]}"


def find_all_tdata_dirs(base_path: str) -> List[str]:
    found = []
    for root, dirs, files in os.walk(base_path):
        if 'key_datas' not in files:
            continue
        has_mtp = any(
            f.lower().startswith('d877f783d5d3ef8c') and f.endswith('s')
            for f in files if not os.path.isdir(os.path.join(root, f))
        )
        if has_mtp:
            found.append(root)
    return found


# ═══════════════════════════════════════════════════════════════════════════
# SESSION VALIDATION
# ═══════════════════════════════════════════════════════════════════════════
# Errors that mean the session is REALLY dead (revoked / banned) — no retry.
_DEAD_AUTH_ERRORS = (
    "AUTH_KEY_UNREGISTERED", "SESSION_REVOKED", "USER_DEACTIVATED",
    "AUTH_KEY_INVALID", "SESSION_EXPIRED", "AUTH_KEY_PERM_EMPTY",
    "USER_BANNED_IN_CHANNEL", "PHONE_NUMBER_BANNED",
)
# How many sessions are checked against Telegram at the same time.
# (Unlimited parallel validation self-floods the connection and turns
#  VALID sessions into false DEAD results.)
VALIDATE_CONCURRENCY = max(1, int(os.getenv("VALIDATE_CONCURRENCY", "8")))
VALIDATE_RETRIES = max(0, int(os.getenv("VALIDATE_RETRIES", "2")))


async def validate_tdata_session(tdata_path: str, timeout: int = SESSION_TIMEOUT) -> dict:
    try:
        main_dc, user_id, dc_keys = parse_tdata_session(tdata_path)
        if not dc_keys:
            return {"status": "DEAD", "error": "No auth keys"}
        # Try EVERY stored DC key (main DC first) — a valid session must not
        # die just because one DC connection hiccuped.
        dc_order = ([main_dc] if main_dc in dc_keys else []) + \
                   [d for d in dc_keys.keys() if d != main_dc]
        last_err = "Session expired"
        for dc_id in dc_order:
            ip = _DC_IPS.get(dc_id, f"149.154.167.{50+dc_id*2}")
            for attempt in range(VALIDATE_RETRIES + 1):
                sess = MemorySession()
                sess.set_dc(dc_id, ip, 443)
                sess.auth_key = AuthKey(dc_keys[dc_id])
                client = TelegramClient(sess, TG_API_ID, TG_API_HASH,
                                        timeout=timeout, connection_retries=3,
                                        retry_delay=1, flood_sleep_threshold=90)
                try:
                    await asyncio.wait_for(client.connect(), timeout=timeout)
                    auth = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
                    if not auth:
                        await client.disconnect()
                        last_err = "Not authorized (session revoked)"
                        break  # revoked — retrying won't help
                    me = await asyncio.wait_for(client.get_me(), timeout=timeout)
                    if not me:
                        await client.disconnect()
                        return {"status": "DEAD", "error": "get_me returned None"}
                    if getattr(me, 'deleted', False):
                        await client.disconnect()
                        return {"status": "FROZEN", "error": "Account deleted"}
                    # Minimal check only: VALID identity, nothing else scanned.
                    await client.disconnect()
                    return {
                        "status": "VALID", "dc": dc_id, "user_id": me.id,
                        "username": f"@{me.username}" if me.username else "",
                        "phone": f"+{me.phone}" if me.phone else "",
                        "first_name": me.first_name or "", "last_name": me.last_name or "",
                    }
                except Exception as e:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    # TimeoutError has an EMPTY str() — use the class name so
                    # network timeouts are retried instead of reported as DEAD.
                    err_str = str(e).strip() or type(e).__name__
                    upper = err_str.upper()
                    if any(k in upper for k in _DEAD_AUTH_ERRORS):
                        return {"status": "DEAD", "error": err_str[:120]}
                    last_err = err_str[:120]
                    if attempt < VALIDATE_RETRIES:
                        await asyncio.sleep(2 * (attempt + 1))
                        continue
        return {"status": "DEAD", "error": last_err}
    except Exception as e:
        return {"status": "ERROR", "error": (str(e).strip() or type(e).__name__)[:120]}


async def validate_batch(tdata_paths: List[str], timeout: int = SESSION_TIMEOUT) -> List[dict]:
    sem = asyncio.Semaphore(VALIDATE_CONCURRENCY)

    async def _one(p: str) -> dict:
        async with sem:
            return await validate_tdata_session(p, timeout)

    results = await asyncio.gather(
        *[_one(p) for p in tdata_paths],
        return_exceptions=True
    )
    out = []
    for path, result in zip(tdata_paths, results):
        if isinstance(result, Exception):
            out.append({"path": path, "status": "ERROR",
                        "error": (str(result).strip() or type(result).__name__)[:120]})
        else:
            out.append({"path": path, **result})
    return out


# ═══════════════════════════════════════════════════════════════════════════
# REFERRAL EXECUTION
# ═══════════════════════════════════════════════════════════════════════════
async def execute_referral(tdata_path: str, bot_username: str, start_param: str,
                           timeout: int = SESSION_TIMEOUT) -> dict:
    try:
        main_dc, user_id, dc_keys = parse_tdata_session(tdata_path)
        if not dc_keys:
            return {"success": False, "error": "No auth keys"}
        # Try EVERY stored DC key (main DC first), same as the validator.
        dc_order = ([main_dc] if main_dc in dc_keys else []) + \
                   [d for d in dc_keys.keys() if d != main_dc]
        for dc_id in dc_order:
            ip = _DC_IPS.get(dc_id, f"149.154.167.{50+dc_id*2}")
            sess = MemorySession()
            sess.set_dc(dc_id, ip, 443)
            sess.auth_key = AuthKey(dc_keys[dc_id])
            client = TelegramClient(sess, TG_API_ID, TG_API_HASH,
                                    timeout=timeout, connection_retries=3,
                                    retry_delay=1, flood_sleep_threshold=90)
            try:
                await asyncio.wait_for(client.connect(), timeout=timeout)
                auth = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
                if not auth:
                    await client.disconnect()
                    continue
                if FORCE_JOIN_CHANNEL:
                    try:
                        await asyncio.wait_for(client(JoinChannelRequest(FORCE_JOIN_CHANNEL)), timeout=10)
                    except Exception:
                        pass
                bot_entity = await client.get_input_entity(bot_username)
                await asyncio.wait_for(
                    client(StartBotRequest(bot=bot_entity, peer=bot_entity, start_param=start_param or "")),
                    timeout=10
                )
                await client.disconnect()
                return {"success": True}
            except Exception as e:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                err_str = str(e).strip()
                if not err_str:
                    await asyncio.sleep(2)
                    continue
                try:
                    sess2 = MemorySession()
                    sess2.set_dc(dc_id, ip, 443)
                    sess2.auth_key = AuthKey(dc_keys[dc_id])
                    client2 = TelegramClient(sess2, TG_API_ID, TG_API_HASH, timeout=timeout)
                    await client2.connect()
                    cmd = f"/start {start_param}".strip() if start_param else "/start"
                    await client2.send_message(bot_username, cmd)
                    await client2.disconnect()
                    return {"success": True}
                except Exception:
                    pass
                return {"success": False, "error": err_str[:120]}
        return {"success": False, "error": "Failed to execute referral"}
    except Exception as e:
        return {"success": False, "error": str(e)[:120]}


# ═══════════════════════════════════════════════════════════════════════════
# MULTI-SESSION ARCHIVE PROCESSOR
# ═══════════════════════════════════════════════════════════════════════════
async def process_archive_sessions(archive_path: str, added_by: int, status_msg: Message) -> dict:
    extract_dir = archive_path.rsplit('.', 1)[0] + "_extracted"
    os.makedirs(extract_dir, exist_ok=True)

    ok, err = extract_archive(archive_path, extract_dir)
    if not ok:
        shutil.rmtree(extract_dir, ignore_errors=True)
        return {"total": 0, "valid": 0, "dead": 0, "sessions": [], "error": err}

    tdata_dirs = find_all_tdata_dirs(extract_dir)
    if not tdata_dirs:
        shutil.rmtree(extract_dir, ignore_errors=True)
        return {"total": 0, "valid": 0, "dead": 0, "sessions": [], "error": "No tdata sessions found in archive"}

    total_dirs = len(tdata_dirs)
    await status_msg.edit_text(
        f"🔍 <b>Found {total_dirs} potential sessions</b>\n"
        f"⚡ Validating in parallel... Please wait.",
        parse_mode="HTML"
    )

    results = await validate_batch(tdata_dirs)
    valid_sessions = []
    dead_count = 0
    dead_reasons = {}  # reason -> count (so nothing fails silently)

    for item in results:
        path = item["path"]
        status = item.get("status")
        if status == "VALID":
            ts = int(time.time())
            safe_name = f"sess_{item['user_id']}_{ts}"
            global_path = os.path.join(GLOBAL_TDATA_DIR, safe_name)
            counter = 0
            while os.path.exists(global_path):
                counter += 1
                global_path = os.path.join(GLOBAL_TDATA_DIR, f"{safe_name}_{counter}")
            try:
                shutil.move(path, global_path)
            except Exception:
                shutil.copytree(path, global_path)
            sid = await db.add_global_tdata(global_path, item, added_by)
            valid_sessions.append({"id": sid, **item})
            logger.info("[Check] VALID: %s (user %s)", os.path.basename(path), item.get("user_id"))
        else:
            dead_count += 1
            reason = item.get("error") or status or "unknown"
            dead_reasons[reason] = dead_reasons.get(reason, 0) + 1
            # NOTHING is silent — every rejected session is logged with its reason
            logger.info("[Check] %s: %s — %s", status, os.path.basename(path), reason)

    shutil.rmtree(extract_dir, ignore_errors=True)
    return {
        "total": total_dirs, "valid": len(valid_sessions),
        "dead": dead_count, "sessions": valid_sessions,
        "dead_reasons": dead_reasons
    }


# ═══════════════════════════════════════════════════════════════════════════
# DATABASE
# ═══════════════════════════════════════════════════════════════════════════
class Database:
    def __init__(self, path: str):
        self.path = path

    async def init(self):
        os.makedirs(TDATA_STORAGE, exist_ok=True)
        os.makedirs(GLOBAL_TDATA_DIR, exist_ok=True)
        os.makedirs(TEMP_DIR, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
                    tier TEXT DEFAULT 'free', referral_count INTEGER DEFAULT 0,
                    global_uses_today INTEGER DEFAULT 0, last_reset_date TEXT DEFAULT '',
                    banned INTEGER DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS referral_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, url TEXT,
                    bot_username TEXT, start_param TEXT, added_by INTEGER,
                    active INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
                    referral_link_id INTEGER, target_bot_username TEXT UNIQUE,
                    start_param TEXT, global_session_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS global_tdata (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, file_path TEXT UNIQUE,
                    main_dc INTEGER, tg_user_id INTEGER, tg_username TEXT, tg_phone TEXT,
                    tg_first_name TEXT, tg_last_name TEXT, has_2fa TEXT, is_premium INTEGER,
                    channels INTEGER, groups INTEGER, stars INTEGER,
                    status TEXT DEFAULT 'valid', last_checked TIMESTAMP, added_by INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            await db.commit()
            cur = await db.execute("SELECT COUNT(*) FROM referral_links")
            if (await cur.fetchone())[0] == 0:
                await db.execute(
                    "INSERT INTO referral_links (name, url, bot_username, start_param, added_by) VALUES (?,?,?,?,?)",
                    ("Default Referral", "https://t.me/MyReferrall_bot?start=5944410248",
                     "MyReferrall_bot", "5944410248", ADMIN_ID)
                )
                await db.commit()

    async def get_user(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def register_user(self, user_id: int, username: str, first_name: str):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT OR IGNORE INTO users (user_id, username, first_name, last_reset_date) VALUES (?,?,?,?)",
                (user_id, username, first_name, datetime.now().strftime("%Y-%m-%d"))
            )
            await db.commit()

    async def reset_daily_limits_if_needed(self, user_id: int):
        today = datetime.now().strftime("%Y-%m-%d")
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT last_reset_date FROM users WHERE user_id=?", (user_id,))
            row = await cur.fetchone()
            if row and row[0] != today:
                await db.execute(
                    "UPDATE users SET global_uses_today=0, last_reset_date=? WHERE user_id=?",
                    (today, user_id)
                )
                await db.commit()

    async def increment_global_use(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET global_uses_today=global_uses_today+1 WHERE user_id=?", (user_id,))
            await db.commit()

    async def get_links(self, active_only: bool = True, user_id: int = None):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            if user_id is not None:
                cur = await db.execute("SELECT * FROM referral_links WHERE added_by=? ORDER BY id DESC", (user_id,))
            elif active_only:
                cur = await db.execute("SELECT * FROM referral_links WHERE active=1 ORDER BY id DESC")
            else:
                cur = await db.execute("SELECT * FROM referral_links ORDER BY id DESC")
            return [dict(r) for r in await cur.fetchall()]

    async def get_links_paginated(self, page: int = 0, per_page: int = PAGE_SIZE, user_id: int = None):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            offset = page * per_page
            if user_id is not None:
                where, args = "WHERE added_by=?", (user_id, per_page, offset)
            else:
                where, args = "", (per_page, offset)
            cur = await db.execute(f"SELECT * FROM referral_links {where} ORDER BY id DESC LIMIT ? OFFSET ?", args)
            rows = [dict(r) for r in await cur.fetchall()]
            cur2 = await db.execute(f"SELECT COUNT(*) FROM referral_links {where}", (user_id,) if user_id else ())
            total = (await cur2.fetchone())[0]
            return rows, total

    async def add_link(self, name: str, url: str, added_by: int):
        bot_user, sp = parse_referral_link(url)
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "INSERT INTO referral_links (name, url, bot_username, start_param, added_by) VALUES (?,?,?,?,?)",
                (name, url, bot_user, sp, added_by)
            )
            await db.commit()
            return cur.lastrowid

    async def delete_link(self, link_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM referral_links WHERE id=?", (link_id,))
            await db.commit()

    async def toggle_link(self, link_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE referral_links SET active=CASE WHEN active=1 THEN 0 ELSE 1 END WHERE id=?", (link_id,))
            await db.commit()

    async def get_link_by_id(self, link_id: int):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM referral_links WHERE id=?", (link_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def is_bot_referred(self, bot_username: str):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT r.*, u.username as referrer_username, u.user_id as referrer_id
                   FROM referrals r JOIN users u ON r.user_id=u.user_id
                   WHERE r.target_bot_username=?""", (bot_username,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def add_referral(self, user_id: int, link_id: int, bot_username: str,
                           start_param: str, session_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT INTO referrals (user_id, referral_link_id, target_bot_username, start_param, global_session_id) VALUES (?,?,?,?,?)",
                (user_id, link_id, bot_username, start_param, session_id)
            )
            await db.execute("UPDATE users SET referral_count=referral_count+1 WHERE user_id=?", (user_id,))
            await db.commit()

    async def add_global_tdata(self, file_path: str, info: dict, added_by: int):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """INSERT INTO global_tdata
                   (file_path, main_dc, tg_user_id, tg_username, tg_phone, tg_first_name, tg_last_name,
                    has_2fa, is_premium, channels, groups, stars, last_checked, added_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (file_path, info.get("dc"), info.get("user_id"), info.get("username"),
                 info.get("phone"), info.get("first_name"), info.get("last_name"),
                 info.get("2fa"), int(info.get("premium", False)),
                 info.get("channels", 0), info.get("groups", 0), info.get("stars", 0),
                 datetime.now().isoformat(), added_by)
            )
            await db.commit()
            return cur.lastrowid

    async def get_valid_global_sessions(self):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM global_tdata WHERE status='valid' ORDER BY RANDOM()")
            return [dict(r) for r in await cur.fetchall()]

    async def get_all_global_sessions_paginated(self, page: int = 0, per_page: int = PAGE_SIZE):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            offset = page * per_page
            cur = await db.execute("SELECT * FROM global_tdata ORDER BY created_at DESC LIMIT ? OFFSET ?", (per_page, offset))
            rows = [dict(r) for r in await cur.fetchall()]
            cur2 = await db.execute("SELECT COUNT(*) FROM global_tdata")
            total = (await cur2.fetchone())[0]
            return rows, total

    async def get_global_session_by_id(self, sid: int):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM global_tdata WHERE id=?", (sid,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def update_global_session_status(self, session_id: int, status: str):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE global_tdata SET status=?, last_checked=? WHERE id=?",
                             (status, datetime.now().isoformat(), session_id))
            await db.commit()

    async def delete_global_session(self, session_id: int):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT file_path FROM global_tdata WHERE id=?", (session_id,))
            row = await cur.fetchone()
            if row and row[0] and os.path.exists(row[0]):
                shutil.rmtree(row[0], ignore_errors=True)
            await db.execute("DELETE FROM global_tdata WHERE id=?", (session_id,))
            await db.commit()

    async def ban_user(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET banned=1 WHERE user_id=?", (user_id,))
            await db.commit()

    async def unban_user(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET banned=0 WHERE user_id=?", (user_id,))
            await db.commit()

    async def set_tier(self, user_id: int, tier: str):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET tier=? WHERE user_id=?", (tier, user_id))
            await db.commit()

    async def get_all_users_paginated(self, page: int = 0, per_page: int = PAGE_SIZE):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            offset = page * per_page
            cur = await db.execute("SELECT * FROM users ORDER BY created_at DESC LIMIT ? OFFSET ?", (per_page, offset))
            rows = [dict(r) for r in await cur.fetchall()]
            cur2 = await db.execute("SELECT COUNT(*) FROM users")
            total = (await cur2.fetchone())[0]
            return rows, total

    async def get_all_referrals_paginated(self, page: int = 0, per_page: int = PAGE_SIZE):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            offset = page * per_page
            cur = await db.execute(
                """SELECT r.*, u.username as user_username, u.first_name as user_first_name, rl.name as link_name
                   FROM referrals r JOIN users u ON r.user_id=u.user_id
                   JOIN referral_links rl ON r.referral_link_id=rl.id
                   ORDER BY r.created_at DESC LIMIT ? OFFSET ?""", (per_page, offset))
            rows = [dict(r) for r in await cur.fetchall()]
            cur2 = await db.execute("SELECT COUNT(*) FROM referrals")
            total = (await cur2.fetchone())[0]
            return rows, total

    async def get_valid_count(self):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT COUNT(*) FROM global_tdata WHERE status='valid'")
            return (await cur.fetchone())[0]

    async def get_total_users_count(self):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT COUNT(*) FROM users")
            return (await cur.fetchone())[0]

    async def get_total_refs_count(self):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT COUNT(*) FROM referrals")
            return (await cur.fetchone())[0]


# ═══════════════════════════════════════════════════════════════════════════
# BOT SETUP
# ═══════════════════════════════════════════════════════════════════════════
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
db = Database(DB_PATH)


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


# ═══════════════════════════════════════════════════════════════════════════
# KEYBOARDS
# ═══════════════════════════════════════════════════════════════════════════
def main_menu(user_id: int):
    kb = [
        [InlineKeyboardButton(text="🚀 Start Referral", callback_data="menu:refer")],
        [InlineKeyboardButton(text="➕ Add My Link", callback_data="menu:addlink"),
         InlineKeyboardButton(text="📋 My Links", callback_data="menu:mylinks")],
        [InlineKeyboardButton(text="📊 My Stats", callback_data="menu:stats"),
         InlineKeyboardButton(text="💎 Tier Info", callback_data="menu:tier")],
    ]
    if is_admin(user_id):
        kb.append([InlineKeyboardButton(text="🔧 Admin Panel", callback_data="menu:admin")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def back_to_main():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Main Menu", callback_data="menu:main")]
    ])


def back_btn(target: str = "menu:main"):
    return InlineKeyboardButton(text="⬅️ Back", callback_data=target)


def pagination_kb(prefix: str, page: int, total: int, back_target: str = "menu:admin"):
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(text="◀ Prev", callback_data=f"{prefix}:{page-1}"))
    row.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        row.append(InlineKeyboardButton(text="Next ▶", callback_data=f"{prefix}:{page+1}"))
    return [row] if row else []


def admin_panel():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌍 Add Global Tdata", callback_data="admin:addglobal"),
         InlineKeyboardButton(text="🌐 Global Pool", callback_data="admin:globalpool")],
        [InlineKeyboardButton(text="➕ Add Link", callback_data="admin:addlink"),
         InlineKeyboardButton(text="📋 All Links", callback_data="admin:links")],
        [InlineKeyboardButton(text="👥 Users", callback_data="admin:users"),
         InlineKeyboardButton(text="📈 Referrals", callback_data="admin:refs")],
        [InlineKeyboardButton(text="🔨 Ban", callback_data="admin:ban"),
         InlineKeyboardButton(text="✅ Unban", callback_data="admin:unban")],
        [InlineKeyboardButton(text="⭐ Set Tier", callback_data="admin:settier"),
         InlineKeyboardButton(text="📢 Broadcast", callback_data="admin:broadcast")],
        [back_btn("menu:main")]
    ])


def tdata_choice_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌍 Use Global Tdata", callback_data="tdchoice:global")],
        [InlineKeyboardButton(text="📁 Upload My Tdata", callback_data="tdchoice:upload")],
        [back_btn("menu:main")]
    ])


def broadcast_choice_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Send Text Message", callback_data="bcast:text")],
        [InlineKeyboardButton(text="↩️ Forward a Message", callback_data="bcast:forward")],
        [back_btn("menu:admin")]
    ])


# ═══════════════════════════════════════════════════════════════════════════
# USER HANDLERS
# ═══════════════════════════════════════════════════════════════════════════
@dp.message(CommandStart())
async def cmd_start(message: Message):
    user = message.from_user
    await db.register_user(user.id, user.username or "", user.first_name or "")
    total_users = await db.get_total_users_count()
    valid_sessions = await db.get_valid_count()
    await message.answer(
        f"⚡ <b>AKAZA x Reffer</b> ⚡\n\n"
        f"👋 Welcome, <b>{user.first_name}</b>!\n\n"
        f"🤖 <b>What I do:</b>\n"
        f"  • Upload tdata archives (ZIP/RAR/7Z/TAR) — up to <b>2GB</b> via MTProto\n"
        f"  • Use <b>Global Pool</b> of pre-validated sessions\n"
        f"  • <b>Auto-execute</b> referral joins via MTProto\n"
        f"  • Live download dashboard with speed & ETA\n\n"
        f"📊 <b>Your Limits:</b>\n"
        f"  🆓 Free: 5 refs | 1 global/day\n"
        f"  ⭐ Premium: 15 refs | 3 global/day\n"
        f"  👑 Premium+: Unlimited\n\n"
        f"🌐 Pool: <b>{valid_sessions}</b> sessions | Users: <b>{total_users}</b>\n\n"
        f"<i>24h reset • Multi-session • 2GB file support • MTProto powered</i>",
        reply_markup=main_menu(user.id), parse_mode="HTML"
    )


@dp.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data == "menu:main")
async def cb_main(callback: CallbackQuery):
    await callback.message.edit_text(
        "🏠 <b>AKAZA x Reffer — Home</b>",
        reply_markup=main_menu(callback.from_user.id), parse_mode="HTML"
    )


@dp.callback_query(F.data == "menu:tier")
async def cb_tier(callback: CallbackQuery):
    text = (
        "💎 <b>AKAZA Tier System</b>\n\n"
        "🆓 <b>Free</b>\n"
        "   Referrals: 5 max\n"
        "   Global Tdata: 1/day\n\n"
        "⭐ <b>Premium</b>\n"
        "   Referrals: 15 max\n"
        "   Global Tdata: 3/day\n\n"
        "👑 <b>Premium Plus</b>\n"
        "   Referrals: ∞\n"
        "   Global Tdata: ∞\n\n"
        "<i>Contact admin to upgrade.</i>"
    )
    await callback.message.edit_text(text, reply_markup=back_to_main(), parse_mode="HTML")


@dp.callback_query(F.data == "menu:stats")
async def cb_stats(callback: CallbackQuery):
    user_id = callback.from_user.id
    await db.reset_daily_limits_if_needed(user_id)
    u = await db.get_user(user_id)
    if not u:
        await callback.answer("User not found", show_alert=True)
        return
    ref_limit = REFERRAL_LIMITS.get(u['tier'], 5)
    glob_limit = GLOBAL_USE_LIMITS.get(u['tier'], 1)
    ref_str = str(ref_limit) if u['tier'] != 'premium_plus' else "∞"
    glob_str = str(glob_limit) if u['tier'] != 'premium_plus' else "∞"
    text = (
        f"📊 <b>AKAZA Stats</b>\n\n"
        f"👤 Name: <code>{u['first_name']}</code>\n"
        f"🔰 Tier: <code>{u['tier'].upper()}</code>\n"
        f"📤 Referrals: <code>{u['referral_count']} / {ref_str}</code>\n"
        f"🌍 Global Today: <code>{u['global_uses_today']} / {glob_str}</code>\n"
        f"🚫 Banned: <code>{'YES' if u['banned'] else 'NO'}</code>"
    )
    await callback.message.edit_text(text, reply_markup=back_to_main(), parse_mode="HTML")


# ─── My Links ───
@dp.callback_query(F.data.startswith("menu:mylinks"))
async def cb_my_links(callback: CallbackQuery):
    user_id = callback.from_user.id
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    links, total = await db.get_links_paginated(page=page, user_id=user_id)
    if not links:
        await callback.message.edit_text(
            "📋 <b>My Links</b>\n\nNo links yet. Add one!",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Add Link", callback_data="menu:addlink")],
                [back_btn()]
            ]), parse_mode="HTML"
        )
        return
    text = f"📋 <b>My Links</b> ({total} total)\n\n"
    kb = []
    for link in links:
        status = "🟢" if link['active'] else "🔴"
        text += f"{status} <code>{link['id']}</code> | <b>{link['name']}</b> → @{link['bot_username']}\n"
        kb.append([InlineKeyboardButton(
            text=f"🗑 Delete #{link['id']}", callback_data=f"myld:{link['id']}:{page}"
        )])
    kb.extend(pagination_kb("mylk", page, total))
    kb.append([back_btn()])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")


@dp.callback_query(F.data.startswith("mylk:"))
async def cb_my_links_page(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    callback.data = f"menu:mylinks:{page}"
    await cb_my_links(callback)


@dp.callback_query(F.data.startswith("myld:"))
async def cb_my_link_delete_ask(callback: CallbackQuery):
    parts = callback.data.split(":")
    link_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 else 0
    link = await db.get_link_by_id(link_id)
    if not link or link['added_by'] != callback.from_user.id:
        await callback.answer("Not your link", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ <b>Delete this link?</b>\n\n"
        f"🔗 <b>{link['name']}</b> → @{link['bot_username']}\n\n"
        f"<i>This cannot be undone.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Yes, Delete", callback_data=f"myld_y:{link_id}:{page}"),
             InlineKeyboardButton(text="❌ Cancel", callback_data=f"mylk:{page}")]
        ]), parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("myld_y:"))
async def cb_my_link_delete_confirm(callback: CallbackQuery):
    parts = callback.data.split(":")
    link_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 else 0
    link = await db.get_link_by_id(link_id)
    if link and link['added_by'] == callback.from_user.id:
        await db.delete_link(link_id)
    await callback.answer("Deleted!")
    callback.data = f"menu:mylinks:{page}"
    await cb_my_links(callback)


# ─── Add User Link ───
@dp.callback_query(F.data == "menu:addlink")
async def cb_add_user_link(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    u = await db.get_user(user_id)
    if not u:
        await callback.answer("Register first", show_alert=True)
        return
    if u['banned']:
        await callback.answer("Banned", show_alert=True)
        return
    ref_limit = REFERRAL_LIMITS.get(u['tier'], 5)
    user_links = await db.get_links(user_id=user_id)
    if len(user_links) >= ref_limit:
        await callback.answer(f"Link limit reached ({len(user_links)}/{ref_limit}). Upgrade tier.", show_alert=True)
        return
    await state.set_state(UserState.waiting_user_link_name)
    await callback.message.edit_text(
        "➕ <b>Add Your Referral Link</b>\n\nStep 1/2: Send the <b>name</b>:",
        reply_markup=back_to_main(), parse_mode="HTML"
    )


@dp.message(UserState.waiting_user_link_name)
async def user_link_name(message: Message, state: FSMContext):
    await state.update_data(link_name=message.text.strip())
    await state.set_state(UserState.waiting_user_link_url)
    await message.answer("Step 2/2: Send the referral URL:", parse_mode="HTML")


@dp.message(UserState.waiting_user_link_url)
async def user_link_url(message: Message, state: FSMContext):
    data = await state.get_data()
    name = data.get("link_name", "My Link")
    url = message.text.strip()
    bot_u, sp = parse_referral_link(url)
    if not bot_u:
        await message.answer("❌ Invalid URL. Format: t.me/bot?start=param or @bot start_param")
        return
    lid = await db.add_link(name, url, message.from_user.id)
    await message.answer(
        f"✅ <b>Link Added!</b>\n\nID: <code>{lid}</code>\nName: <code>{name}</code>\nBot: @{bot_u}",
        reply_markup=main_menu(message.from_user.id), parse_mode="HTML"
    )
    await state.clear()


# ─── Start Referral Flow ───
@dp.callback_query(F.data == "menu:refer")
async def cb_refer(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    u = await db.get_user(user_id)
    if not u:
        await callback.answer("Register first with /start", show_alert=True)
        return
    if u['banned']:
        await callback.answer("🚫 Banned!", show_alert=True)
        return
    await db.reset_daily_limits_if_needed(user_id)
    u = await db.get_user(user_id)
    ref_limit = REFERRAL_LIMITS.get(u['tier'], 5)
    if u['referral_count'] >= ref_limit:
        await callback.answer(f"Referral limit ({u['referral_count']}/{ref_limit}). Upgrade tier.", show_alert=True)
        return
    await state.set_state(UserState.waiting_tdata_choice)
    await callback.message.edit_text(
        "🚀 <b>Start Referral</b>\n\nChoose how to provide tdata session:",
        reply_markup=tdata_choice_kb(), parse_mode="HTML"
    )


@dp.callback_query(F.data == "tdchoice:global")
async def cb_use_global(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    await db.reset_daily_limits_if_needed(user_id)
    u = await db.get_user(user_id)
    glob_limit = GLOBAL_USE_LIMITS.get(u['tier'], 1)
    if u['global_uses_today'] >= glob_limit:
        await callback.answer(f"Daily global limit ({u['global_uses_today']}/{glob_limit}). Try tomorrow.", show_alert=True)
        return
    links = await db.get_links(active_only=True)
    if not links:
        await callback.answer("No links available.", show_alert=True)
        return
    kb = [[InlineKeyboardButton(text=f"🔗 {l['name']}", callback_data=f"refg:{l['id']}")] for l in links]
    kb.append([back_btn("menu:refer")])
    await callback.message.edit_text(
        "🎯 <b>Select target (Global Tdata):</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("refg:"))
async def cb_global_pick_link(callback: CallbackQuery, state: FSMContext):
    link_id = int(callback.data.split(":")[1])
    link = await db.get_link_by_id(link_id)
    if not link or not link['active']:
        await callback.answer("Link not found", show_alert=True)
        return
    existing = await db.is_bot_referred(link['bot_username'])
    if existing:
        await callback.message.edit_text(
            f"⚠️ <b>Already Referred!</b>\n\n"
            f"🤖 Bot: @{link['bot_username']}\n"
            f"👤 By: <code>@{existing['referrer_username'] or existing['referrer_id']}</code>\n"
            f"🕐 {existing['created_at']}",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        return
    sessions = await db.get_valid_global_sessions()
    if not sessions:
        await callback.message.edit_text(
            "❌ <b>No global tdata available.</b>\n\nTry again later or upload your own.",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        return
    session = sessions[0]
    await callback.message.edit_text(
        f"🌍 <b>Using Global Tdata</b>\n\n"
        f"👤 <code>{session['tg_first_name'] or 'Unknown'}</code>\n"
        f"📱 {session['tg_phone'] or 'N/A'}\n\n"
        f"🚀 Executing referral to <b>@{link['bot_username']}</b>...",
        parse_mode="HTML"
    )
    ref_res = await execute_referral(session['file_path'], link['bot_username'], link['start_param'] or "")
    if not ref_res.get("success"):
        await callback.message.edit_text(
            f"❌ <b>Referral Failed!</b>\n\nReason: <code>{ref_res.get('error')}</code>",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        return
    await db.add_referral(callback.from_user.id, link_id, link['bot_username'],
                          link['start_param'] or "", session['id'])
    await db.increment_global_use(callback.from_user.id)
    await callback.message.edit_text(
        f"🎉 <b>Referral Successful!</b>\n\n"
        f"🤖 Referred to: @{link['bot_username']}\n"
        f"🌍 Used: Global Tdata\n"
        f"✅ Global uses today updated.",
        reply_markup=main_menu(callback.from_user.id), parse_mode="HTML"
    )


@dp.callback_query(F.data == "tdchoice:upload")
async def cb_upload_tdata(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserState.waiting_tdata_upload)
    await callback.message.edit_text(
        "📁 <b>Upload Tdata Archive</b>\n\n"
        "Send me your <b>tdata as an archive</b>.\n\n"
        "✅ Supported: <code>.zip .rar .7z .tar .tar.gz</code>\n"
        "📦 Max size: <b>2GB</b> via MTProto\n\n"
        "💡 <b>Multi-session:</b> All tdata sessions inside will be extracted, "
        "validated in <b>parallel</b>, and valid ones added to the Global Pool.\n\n"
        "📊 You'll see a <b>live download dashboard</b> with speed & ETA.",
        reply_markup=back_to_main(), parse_mode="HTML"
    )


@dp.message(UserState.waiting_tdata_upload, F.document)
async def process_user_tdata(message: Message, state: FSMContext):
    user_id = message.from_user.id
    u = await db.get_user(user_id)
    if not u or u['banned']:
        await message.answer("🚫 Banned or not registered.")
        return
    doc = message.document
    file_name = (doc.file_name or "").lower()

    supported_exts = ('.zip', '.rar', '.r00', '.r01', '.7z', '.tar', '.tar.gz', '.tgz')
    if not any(file_name.endswith(ext) for ext in supported_exts):
        await message.answer(
            f"❌ <b>Unsupported format.</b>\n\n"
            f"Send: <code>.zip .rar .7z .tar .tar.gz</code>\n"
            f"Your file: <code>{doc.file_name or 'unknown'}</code>",
            parse_mode="HTML"
        )
        return

    total_size = doc.file_size or 0
    if total_size > MAX_FILE_SIZE:
        await message.answer(
            f"❌ <b>File too large.</b>\n\n"
            f"Your file: {fmt_size(total_size)}\n"
            f"Max allowed: {fmt_size(MAX_FILE_SIZE)}",
            parse_mode="HTML"
        )
        return

    status_msg = await message.answer(
        f"⏳ <b>Preparing MTProto download...</b>\n\n"
        f"📦 File: <code>{doc.file_name}</code>\n"
        f"📊 Size: <code>{fmt_size(total_size)}</code>\n\n"
        f"<i>Connecting MTProto engine...</i>",
        parse_mode="HTML"
    )

    ts = int(time.time())
    temp_base = os.path.join(TEMP_DIR, f"{user_id}_{ts}")
    os.makedirs(temp_base, exist_ok=True)
    if file_name.endswith('.tar.gz') or file_name.endswith('.tgz'):
        ext = '.tar.gz'
    else:
        ext = os.path.splitext(file_name)[1]
    archive_path = os.path.join(temp_base, f"upload{ext}")

    # MTProto download with live dashboard
    ok, error = await mtproto_download_with_progress(message, archive_path, status_msg)
    if not ok:
        logger.error("MTProto download error: %s", error)
        await status_msg.edit_text(f"❌ <b>Download failed:</b>\n\n<code>{error}</code>", parse_mode="HTML")
        shutil.rmtree(temp_base, ignore_errors=True)
        await state.clear()
        return

    # Extract & process
    await status_msg.edit_text(
        f"📦 <b>Download Complete!</b>\n\n"
        f"🔍 Now extracting archive & scanning for tdata sessions...\n"
        f"⚡ This may take a moment for large archives.",
        parse_mode="HTML"
    )

    result = await process_archive_sessions(archive_path, user_id, status_msg)
    shutil.rmtree(temp_base, ignore_errors=True)

    if result.get("error"):
        await status_msg.edit_text(f"❌ <b>Error:</b> <code>{result['error']}</code>", parse_mode="HTML")
        await state.clear()
        return

    total, valid, dead = result['total'], result['valid'], result['dead']
    if valid == 0:
        reasons_text = ""
        for reason, count in list(result.get('dead_reasons', {}).items())[:5]:
            reasons_text += f"  • <code>{reason}</code> ×{count}\n"
        await status_msg.edit_text(
            f"❌ <b>No Valid Sessions Found</b>\n\n"
            f"📂 Scanned: <code>{total}</code> sessions\n"
            f"🟢 Valid: <code>0</code>\n"
            f"🔴 Dead: <code>{dead}</code>\n\n"
            f"<b>Reasons:</b>\n{reasons_text or '  • unknown'}\n"
            f"<i>All sessions were invalid or expired.</i>",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        await state.clear()
        return

    # Build results
    text = (
        f"✅ <b>Archive Processed!</b>\n\n"
        f"📂 Scanned: <code>{total}</code> sessions\n"
        f"🟢 Valid: <code>{valid}</code>\n"
        f"🔴 Dead: <code>{dead}</code>\n\n"
        f"🌍 All valid sessions added to <b>Global Pool</b>!\n\n"
    )
    for s in result['sessions'][:10]:
        text += (
            f"──────────\n"
            f"👤 <code>{s.get('first_name','')} {s.get('last_name','')}</code>\n"
            f"📱 <code>{s.get('phone','N/A')}</code>\n"
        )
    if valid > 10:
        text += f"\n...and {valid - 10} more."

    # Ask to execute referral now
    links = await db.get_links(active_only=True)
    if not links:
        text += "\n\n<i>No referral links available.</i>"
        await status_msg.edit_text(text, reply_markup=back_to_main(), parse_mode="HTML")
        await state.clear()
        return

    kb = [[InlineKeyboardButton(text=f"🔗 {l['name']}", callback_data=f"refu:{l['id']}")] for l in links]
    kb.append([InlineKeyboardButton(text="⏭ Skip", callback_data="menu:main")])
    text += "\n\n🎯 <b>Execute referral now?</b>"
    await status_msg.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")


@dp.callback_query(F.data.startswith("refu:"))
async def cb_user_upload_refer(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    link_id = int(callback.data.split(":")[1])
    link = await db.get_link_by_id(link_id)
    if not link:
        await callback.answer("Link not found", show_alert=True)
        return
    existing = await db.is_bot_referred(link['bot_username'])
    if existing:
        await callback.message.edit_text(
            f"⚠️ <b>Already Referred!</b>\n\n"
            f"🤖 @{link['bot_username']} by <code>@{existing['referrer_username'] or existing['referrer_id']}</code>",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        await state.clear()
        return
    sessions = await db.get_valid_global_sessions()
    if not sessions:
        await callback.message.edit_text("❌ <b>No global tdata available.</b>", reply_markup=back_to_main(), parse_mode="HTML")
        await state.clear()
        return
    session = sessions[0]
    await callback.message.edit_text(f"🚀 <b>Executing referral...</b>\n🤖 @{link['bot_username']}", parse_mode="HTML")
    ref_res = await execute_referral(session['file_path'], link['bot_username'], link['start_param'] or "")
    if not ref_res.get("success"):
        await callback.message.edit_text(
            f"❌ <b>Failed!</b>\n\n<code>{ref_res.get('error')}</code>",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        await state.clear()
        return
    await db.add_referral(user_id, link_id, link['bot_username'], link['start_param'] or "", session['id'])
    await db.increment_global_use(user_id)
    await callback.message.edit_text(
        f"🎉 <b>Referral Successful!</b>\n\n"
        f"🤖 @{link['bot_username']}\n🌍 Global Tdata\n✅ Done!",
        reply_markup=main_menu(user_id), parse_mode="HTML"
    )
    await state.clear()


@dp.message(UserState.waiting_tdata_upload)
async def wrong_tdata_upload(message: Message):
    await message.answer("❌ Please send a supported archive file (.zip .rar .7z .tar .tar.gz)")


# ═══════════════════════════════════════════════════════════════════════════
# ADMIN HANDLERS
# ═══════════════════════════════════════════════════════════════════════════
@dp.callback_query(F.data == "menu:admin")
async def cb_admin(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("🔒 Admin only", show_alert=True)
        return
    valid_count = await db.get_valid_count()
    total_users = await db.get_total_users_count()
    total_refs = await db.get_total_refs_count()
    await callback.message.edit_text(
        f"🔧 <b>AKAZA Admin Panel</b>\n\n"
        f"👥 Users: <code>{total_users}</code>\n"
        f"🌍 Valid Sessions: <code>{valid_count}</code>\n"
        f"📈 Total Referrals: <code>{total_refs}</code>",
        reply_markup=admin_panel(), parse_mode="HTML"
    )


@dp.callback_query(F.data == "admin:addglobal")
async def cb_add_global(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminState.waiting_global_tdata)
    await callback.message.edit_text(
        "🌍 <b>Add Global Tdata</b>\n\n"
        "Send me a <b>tdata archive</b> (ZIP/RAR/7Z/TAR).\n\n"
        "💡 All sessions will be extracted & validated in parallel.",
        reply_markup=back_to_main(), parse_mode="HTML"
    )


@dp.message(AdminState.waiting_global_tdata, F.document)
async def admin_process_global_tdata(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    doc = message.document
    file_name = (doc.file_name or "").lower()
    supported_exts = ('.zip', '.rar', '.r00', '.r01', '.7z', '.tar', '.tar.gz', '.tgz')
    if not any(file_name.endswith(ext) for ext in supported_exts):
        await message.answer("❌ Send a supported archive (.zip .rar .7z .tar .tar.gz)")
        return

    total_size = doc.file_size or 0
    status_msg = await message.answer(
        f"⏳ <b>Preparing MTProto download...</b>\n📦 <code>{doc.file_name}</code> ({fmt_size(total_size)})",
        parse_mode="HTML"
    )

    ts = int(time.time())
    temp_base = os.path.join(TEMP_DIR, f"admin_{ts}")
    os.makedirs(temp_base, exist_ok=True)
    if file_name.endswith('.tar.gz') or file_name.endswith('.tgz'):
        ext = '.tar.gz'
    else:
        ext = os.path.splitext(file_name)[1]
    archive_path = os.path.join(temp_base, f"upload{ext}")

    ok, error = await mtproto_download_with_progress(message, archive_path, status_msg)
    if not ok:
        await status_msg.edit_text(f"❌ Download failed: <code>{error}</code>", parse_mode="HTML")
        shutil.rmtree(temp_base, ignore_errors=True)
        return

    await status_msg.edit_text("📦 Extracting & validating all sessions in parallel...")
    result = await process_archive_sessions(archive_path, ADMIN_ID, status_msg)
    shutil.rmtree(temp_base, ignore_errors=True)

    if result.get("error"):
        await status_msg.edit_text(f"❌ <code>{result['error']}</code>", parse_mode="HTML")
        await state.clear()
        return

    text = (
        f"📦 <b>Archive Processed!</b>\n\n"
        f"📂 Scanned: <code>{result['total']}</code>\n"
        f"🟢 Valid: <code>{result['valid']}</code>\n"
        f"🔴 Dead: <code>{result['dead']}</code>\n\n"
    )
    for reason, count in list(result.get('dead_reasons', {}).items())[:5]:
        text += f"  • <code>{reason}</code> ×{count}\n"
    if result.get('dead_reasons'):
        text += "\n"
    for s in result['sessions'][:15]:
        text += (
            f"🟢 <code>#{s.get('id','')}</code> "
            f"<code>{s.get('first_name','')} {s.get('last_name','')}</code> "
            f"{s.get('phone','')}\n"
        )
    if result['valid'] > 15:
        text += f"\n...+{result['valid'] - 15} more"
    await status_msg.edit_text(text, reply_markup=admin_panel(), parse_mode="HTML")
    await state.clear()


@dp.message(AdminState.waiting_global_tdata)
async def wrong_admin_global(message: Message):
    await message.answer("❌ Send a supported archive file.")


@dp.callback_query(F.data.startswith("admin:globalpool"))
async def cb_global_pool(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    sessions, total = await db.get_all_global_sessions_paginated(page=page)
    if not sessions:
        await callback.message.edit_text("🌐 <b>Global Pool is empty.</b>", reply_markup=admin_panel(), parse_mode="HTML")
        return
    text = f"🌐 <b>Global Tdata Pool</b> ({total} total)\n\n"
    kb = []
    for s in sessions:
        emoji = "🟢" if s['status'] == 'valid' else "🔴"
        prem = "💎" if s['is_premium'] else "  "
        text += f"{emoji} <code>#{s['id']}</code> {prem} <code>{s['tg_first_name'] or '-'}</code> | {s['tg_phone'] or 'N/A'} | {s['status']}\n"
        kb.append([InlineKeyboardButton(text=f"🗑 Del #{s['id']}", callback_data=f"cfm_dg:{s['id']}:{page}")])
    kb.extend(pagination_kb("admgp", page, total))
    kb.append([back_btn("menu:admin")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")


@dp.callback_query(F.data.startswith("admgp:"))
async def cb_global_pool_page(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    callback.data = f"admin:globalpool:{page}"
    await cb_global_pool(callback)


@dp.callback_query(F.data.startswith("cfm_dg:"))
async def cb_confirm_del_global(callback: CallbackQuery):
    parts = callback.data.split(":")
    sid = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 else 0
    session = await db.get_global_session_by_id(sid)
    if not session:
        await callback.answer("Not found", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ <b>Delete session #{sid}?</b>\n\n"
        f"👤 <code>{session['tg_first_name']} {session['tg_last_name']}</code>\n"
        f"📱 <code>{session['tg_phone'] or 'N/A'}</code>\n\n"
        f"<i>This will also delete the tdata files from disk.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Yes, Delete", callback_data=f"dg_yes:{sid}:{page}"),
             InlineKeyboardButton(text="❌ Cancel", callback_data=f"admgp:{page}")]
        ]), parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("dg_yes:"))
async def cb_del_global_confirmed(callback: CallbackQuery):
    parts = callback.data.split(":")
    sid = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 else 0
    await db.delete_global_session(sid)
    await callback.answer("Deleted")
    callback.data = f"admin:globalpool:{page}"
    await cb_global_pool(callback)


@dp.callback_query(F.data.startswith("admin:links"))
async def cb_admin_links(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    links, total = await db.get_links_paginated(page=page)
    if not links:
        await callback.message.edit_text("📋 <b>No links.</b>", reply_markup=admin_panel(), parse_mode="HTML")
        return
    text = f"📋 <b>All Links</b> ({total})\n\n"
    kb = []
    for link in links:
        status = "🟢" if link['active'] else "🔴"
        owner = "👑Admin" if link['added_by'] == ADMIN_ID else f"👤{link['added_by']}"
        text += f"{status} <code>#{link['id']}</code> {owner} | <b>{link['name']}</b> → @{link['bot_username']}\n"
        toggle_emoji = "🔴" if link['active'] else "🟢"
        toggle_label = "Disable" if link['active'] else "Enable"
        row = [
            InlineKeyboardButton(text=f"❌ Del #{link['id']}", callback_data=f"cfm_dl:{link['id']}:{page}"),
            InlineKeyboardButton(text=f"{toggle_emoji} {toggle_label} #{link['id']}", callback_data=f"tgl_lk:{link['id']}:{page}")
        ]
        kb.append(row)
    kb.extend(pagination_kb("admlk", page, total))
    kb.append([back_btn("menu:admin")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")


@dp.callback_query(F.data.startswith("admlk:"))
async def cb_admin_links_page(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    callback.data = f"admin:links:{page}"
    await cb_admin_links(callback)


@dp.callback_query(F.data.startswith("tgl_lk:"))
async def cb_toggle_link(callback: CallbackQuery):
    parts = callback.data.split(":")
    link_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 else 0
    await db.toggle_link(link_id)
    await callback.answer("Toggled!")
    callback.data = f"admin:links:{page}"
    await cb_admin_links(callback)


@dp.callback_query(F.data.startswith("cfm_dl:"))
async def cb_confirm_del_link(callback: CallbackQuery):
    parts = callback.data.split(":")
    link_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 else 0
    link = await db.get_link_by_id(link_id)
    if not link:
        await callback.answer("Not found", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ <b>Delete link?</b>\n\n🔗 <b>{link['name']}</b> → @{link['bot_username']}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Delete", callback_data=f"dl_yes:{link_id}:{page}"),
             InlineKeyboardButton(text="❌ Cancel", callback_data=f"admlk:{page}")]
        ]), parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("dl_yes:"))
async def cb_del_link_confirmed(callback: CallbackQuery):
    parts = callback.data.split(":")
    link_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 else 0
    await db.delete_link(link_id)
    await callback.answer("Deleted")
    callback.data = f"admin:links:{page}"
    await cb_admin_links(callback)


@dp.callback_query(F.data == "admin:addlink")
async def cb_admin_addlink(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminState.waiting_link_name)
    await callback.message.edit_text("➕ <b>Add Link (Admin)</b>\n\nStep 1/2: Send the name:",
                                     reply_markup=back_to_main(), parse_mode="HTML")


@dp.message(AdminState.waiting_link_name)
async def admin_link_name(message: Message, state: FSMContext):
    await state.update_data(link_name=message.text.strip())
    await state.set_state(AdminState.waiting_link_url)
    await message.answer("Step 2/2: Send the URL:", parse_mode="HTML")


@dp.message(AdminState.waiting_link_url)
async def admin_link_url(message: Message, state: FSMContext):
    data = await state.get_data()
    name = data.get("link_name", "Unnamed")
    url = message.text.strip()
    bot_u, sp = parse_referral_link(url)
    if not bot_u:
        await message.answer("❌ Invalid URL.")
        return
    lid = await db.add_link(name, url, ADMIN_ID)
    await message.answer(f"✅ Link Added!\nID: <code>{lid}</code>\nBot: @{bot_u}",
                         reply_markup=admin_panel(), parse_mode="HTML")
    await state.clear()


@dp.callback_query(F.data.startswith("admin:users"))
async def cb_admin_users(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    users, total = await db.get_all_users_paginated(page=page)
    if not users:
        await callback.message.edit_text("👥 <b>No users.</b>", reply_markup=admin_panel(), parse_mode="HTML")
        return
    text = f"👥 <b>Users</b> ({total})\n\n"
    for u in users:
        ban_icon = "🚫" if u['banned'] else "✅"
        text += f"{ban_icon} <code>{u['user_id']}</code> @{u['username'] or '-'} | <b>{u['tier']}</b> | Refs:{u['referral_count']} | Global:{u['global_uses_today']}\n"
    kb = pagination_kb("admup", page, total)
    kb.append([back_btn("menu:admin")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")


@dp.callback_query(F.data.startswith("admup:"))
async def cb_admin_users_page(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    callback.data = f"admin:users:{page}"
    await cb_admin_users(callback)


@dp.callback_query(F.data.startswith("admin:refs"))
async def cb_admin_refs(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    refs, total = await db.get_all_referrals_paginated(page=page)
    if not refs:
        await callback.message.edit_text("📈 <b>No referrals yet.</b>", reply_markup=admin_panel(), parse_mode="HTML")
        return
    text = f"📈 <b>Referrals</b> ({total})\n\n"
    for r in refs:
        text += (
            f"👤 <code>{r['user_id']}</code> (@{r['user_username'] or '-'})\n"
            f"   → 🤖 @{r['target_bot_username']} | {r['link_name']}\n"
            f"   🕐 {r['created_at']}\n"
        )
    kb = pagination_kb("admrf", page, total)
    kb.append([back_btn("menu:admin")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")


@dp.callback_query(F.data.startswith("admrf:"))
async def cb_admin_refs_page(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    callback.data = f"admin:refs:{page}"
    await cb_admin_refs(callback)


@dp.callback_query(F.data == "admin:ban")
async def cb_ban(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminState.waiting_ban_id)
    await callback.message.edit_text("🔨 Send <code>user_id</code> to ban:", reply_markup=back_to_main(), parse_mode="HTML")


@dp.message(AdminState.waiting_ban_id)
async def admin_ban(message: Message, state: FSMContext):
    try:
        uid = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Invalid ID")
        return
    await db.ban_user(uid)
    await message.answer(f"🚫 Banned <code>{uid}</code>.", reply_markup=admin_panel(), parse_mode="HTML")
    await state.clear()


@dp.callback_query(F.data == "admin:unban")
async def cb_unban(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminState.waiting_unban_id)
    await callback.message.edit_text("✅ Send <code>user_id</code> to unban:", reply_markup=back_to_main(), parse_mode="HTML")


@dp.message(AdminState.waiting_unban_id)
async def admin_unban(message: Message, state: FSMContext):
    try:
        uid = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Invalid ID")
        return
    await db.unban_user(uid)
    await message.answer(f"✅ Unbanned <code>{uid}</code>.", reply_markup=admin_panel(), parse_mode="HTML")
    await state.clear()


@dp.callback_query(F.data == "admin:settier")
async def cb_settier(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminState.waiting_settier)
    await callback.message.edit_text(
        "⭐ Send: <code>user_id tier</code>\nTiers: free, premium, premium_plus",
        reply_markup=back_to_main(), parse_mode="HTML"
    )


@dp.message(AdminState.waiting_settier)
async def admin_settier(message: Message, state: FSMContext):
    parts = message.text.strip().split()
    if len(parts) != 2 or parts[1] not in GLOBAL_USE_LIMITS:
        await message.answer("❌ Format: <code>123456789 premium</code>", parse_mode="HTML")
        return
    try:
        uid = int(parts[0])
    except ValueError:
        await message.answer("❌ Invalid ID")
        return
    await db.set_tier(uid, parts[1])
    await message.answer(f"✅ Tier set to <code>{parts[1]}</code> for <code>{uid}</code>.",
                         reply_markup=admin_panel(), parse_mode="HTML")
    await state.clear()


@dp.callback_query(F.data == "admin:broadcast")
async def cb_broadcast(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(
        "📢 <b>Broadcast</b>\n\nChoose broadcast type:",
        reply_markup=broadcast_choice_kb(), parse_mode="HTML"
    )


@dp.callback_query(F.data == "bcast:text")
async def cb_broadcast_text(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminState.waiting_broadcast)
    await callback.message.edit_text("✍️ Send the message to broadcast:", reply_markup=back_to_main(), parse_mode="HTML")


@dp.callback_query(F.data == "bcast:forward")
async def cb_broadcast_forward(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminState.waiting_fwd_broadcast)
    await callback.message.edit_text(
        "↩️ <b>Forward Broadcast</b>\n\nForward any message to me and it will be forwarded to all users.",
        reply_markup=back_to_main(), parse_mode="HTML"
    )


@dp.message(AdminState.waiting_broadcast)
async def admin_broadcast_text(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    users, _ = await db.get_all_users_paginated(page=0, per_page=99999)
    sent, failed, blocked = 0, 0, 0
    status = await message.answer(f"📢 Broadcasting to {len(users)} users...")
    for i, u in enumerate(users):
        if u['banned']:
            continue
        try:
            await bot.send_message(u['user_id'], f"📢 <b>AKAZA Broadcast</b>\n\n{message.text}", parse_mode="HTML")
            sent += 1
        except TelegramBadRequest as e:
            if "blocked" in str(e).lower():
                blocked += 1
            failed += 1
        except Exception:
            failed += 1
        if (i + 1) % 20 == 0:
            try:
                await status.edit_text(f"📢 Progress: {i+1}/{len(users)} | Sent: {sent} | Failed: {failed}")
            except Exception:
                pass
    await status.edit_text(
        f"✅ <b>Broadcast Complete!</b>\n\n"
        f"✅ Sent: <code>{sent}</code>\n"
        f"❌ Failed: <code>{failed}</code>\n"
        f"🚫 Blocked: <code>{blocked}</code>",
        reply_markup=admin_panel(), parse_mode="HTML"
    )
    await state.clear()


@dp.message(AdminState.waiting_fwd_broadcast, F.forward_from or F.forward_from_chat)
async def admin_broadcast_forward(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    users, _ = await db.get_all_users_paginated(page=0, per_page=99999)
    sent, failed = 0, 0
    status = await message.answer(f"↩️ Forwarding to {len(users)} users...")
    for i, u in enumerate(users):
        if u['banned']:
            continue
        try:
            await message.forward(u['user_id'])
            sent += 1
        except Exception:
            failed += 1
        if (i + 1) % 20 == 0:
            try:
                await status.edit_text(f"↩️ {i+1}/{len(users)} | Sent: {sent} | Failed: {failed}")
            except Exception:
                pass
    await status.edit_text(
        f"✅ <b>Forward Broadcast Done!</b>\n\n"
        f"✅ Sent: <code>{sent}</code>\n❌ Failed: <code>{failed}</code>",
        reply_markup=admin_panel(), parse_mode="HTML"
    )
    await state.clear()


@dp.message(AdminState.waiting_fwd_broadcast)
async def admin_broadcast_fwd_wrong(message: Message):
    await message.answer("❌ Please <b>forward</b> a message (don't send a new one).")


# ═══════════════════════════════════════════════════════════════════════════
# BACKGROUND TASKS
# ═══════════════════════════════════════════════════════════════════════════
async def hourly_validator():
    """Re-checks pooled sessions. A session is only removed after it fails
    TWO consecutive cycles (1 hour apart) — a single timeout/network hiccup
    must never kill a valid session. Nothing is deleted on the first failure."""
    await asyncio.sleep(300)  # grace period after bot start
    fail_counts = {}  # session_id -> consecutive failed cycles
    while True:
        try:
            logger.info("[Validator] Starting cycle...")
            sessions, total = await db.get_all_global_sessions_paginated(page=0, per_page=99999)
            cleaned, kept, warned = 0, 0, 0
            for sess in sessions:
                sid = sess['id']
                path = sess['file_path']
                if not os.path.exists(path):
                    await db.update_global_session_status(sid, "deleted")
                    cleaned += 1
                    continue
                res = await validate_tdata_session(path, timeout=20)
                status = res.get("status")
                if status == "VALID":
                    fail_counts.pop(sid, None)
                    await db.update_global_session_status(sid, "valid")
                    kept += 1
                else:
                    reason = res.get("error") or status
                    fail_counts[sid] = fail_counts.get(sid, 0) + 1
                    logger.info("[Validator] FAIL %d/%d — session #%s: %s — %s",
                                fail_counts[sid], 2, sid, status, reason)
                    # Only remove after 2 consecutive failed cycles, and never
                    # on ERROR (local parse/disk issues say nothing about the session)
                    if fail_counts[sid] >= 2 and status in ("DEAD", "FROZEN"):
                        shutil.rmtree(path, ignore_errors=True)
                        await db.update_global_session_status(sid, "dead")
                        fail_counts.pop(sid, None)
                        cleaned += 1
                        logger.info("[Validator] Removed session #%s after 2 failed cycles (%s)", sid, reason)
                    else:
                        warned += 1
            logger.info("[Validator] Kept:%d Warned:%d Cleaned:%d", kept, warned, cleaned)
        except Exception as e:
            logger.error("[Validator] Error: %s", e)
        await asyncio.sleep(3600)


async def daily_reset_task():
    await asyncio.sleep(120)
    while True:
        try:
            now = datetime.now()
            next_reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            wait_seconds = (next_reset - now).total_seconds()
            logger.info("[DailyReset] Waiting %.1fh until midnight...", wait_seconds/3600)
            await asyncio.sleep(wait_seconds)
            async with aiosqlite.connect(DB_PATH) as adb:
                await adb.execute("UPDATE users SET global_uses_today=0, referral_count=0")
                await adb.commit()
            logger.info("[DailyReset] All daily limits reset!")
            await asyncio.sleep(60)
        except Exception as e:
            logger.error("[DailyReset] Error: %s", e)
            await asyncio.sleep(300)


# ═══════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════
async def main():
    logger.info("=" * 60)
    logger.info("AKAZA x Reffer BOT STARTING...")
    logger.info("ADMIN_ID: %s", ADMIN_ID)
    logger.info("TG_API_ID: %s", TG_API_ID)
    logger.info("BOT_TOKEN: %s...%s", BOT_TOKEN[:10], BOT_TOKEN[-5:])
    logger.info("=" * 60)

    await db.init()
    logger.info("[1/3] Database initialized")

    try:
        await init_mtproto()
        logger.info("[2/4] Telethon client connected (validation + referrals)")
    except Exception as e:
        logger.error("[2/4] Telethon init failed: %s", e)
        logger.critical("Cannot start without Telethon client!")
        return

    try:
        await init_pyro()
        logger.info("[3/4] Pyrogram download engine connected (2GB+ high-speed)")
    except Exception as e:
        logger.error("[3/4] Pyrogram init failed: %s", e)
        logger.critical("Cannot start without Pyrogram download engine!")
        return

    asyncio.create_task(hourly_validator())
    logger.info("[3/3] Hourly validator started")
    asyncio.create_task(daily_reset_task())
    logger.info("[4/3] Daily reset task started")

    logger.info("⚡ AKAZA x Reffer is LIVE! Send /start to the bot.")
    try:
        await dp.start_polling(bot)
    except Exception as e:
        logger.critical("POLLING CRASHED: %s", e)
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("AKAZA x Reffer stopped.")
