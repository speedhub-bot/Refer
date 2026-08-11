#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  AKAZA x Reffer — Telegram Bot Edition                               ║
║  Tdata Validator + Global Pool + Auto-Referral + Admin Panel         ║
║  Daily Limits | User Links | 24h Reset Cycle                         ║
╚══════════════════════════════════════════════════════════════════════╝
"""

import os
import io
import re
import sys
import json
import time
import shutil
import asyncio
import hashlib
import struct
import zipfile
import logging
from datetime import datetime, timedelta
from urllib.parse import urlparse, parse_qs
from typing import Optional, Dict, Any, List

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, 
    InlineKeyboardButton, FSInputFile
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

from pyaes import AESModeOfOperationECB as _AES_ECB
from telethon import TelegramClient, utils as telethon_utils
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession
from telethon.tl.functions.account import GetPasswordRequest
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import StartBotRequest
from telethon.tl.types import Channel, Chat

# ═══════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ═══════════════════════════════════════════════════════════════════════
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID  = int(os.getenv("ADMIN_ID", "5944410248"))
TG_API_ID = int(os.getenv("TG_API_ID", "33462430"))
TG_API_HASH = os.getenv("TG_API_HASH", "c55be1d2cb63e058d9c64bae4f0c4ec3").strip()
MTPROTO_DOWNLOAD_WORKERS = max(1, int(os.getenv("MTPROTO_DOWNLOAD_WORKERS", "8")))
MTPROTO_DOWNLOAD_PART_KB = min(1024, max(32, int(os.getenv("MTPROTO_DOWNLOAD_PART_KB", "512"))))

DB_PATH = "akaza_database.db"
TDATA_STORAGE = "tdata_storage"
GLOBAL_TDATA_DIR = "global_tdata"
TEMP_DIR = "temp_uploads"

REFERRAL_LIMITS = {
    "free": 5,
    "premium": 15,
    "premium_plus": 999_999
}

GLOBAL_USE_LIMITS = {
    "free": 1,
    "premium": 3,
    "premium_plus": 999_999
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger(__name__)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required. Set BOT_TOKEN in your deploy environment (e.g., Railway Variables).")

# ═══════════════════════════════════════════════════════════════════════
# FSM STATES
# ═══════════════════════════════════════════════════════════════════════
class AdminState(StatesGroup):
    waiting_link_name = State()
    waiting_link_url  = State()
    waiting_broadcast = State()
    waiting_ban_id    = State()
    waiting_unban_id  = State()
    waiting_settier   = State()
    waiting_global_tdata = State()

class UserState(StatesGroup):
    waiting_tdata_choice = State()
    waiting_tdata_upload = State()
    waiting_user_link_name = State()
    waiting_user_link_url = State()
    waiting_referral_target = State()

# ═══════════════════════════════════════════════════════════════════════
# TDATA CRYPTO & PARSER
# ═══════════════════════════════════════════════════════════════════════
_DC_IPS = {
    1: "149.154.175.53",
    2: "149.154.167.51",
    3: "149.154.175.100",
    4: "149.154.167.91",
    5: "91.108.56.130"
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
        iv1 = block
        iv2 = plain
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

def parse_referral_link(raw_link: str):
    if not raw_link:
        return None, None
    raw_link = raw_link.strip()
    bot_username = None
    start_param = ""
    if "t.me/" in raw_link or "telegram.me/" in raw_link:
        parsed = urlparse(raw_link)
        path = parsed.path.strip("/")
        bot_username = path
        qs = parse_qs(parsed.query)
        if "start" in qs:
            start_param = qs["start"][0]
    else:
        clean = raw_link.replace("@", "").strip()
        if "?start=" in clean:
            parts = clean.split("?start=")
            bot_username = parts[0]
            start_param = parts[1]
        elif " " in clean:
            parts = clean.split(" ", 1)
            bot_username = parts[0]
            start_param = parts[1]
        else:
            bot_username = clean
    if bot_username:
        bot_username = bot_username.replace("@", "").strip()
    return bot_username, start_param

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

async def validate_tdata_session(tdata_path: str, timeout: int = 15):
    try:
        main_dc, user_id, dc_keys = parse_tdata_session(tdata_path)
        if not dc_keys:
            return {"status": "DEAD", "error": "No auth keys"}
        dc_order = [main_dc] if main_dc in dc_keys else list(dc_keys.keys())[:1]
        for dc_id in dc_order:
            ip = _DC_IPS.get(dc_id, f"149.154.167.{50+dc_id*2}")
            sess = MemorySession()
            sess.set_dc(dc_id, ip, 443)
            sess.auth_key = AuthKey(dc_keys[dc_id])
            client = TelegramClient(sess, TG_API_ID, TG_API_HASH,
                                    timeout=timeout, connection_retries=2, retry_delay=1)
            try:
                await asyncio.wait_for(client.connect(), timeout=timeout)
                auth = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
                if not auth:
                    await client.disconnect()
                    continue
                me = await asyncio.wait_for(client.get_me(), timeout=timeout)
                if not me:
                    await client.disconnect()
                    return {"status": "DEAD", "error": "get_me returned None"}
                if getattr(me, 'deleted', False):
                    await client.disconnect()
                    return {"status": "FROZEN", "error": "Account is deleted"}

                has_2fa = False
                try:
                    pwd = await asyncio.wait_for(client(GetPasswordRequest()), timeout=timeout)
                    has_2fa = pwd.has_password
                except Exception:
                    pass

                premium = bool(getattr(me, 'premium', False))
                channels_count = 0
                groups_count = 0
                stars = 0
                try:
                    dialogs = await asyncio.wait_for(client.get_dialogs(limit=30), timeout=timeout)
                    for d in dialogs:
                        entity = d.entity
                        if isinstance(entity, Channel):
                            if entity.megagroup:
                                groups_count += 1
                            else:
                                channels_count += 1
                        elif isinstance(entity, Chat):
                            groups_count += 1
                except Exception:
                    pass
                try:
                    stars = getattr(me, 'stars_count', 0) or 0
                except Exception:
                    pass

                await client.disconnect()
                return {
                    "status": "VALID",
                    "dc": dc_id,
                    "user_id": me.id,
                    "username": f"@{me.username}" if me.username else "",
                    "phone": f"+{me.phone}" if me.phone else "",
                    "first_name": me.first_name or "",
                    "last_name": me.last_name or "",
                    "2fa": "2FA" if has_2fa else "NO2FA",
                    "premium": premium,
                    "channels": channels_count,
                    "groups": groups_count,
                    "stars": stars
                }
            except Exception as e:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                err_str = str(e).strip()
                if not err_str:
                    await asyncio.sleep(3)
                    continue
                return {"status": "DEAD", "error": err_str[:120]}
        return {"status": "DEAD", "error": "Session expired"}
    except Exception as e:
        return {"status": "ERROR", "error": str(e)[:120]}

async def execute_referral(tdata_path: str, bot_username: str, start_param: str, timeout: int = 15):
    try:
        main_dc, user_id, dc_keys = parse_tdata_session(tdata_path)
        if not dc_keys:
            return {"success": False, "error": "No auth keys"}
        dc_order = [main_dc] if main_dc in dc_keys else list(dc_keys.keys())[:1]
        for dc_id in dc_order:
            ip = _DC_IPS.get(dc_id, f"149.154.167.{50+dc_id*2}")
            sess = MemorySession()
            sess.set_dc(dc_id, ip, 443)
            sess.auth_key = AuthKey(dc_keys[dc_id])
            client = TelegramClient(sess, TG_API_ID, TG_API_HASH,
                                    timeout=timeout, connection_retries=2, retry_delay=1)
            try:
                await asyncio.wait_for(client.connect(), timeout=timeout)
                auth = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
                if not auth:
                    await client.disconnect()
                    continue

                try:
                    await asyncio.wait_for(client(JoinChannelRequest('new1_code')), timeout=10)
                except Exception:
                    pass

                bot_entity = await client.get_input_entity(bot_username)
                await asyncio.wait_for(
                    client(StartBotRequest(
                        bot=bot_entity,
                        peer=bot_entity,
                        start_param=start_param or "",
                    )),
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

async def download_zip_document(document, destination_path: str):
    fallback_error = None

    async def _download_via_mtproto():
        nonlocal fallback_error
        client = None
        try:
            input_location = telethon_utils.resolve_bot_file_id(document.file_id)
            if not input_location:
                return False
            client = TelegramClient(
                MemorySession(), TG_API_ID, TG_API_HASH,
                timeout=60, connection_retries=3, retry_delay=1
            )
            await client.start(bot_token=BOT_TOKEN)
            await client.download_file(
                input_location,
                file=destination_path,
                part_size_kb=MTPROTO_DOWNLOAD_PART_KB,
                workers=MTPROTO_DOWNLOAD_WORKERS
            )
            return True
        except Exception as e:
            fallback_error = e
            return False
        finally:
            if client:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    try:
        await bot.download(document, destination=destination_path)
        return True, None
    except TelegramBadRequest as e:
        if await _download_via_mtproto():
            return True, None
        return False, f"Telegram error: {e}; MTProto fallback failed: {fallback_error}"
    except TelegramNetworkError as e:
        if await _download_via_mtproto():
            return True, None
        return False, f"Network error: {e}; MTProto fallback failed: {fallback_error}"
    except Exception as e:
        if await _download_via_mtproto():
            return True, None
        logger.exception("Unexpected download error")
        return False, f"Unexpected error: {e}; MTProto fallback failed: {fallback_error}"

# ═══════════════════════════════════════════════════════════════════════
# DATABASE
# ═══════════════════════════════════════════════════════════════════════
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
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    tier TEXT DEFAULT 'free',
                    referral_count INTEGER DEFAULT 0,
                    global_uses_today INTEGER DEFAULT 0,
                    last_reset_date TEXT DEFAULT '',
                    banned INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS referral_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT,
                    url TEXT,
                    bot_username TEXT,
                    start_param TEXT,
                    added_by INTEGER,
                    active INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    referral_link_id INTEGER,
                    target_bot_username TEXT UNIQUE,
                    start_param TEXT,
                    global_session_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS global_tdata (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path TEXT UNIQUE,
                    main_dc INTEGER,
                    tg_user_id INTEGER,
                    tg_username TEXT,
                    tg_phone TEXT,
                    tg_first_name TEXT,
                    tg_last_name TEXT,
                    has_2fa TEXT,
                    is_premium INTEGER,
                    channels INTEGER,
                    groups INTEGER,
                    stars INTEGER,
                    status TEXT DEFAULT 'valid',
                    last_checked TIMESTAMP,
                    added_by INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            await db.commit()
            cur = await db.execute("SELECT COUNT(*) FROM referral_links")
            if (await cur.fetchone())[0] == 0:
                await db.execute(
                    """INSERT INTO referral_links (name, url, bot_username, start_param, added_by)
                       VALUES (?, ?, ?, ?, ?)""",
                    ("Default Referral", "https://t.me/MyReferrall_bot?start=5944410248",
                     "MyReferrall_bot", "5944410248", ADMIN_ID)
                )
                await db.commit()

    async def get_user(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def register_user(self, user_id: int, username: str, first_name: str):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """INSERT OR IGNORE INTO users (user_id, username, first_name, last_reset_date)
                   VALUES (?, ?, ?, ?)""",
                (user_id, username, first_name, datetime.now().strftime("%Y-%m-%d"))
            )
            await db.commit()

    async def reset_daily_limits_if_needed(self, user_id: int):
        today = datetime.now().strftime("%Y-%m-%d")
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT last_reset_date FROM users WHERE user_id = ?", (user_id,)
            )
            row = await cur.fetchone()
            if row and row[0] != today:
                await db.execute(
                    "UPDATE users SET global_uses_today = 0, last_reset_date = ? WHERE user_id = ?",
                    (today, user_id)
                )
                await db.commit()

    async def increment_global_use(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "UPDATE users SET global_uses_today = global_uses_today + 1 WHERE user_id = ?",
                (user_id,)
            )
            await db.commit()

    async def get_links(self, active_only: bool = True, user_id: int = None):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            if user_id is not None:
                sql = "SELECT * FROM referral_links WHERE added_by = ?"
                cur = await db.execute(sql, (user_id,))
            elif active_only:
                sql = "SELECT * FROM referral_links WHERE active = 1"
                cur = await db.execute(sql)
            else:
                sql = "SELECT * FROM referral_links"
                cur = await db.execute(sql)
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def add_link(self, name: str, url: str, added_by: int):
        bot_user, sp = parse_referral_link(url)
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "INSERT INTO referral_links (name, url, bot_username, start_param, added_by) VALUES (?, ?, ?, ?, ?)",
                (name, url, bot_user, sp, added_by)
            )
            await db.commit()
            return cur.lastrowid

    async def delete_link(self, link_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM referral_links WHERE id = ?", (link_id,))
            await db.commit()

    async def get_link_by_id(self, link_id: int):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM referral_links WHERE id = ?", (link_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def is_bot_referred(self, bot_username: str):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT r.*, u.username as referrer_username, u.user_id as referrer_id
                   FROM referrals r JOIN users u ON r.user_id = u.user_id
                   WHERE r.target_bot_username = ?""",
                (bot_username,)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def add_referral(self, user_id: int, link_id: int, bot_username: str,
                         start_param: str, session_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """INSERT INTO referrals (user_id, referral_link_id, target_bot_username,
                                          start_param, global_session_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (user_id, link_id, bot_username, start_param, session_id)
            )
            await db.execute(
                "UPDATE users SET referral_count = referral_count + 1 WHERE user_id = ?",
                (user_id,)
            )
            await db.commit()

    async def add_global_tdata(self, file_path: str, info: dict, added_by: int):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """INSERT INTO global_tdata
                   (file_path, main_dc, tg_user_id, tg_username, tg_phone,
                    tg_first_name, tg_last_name, has_2fa, is_premium, channels, groups, stars, last_checked, added_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (file_path, info.get("dc"), info.get("user_id"),
                 info.get("username"), info.get("phone"), info.get("first_name"),
                 info.get("last_name"), info.get("2fa"), int(info.get("premium", False)),
                 info.get("channels", 0), info.get("groups", 0), info.get("stars", 0),
                 datetime.now().isoformat(), added_by)
            )
            await db.commit()
            return cur.lastrowid

    async def get_valid_global_sessions(self):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM global_tdata WHERE status = 'valid' ORDER BY RANDOM()")
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_all_global_sessions(self):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM global_tdata ORDER BY created_at DESC")
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def update_global_session_status(self, session_id: int, status: str):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "UPDATE global_tdata SET status = ?, last_checked = ? WHERE id = ?",
                (status, datetime.now().isoformat(), session_id)
            )
            await db.commit()

    async def delete_global_session(self, session_id: int):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT file_path FROM global_tdata WHERE id = ?", (session_id,))
            row = await cur.fetchone()
            if row and row[0] and os.path.exists(row[0]):
                try:
                    shutil.rmtree(row[0], ignore_errors=True)
                except Exception:
                    pass
            await db.execute("DELETE FROM global_tdata WHERE id = ?", (session_id,))
            await db.commit()

    async def ban_user(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET banned = 1 WHERE user_id = ?", (user_id,))
            await db.commit()

    async def unban_user(self, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET banned = 0 WHERE user_id = ?", (user_id,))
            await db.commit()

    async def set_tier(self, user_id: int, tier: str):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET tier = ? WHERE user_id = ?", (tier, user_id))
            await db.commit()

    async def get_all_users(self):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM users ORDER BY created_at DESC")
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_all_referrals(self):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("""
                SELECT r.*, u.username as user_username, u.first_name as user_first_name,
                       rl.name as link_name
                FROM referrals r
                JOIN users u ON r.user_id = u.user_id
                JOIN referral_links rl ON r.referral_link_id = rl.id
                ORDER BY r.created_at DESC
            """)
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

# ═══════════════════════════════════════════════════════════════════════
# BOT SETUP
# ═══════════════════════════════════════════════════════════════════════
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
db = Database(DB_PATH)

# ═══════════════════════════════════════════════════════════════════════
# KEYBOARDS
# ═══════════════════════════════════════════════════════════════════════
def main_menu(user_id: int):
    kb = [
        [InlineKeyboardButton(text="🚀 Start Referral", callback_data="menu:refer")],
        [InlineKeyboardButton(text="➕ Add My Link", callback_data="menu:addlink")],
        [InlineKeyboardButton(text="📊 My Stats", callback_data="menu:stats")],
        [InlineKeyboardButton(text="💎 Tiers Info", callback_data="menu:tier")],
    ]
    if user_id == ADMIN_ID:
        kb.append([InlineKeyboardButton(text="🔧 Admin Panel", callback_data="menu:admin")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

def back_to_main():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Main Menu", callback_data="menu:main")]
    ])

def admin_panel():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌍 Add Global Tdata", callback_data="admin:addglobal"),
         InlineKeyboardButton(text="🌐 Global Pool", callback_data="admin:globalpool")],
        [InlineKeyboardButton(text="➕ Add Link", callback_data="admin:addlink"),
         InlineKeyboardButton(text="📋 All Links", callback_data="admin:links")],
        [InlineKeyboardButton(text="👥 Users", callback_data="admin:users"),
         InlineKeyboardButton(text="📈 Referrals", callback_data="admin:referrals")],
        [InlineKeyboardButton(text="🔨 Ban", callback_data="admin:ban"),
         InlineKeyboardButton(text="✅ Unban", callback_data="admin:unban")],
        [InlineKeyboardButton(text="⭐ Set Tier", callback_data="admin:settier"),
         InlineKeyboardButton(text="📢 Broadcast", callback_data="admin:broadcast")],
        [InlineKeyboardButton(text="⬅️ Main Menu", callback_data="menu:main")]
    ])

def tdata_choice_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌍 Use Global Tdata", callback_data="tdchoice:global")],
        [InlineKeyboardButton(text="📁 Upload My Tdata", callback_data="tdchoice:upload")],
        [InlineKeyboardButton(text="⬅️ Cancel", callback_data="menu:main")]
    ])

# ═══════════════════════════════════════════════════════════════════════
# USER HANDLERS
# ═══════════════════════════════════════════════════════════════════════
@dp.message(CommandStart())
async def cmd_start(message: Message):
    user = message.from_user
    await db.register_user(user.id, user.username or "", user.first_name or "")
    await message.answer(
        f"👋 <b>Welcome to AKAZA x Reffer, {user.first_name}!</b>\n\n"
        f"🤖 <b>Features:</b>\n\n"
        f"• Upload tdata or use our <b>Global Pool</b>\n\n"
        f"• Add your own referral links\n\n"
        f"• Auto-validate & execute referrals\n\n"
        f"📊 <b>Limits:</b>\n\n"
        f"• Free: 5 referrals | 1 global/day\n\n"
        f"• Premium: 15 referrals | 3 global/day\n\n"
        f"• Premium+: Unlimited | Unlimited\n\n"
        f"<i>Global tdata usage & referral limits reset every 24h.</i>",
        reply_markup=main_menu(user.id),
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "menu:main")
async def cb_main(callback: CallbackQuery):
    await callback.message.edit_text(
        "🏠 <b>AKAZA x Reffer — Main Menu</b>",
        reply_markup=main_menu(callback.from_user.id),
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "menu:tier")
async def cb_tier(callback: CallbackQuery):
    text = (
        "💎 <b>AKAZA Tier System</b>\n\n"
        "🆓 <b>Free</b>\n\n"
        "   Referrals: 5 max\n\n"
        "   Global Tdata: 1/day\n\n"
        "⭐ <b>Premium</b>\n\n"
        "   Referrals: 15 max\n\n"
        "   Global Tdata: 3/day\n\n"
        "👑 <b>Premium Plus</b>\n\n"
        "   Referrals: Unlimited\n\n"
        "   Global Tdata: Unlimited\n\n"
        "Contact admin to upgrade."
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
    text = (
        f"📊 <b>Your AKAZA Stats</b>\n\n"
        f"👤 Name: <code>{u['first_name']}</code>\n\n"
        f"🔰 Tier: <code>{u['tier'].upper()}</code>\n\n"
        f"📤 Referrals: <code>{u['referral_count']} / {ref_limit if u['tier'] != 'premium_plus' else '∞'}</code>\n\n"
        f"🌍 Global Uses Today: <code>{u['global_uses_today']} / {glob_limit if u['tier'] != 'premium_plus' else '∞'}</code>\n\n"
        f"🚫 Banned: <code>{'YES' if u['banned'] else 'NO'}</code>\n\n"
    )
    await callback.message.edit_text(text, reply_markup=back_to_main(), parse_mode="HTML")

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
    # Check referral tier limit
    ref_limit = REFERRAL_LIMITS.get(u['tier'], 5)
    user_links = await db.get_links(user_id=user_id)
    if len(user_links) >= ref_limit:
        await callback.answer(
            f"Link limit reached ({len(user_links)}/{ref_limit}). Upgrade tier.",
            show_alert=True
        )
        return
    await state.set_state(UserState.waiting_user_link_name)
    await callback.message.edit_text(
        "➕ <b>Add Your Referral Link</b>\n\nStep 1/2: Send the <b>name</b> for this link:",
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
        await message.answer("❌ Invalid URL. Try again.")
        return
    lid = await db.add_link(name, url, message.from_user.id)
    await message.answer(
        f"✅ <b>Link Added!</b>\n\nID: <code>{lid}</code>\nName: <code>{name}</code>\nBot: @{bot_u}",
        reply_markup=main_menu(message.from_user.id),
        parse_mode="HTML"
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
    u = await db.get_user(user_id)  # refresh
    ref_limit = REFERRAL_LIMITS.get(u['tier'], 5)
    if u['referral_count'] >= ref_limit:
        await callback.answer(
            f"Referral limit reached ({u['referral_count']}/{ref_limit}). Upgrade tier.",
            show_alert=True
        )
        return
    await state.set_state(UserState.waiting_tdata_choice)
    await callback.message.edit_text(
        "🚀 <b>Start Referral</b>\n\n"
        "Choose how to provide tdata session:",
        reply_markup=tdata_choice_kb(),
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "tdchoice:global")
async def cb_use_global(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    await db.reset_daily_limits_if_needed(user_id)
    u = await db.get_user(user_id)
    glob_limit = GLOBAL_USE_LIMITS.get(u['tier'], 1)
    if u['global_uses_today'] >= glob_limit:
        await callback.answer(
            f"Daily global limit reached ({u['global_uses_today']}/{glob_limit}).",
            show_alert=True
        )
        return
    # Pick link
    links = await db.get_links(active_only=True)
    if not links:
        await callback.answer("No links available.", show_alert=True)
        return
    kb = []
    for link in links:
        kb.append([InlineKeyboardButton(
            text=f"🔗 {link['name']}", callback_data=f"refg:pick:{link['id']}"
        )])
    kb.append([InlineKeyboardButton(text="⬅️ Back", callback_data="menu:refer")])
    await callback.message.edit_text(
        "🎯 <b>Select target to refer (Global Tdata):</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
        parse_mode="HTML"
    )

@dp.callback_query(F.data.startswith("refg:pick:"))
async def cb_global_pick_link(callback: CallbackQuery, state: FSMContext):
    link_id = int(callback.data.split(":")[2])
    link = await db.get_link_by_id(link_id)
    if not link or not link['active']:
        await callback.answer("Link not found", show_alert=True)
        return
    # Check global duplicate
    existing = await db.is_bot_referred(link['bot_username'])
    if existing:
        await callback.message.edit_text(
            f"⚠️ <b>Already Referred!</b>\n\n"
            f"🤖 Bot: @{link['bot_username']}\n\n"
            f"👤 By: <code>@{existing['referrer_username'] or existing['referrer_id']}</code>\n\n"
            f"🕐 {existing['created_at']}",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        return
    # Get global session
    sessions = await db.get_valid_global_sessions()
    if not sessions:
        await callback.message.edit_text(
            "❌ <b>No global tdata available right now.</b>\n\n"
            "Please try again later or upload your own.",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        return
    session = sessions[0]
    await callback.message.edit_text(
        f"🌍 <b>Using Global Tdata</b>\n\n"
        f"👤 Session: <code>{session['tg_first_name'] or 'Unknown'}</code>\n\n"
        f"📱 {session['tg_phone'] or 'N/A'}\n\n"
        f"🚀 Executing referral to <b>@{link['bot_username']}</b>...",
        parse_mode="HTML"
    )
    ref_res = await execute_referral(
        session['file_path'], link['bot_username'], link['start_param'] or "", timeout=15
    )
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
        f"🤖 Referred to: @{link['bot_username']}\n\n"
        f"🌍 Used: Global Tdata\n\n"
        f"✅ Global uses today updated.",
        reply_markup=main_menu(callback.from_user.id),
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "tdchoice:upload")
async def cb_upload_tdata(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserState.waiting_tdata_upload)
    await callback.message.edit_text(
        "📁 <b>Upload Your Tdata</b>\n\n"
        "Send me your <b>tdata folder as a ZIP file</b>.\n\n"
        "<i>ℹ️ If valid, your tdata will be added to our Global Pool automatically.</i>",
        reply_markup=back_to_main(),
        parse_mode="HTML"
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
    if not file_name.endswith(".zip"):
        await message.answer("❌ Send a valid ZIP file.", parse_mode="HTML")
        return

    status_msg = await message.answer("⏳ Downloading...")
    ts = int(time.time())
    temp_base = os.path.join(TEMP_DIR, f"{user_id}_{ts}")
    os.makedirs(temp_base, exist_ok=True)
    zip_path = os.path.join(temp_base, "upload.zip")

    ok, error = await download_zip_document(doc, zip_path)
    if not ok:
        logger.error(f"Download error: {error}")
        await status_msg.edit_text(
            "❌ Download failed.\n\n"
            "Make sure the file is a valid .zip and not too large, then try again.",
            parse_mode="HTML"
        )
        shutil.rmtree(temp_base, ignore_errors=True)
        await state.clear()
        return

    await status_msg.edit_text("📦 Extracting...")
    try:
        with zipfile.ZipFile(zip_path, 'r') as z:
            z.extractall(temp_base)
    except Exception:
        await status_msg.edit_text("❌ Invalid ZIP.")
        shutil.rmtree(temp_base, ignore_errors=True)
        await state.clear()
        return

    tdata_path = None
    for root, dirs, files in os.walk(temp_base):
        if os.path.basename(root).lower() == "tdata" and "key_datas" in files:
            tdata_path = root
            break
    if not tdata_path:
        direct = os.path.join(temp_base, "tdata")
        if os.path.isdir(direct) and os.path.exists(os.path.join(direct, "key_datas")):
            tdata_path = direct

    if not tdata_path:
        await status_msg.edit_text("❌ <b>tdata folder not found.</b>", parse_mode="HTML")
        shutil.rmtree(temp_base, ignore_errors=True)
        await state.clear()
        return

    await status_msg.edit_text("🔍 Validating session...", parse_mode="HTML")
    res = await validate_tdata_session(tdata_path, timeout=15)

    if res.get("status") != "VALID":
        err = res.get("error", "Unknown")
        await status_msg.edit_text(
            f"❌ <b>Invalid Session</b>\n\nReason: <code>{err}</code>\n\n<i>Deleted.</i>",
            parse_mode="HTML"
        )
        shutil.rmtree(temp_base, ignore_errors=True)
        await state.clear()
        return

    # Move to global pool
    global_path = os.path.join(GLOBAL_TDATA_DIR, f"global_{user_id}_{ts}_tdata")
    shutil.move(tdata_path, global_path)
    shutil.rmtree(temp_base, ignore_errors=True)

    # Add to global pool DB
    session_db_id = await db.add_global_tdata(global_path, res, user_id)

    # Now ask which link to refer
    links = await db.get_links(active_only=True)
    if not links:
        await status_msg.edit_text(
            f"✅ <b>Tdata Valid & Added to Global Pool!</b>\n\n"
            f"👤 {res.get('first_name','')} {res.get('last_name','')}\n\n"
            f"📱 {res.get('phone','N/A')}\n\n"
            f"<i>No referral links available to execute.</i>",
            reply_markup=main_menu(user_id), parse_mode="HTML"
        )
        await state.clear()
        return

    await state.update_data(uploaded_global_id=session_db_id)
    kb = []
    for link in links:
        kb.append([InlineKeyboardButton(
            text=f"🔗 {link['name']}", callback_data=f"refu:pick:{link['id']}"
        )])
    kb.append([InlineKeyboardButton(text="⬅️ Skip", callback_data="menu:main")])
    await status_msg.edit_text(
        f"✅ <b>Tdata Valid & Auto-Added to Global Pool!</b>\n\n"
        f"👤 <code>{res.get('first_name','')} {res.get('last_name','')}</code>\n\n"
        f"📱 <code>{res.get('phone','N/A')}</code>\n\n"
        f"🔒 2FA: <code>{res.get('2fa')}</code>\n\n"
        f"💎 Premium: <code>{'Yes' if res.get('premium') else 'No'}</code>\n\n"
        f"🎯 <b>Select target to refer now:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
        parse_mode="HTML"
    )

@dp.callback_query(F.data.startswith("refu:pick:"))
async def cb_user_upload_refer(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    link_id = int(callback.data.split(":")[2])
    link = await db.get_link_by_id(link_id)
    if not link:
        await callback.answer("Link not found", show_alert=True)
        return
    existing = await db.is_bot_referred(link['bot_username'])
    if existing:
        await callback.message.edit_text(
            f"⚠️ <b>Already Referred!</b>\n\n"
            f"🤖 Bot: @{link['bot_username']}\n\n"
            f"👤 By: <code>@{existing['referrer_username'] or existing['referrer_id']}</code>",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        await state.clear()
        return
    data = await state.get_data()
    global_id = data.get("uploaded_global_id")
    if not global_id:
        await callback.answer("Session expired", show_alert=True)
        return
    session = None
    sessions = await db.get_all_global_sessions()
    for s in sessions:
        if s['id'] == global_id:
            session = s
            break
    if not session:
        await callback.answer("Global session not found", show_alert=True)
        await state.clear()
        return

    await callback.message.edit_text(
        f"🚀 <b>Executing referral...</b>\n🤖 @{link['bot_username']}", parse_mode="HTML"
    )
    ref_res = await execute_referral(
        session['file_path'], link['bot_username'], link['start_param'] or "", timeout=15
    )
    if not ref_res.get("success"):
        await callback.message.edit_text(
            f"❌ <b>Referral Failed!</b>\n\nReason: <code>{ref_res.get('error')}</code>",
            reply_markup=back_to_main(), parse_mode="HTML"
        )
        await state.clear()
        return
    await db.add_referral(user_id, link_id, link['bot_username'],
                          link['start_param'] or "", global_id)
    await callback.message.edit_text(
        f"🎉 <b>Referral Successful!</b>\n\n"
        f"🤖 Referred to: @{link['bot_username']}\n\n"
        f"📁 Used: Your uploaded tdata (now in Global Pool)\n\n"
        f"✅ Count updated.",
        reply_markup=main_menu(user_id),
        parse_mode="HTML"
    )
    await state.clear()

@dp.message(UserState.waiting_tdata_upload)
async def wrong_tdata_upload(message: Message):
    await message.answer("❌ Please send a ZIP file containing your tdata folder.")

# ═══════════════════════════════════════════════════════════════════════
# ADMIN HANDLERS
# ═══════════════════════════════════════════════════════════════════════
@dp.callback_query(F.data == "menu:admin")
async def cb_admin(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Forbidden", show_alert=True)
        return
    await callback.message.edit_text("🔧 <b>AKAZA Admin Panel</b>", reply_markup=admin_panel(), parse_mode="HTML")

@dp.callback_query(F.data == "admin:addglobal")
async def cb_add_global(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminState.waiting_global_tdata)
    await callback.message.edit_text(
        "🌍 <b>Add Global Tdata</b>\n\n"
        "Send me the <b>tdata ZIP</b> to add to the global pool:",
        reply_markup=back_to_main(), parse_mode="HTML"
    )

@dp.message(AdminState.waiting_global_tdata, F.document)
async def admin_process_global_tdata(message: Message, state: FSMContext):
    doc = message.document
    file_name = (doc.file_name or "").lower()
    if not file_name.endswith(".zip"):
        await message.answer("❌ Send a ZIP file.")
        return
    status_msg = await message.answer("⏳ Processing...")
    ts = int(time.time())
    temp_base = os.path.join(TEMP_DIR, f"admin_{ts}")
    os.makedirs(temp_base, exist_ok=True)
    zip_path = os.path.join(temp_base, "upload.zip")
    ok, error = await download_zip_document(doc, zip_path)
    if not ok:
        logger.error(f"Admin ZIP download error: {error}")
        await status_msg.edit_text(
            "❌ Download failed.\n\n"
            "Please ensure this is a valid .zip and try again."
        )
        shutil.rmtree(temp_base, ignore_errors=True)
        return
    try:
        with zipfile.ZipFile(zip_path, 'r') as z:
            z.extractall(temp_base)
    except Exception:
        await status_msg.edit_text("❌ Invalid ZIP.")
        shutil.rmtree(temp_base, ignore_errors=True)
        return
    tdata_path = None
    for root, dirs, files in os.walk(temp_base):
        if os.path.basename(root).lower() == "tdata" and "key_datas" in files:
            tdata_path = root
            break
    if not tdata_path:
        direct = os.path.join(temp_base, "tdata")
        if os.path.isdir(direct) and os.path.exists(os.path.join(direct, "key_datas")):
            tdata_path = direct
    if not tdata_path:
        await status_msg.edit_text("❌ tdata not found in ZIP.")
        shutil.rmtree(temp_base, ignore_errors=True)
        return
    res = await validate_tdata_session(tdata_path, timeout=15)
    if res.get("status") != "VALID":
        await status_msg.edit_text(f"❌ Invalid session: <code>{res.get('error')}</code>", parse_mode="HTML")
        shutil.rmtree(temp_base, ignore_errors=True)
        return
    global_path = os.path.join(GLOBAL_TDATA_DIR, f"admin_{ts}_tdata")
    shutil.move(tdata_path, global_path)
    shutil.rmtree(temp_base, ignore_errors=True)
    sid = await db.add_global_tdata(global_path, res, ADMIN_ID)
    await status_msg.edit_text(
        f"✅ <b>Global Tdata Added!</b>\n\n"
        f"ID: <code>{sid}</code>\n\n"
        f"👤 <code>{res.get('first_name','')} {res.get('last_name','')}</code>\n\n"
        f"📱 <code>{res.get('phone','N/A')}</code>\n\n"
        f"🔒 <code>{res.get('2fa')}</code>",
        reply_markup=admin_panel(), parse_mode="HTML"
    )
    await state.clear()

@dp.message(AdminState.waiting_global_tdata)
async def wrong_admin_global(message: Message):
    await message.answer("❌ Send a ZIP file.")

@dp.callback_query(F.data == "admin:globalpool")
async def cb_global_pool(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    sessions = await db.get_all_global_sessions()
    if not sessions:
        await callback.answer("No global tdata", show_alert=True)
        return
    text = "🌐 <b>Global Tdata Pool</b>\n\n"
    kb = []
    for s in sessions[:30]:
        status_emoji = "🟢" if s['status'] == 'valid' else "🔴"
        text += (f"{status_emoji} <code>{s['id']}</code> | "
                 f"<code>{s['tg_first_name'] or '-'}</code> | "
                 f"{s['tg_phone'] or 'N/A'} | {s['status']}\n")
        kb.append([InlineKeyboardButton(
            text=f"🗑 Del #{s['id']}", callback_data=f"admin:delglob:{s['id']}"
        )])
    kb.append([InlineKeyboardButton(text="⬅️ Back", callback_data="menu:admin")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")

@dp.callback_query(F.data.startswith("admin:delglob:"))
async def cb_del_global(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    sid = int(callback.data.split(":")[2])
    await db.delete_global_session(sid)
    await callback.answer("Deleted", show_alert=True)
    await cb_global_pool(callback)

@dp.callback_query(F.data == "admin:addlink")
async def cb_admin_addlink(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminState.waiting_link_name)
    await callback.message.edit_text(
        "➕ <b>Add Link (Admin)</b>\n\nStep 1/2: Send the name:",
        reply_markup=back_to_main(), parse_mode="HTML"
    )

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
    await message.answer(
        f"✅ Link Added!\nID: <code>{lid}</code>\nBot: @{bot_u}",
        reply_markup=admin_panel(), parse_mode="HTML"
    )
    await state.clear()

@dp.callback_query(F.data == "admin:links")
async def cb_admin_links(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    links = await db.get_links(active_only=False)
    if not links:
        await callback.answer("No links", show_alert=True)
        return
    text = "📋 <b>All Links</b>\n\n"
    kb = []
    for link in links:
        status = "🟢" if link['active'] else "🔴"
        owner = "👑Admin" if link['added_by'] == ADMIN_ID else f"👤{link['added_by']}"
        text += f"{status} <code>{link['id']}</code> | {owner} | <b>{link['name']}</b> → @{link['bot_username']}\n\n"
        kb.append([InlineKeyboardButton(text=f"🗑 Del #{link['id']}", callback_data=f"admin:dellink:{link['id']}")])
    kb.append([InlineKeyboardButton(text="⬅️ Back", callback_data="menu:admin")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")

@dp.callback_query(F.data.startswith("admin:dellink:"))
async def cb_admin_dellink(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    link_id = int(callback.data.split(":")[2])
    await db.delete_link(link_id)
    await callback.answer("Deleted", show_alert=True)
    await cb_admin_links(callback)

@dp.callback_query(F.data == "admin:users")
async def cb_admin_users(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    users = await db.get_all_users()
    if not users:
        await callback.answer("No users", show_alert=True)
        return
    text = "👥 <b>Users</b>\n\n"
    for u in users[:50]:
        ban_icon = "🚫" if u['banned'] else "✅"
        text += (f"{ban_icon} <code>{u['user_id']}</code> | @{u['username'] or '-'} | "
                 f"<b>{u['tier']}</b> | Refs:{u['referral_count']} | GlobalToday:{u['global_uses_today']}\n")
    await callback.message.edit_text(text, reply_markup=admin_panel(), parse_mode="HTML")

@dp.callback_query(F.data == "admin:referrals")
async def cb_admin_refs(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    refs = await db.get_all_referrals()
    if not refs:
        await callback.answer("No referrals", show_alert=True)
        return
    text = "📈 <b>All Referrals</b>\n\n"
    for r in refs[:40]:
        text += (f"👤 <code>{r['user_id']}</code> (@{r['user_username'] or '-'})\n\n"
                 f"   → 🤖 @{r['target_bot_username']} | {r['link_name']}\n\n"
                 f"   🕐 {r['created_at']}\n\n")
    await callback.message.edit_text(text, reply_markup=admin_panel(), parse_mode="HTML")

@dp.callback_query(F.data == "admin:ban")
async def cb_ban(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminState.waiting_ban_id)
    await callback.message.edit_text("🔨 Send user_id to ban:", reply_markup=back_to_main(), parse_mode="HTML")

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
    if callback.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminState.waiting_unban_id)
    await callback.message.edit_text("✅ Send user_id to unban:", reply_markup=back_to_main(), parse_mode="HTML")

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
    if callback.from_user.id != ADMIN_ID:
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
    await message.answer(f"✅ Tier set.", reply_markup=admin_panel(), parse_mode="HTML")
    await state.clear()

@dp.callback_query(F.data == "admin:broadcast")
async def cb_broadcast(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminState.waiting_broadcast)
    await callback.message.edit_text("📢 Send broadcast message:", reply_markup=back_to_main(), parse_mode="HTML")

@dp.message(AdminState.waiting_broadcast)
async def admin_broadcast(message: Message, state: FSMContext):
    users = await db.get_all_users()
    sent = 0
    failed = 0
    for u in users:
        try:
            await bot.send_message(u['user_id'], f"📢 <b>Broadcast:</b>\n\n{message.text}", parse_mode="HTML")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await message.answer(f"✅ Done! Sent:{sent} Failed:{failed}", reply_markup=admin_panel(), parse_mode="HTML")
    await state.clear()

# ═══════════════════════════════════════════════════════════════════════
# BACKGROUND TASKS
# ═══════════════════════════════════════════════════════════════════════
async def hourly_validator():
    await asyncio.sleep(60)
    while True:
        try:
            logger.info("[Validator] Starting cycle...")
            sessions = await db.get_all_global_sessions()
            cleaned = 0
            kept = 0
            for sess in sessions:
                sid = sess['id']
                path = sess['file_path']
                if not os.path.exists(path):
                    await db.update_global_session_status(sid, "deleted")
                    cleaned += 1
                    continue
                res = await validate_tdata_session(path, timeout=12)
                if res.get("status") != "VALID":
                    try:
                        shutil.rmtree(path, ignore_errors=True)
                    except Exception:
                        pass
                    await db.update_global_session_status(sid, "dead")
                    cleaned += 1
                else:
                    await db.update_global_session_status(sid, "valid")
                    kept += 1
            logger.info(f"[Validator] Kept:{kept} Cleaned:{cleaned}")
        except Exception as e:
            logger.error(f"[Validator] Error: {e}")
        await asyncio.sleep(3600)

async def daily_reset_task():
    await asyncio.sleep(120)
    while True:
        try:
            now = datetime.now()
            next_reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            wait_seconds = (next_reset - now).total_seconds()
            logger.info(f"[DailyReset] Waiting {wait_seconds/3600:.1f}h until midnight...")
            await asyncio.sleep(wait_seconds)
            async with aiosqlite.connect(DB_PATH) as adb:
                await adb.execute("UPDATE users SET global_uses_today = 0, referral_count = 0")
                await adb.commit()
            logger.info("[DailyReset] All daily limits reset!")
            await asyncio.sleep(60)
        except Exception as e:
            logger.error(f"[DailyReset] Error: {e}")
            await asyncio.sleep(300)

# ═══════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════
async def main():
    await db.init()
    asyncio.create_task(hourly_validator())
    asyncio.create_task(daily_reset_task())
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("AKAZA x Reffer stopped.")
