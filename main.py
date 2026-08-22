# Single-file build assembled from the supplied bot modules.

import asyncio
import html
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

import psutil

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    TelegramObject,
)

# ── Windows cp1252 fix ────────────────────────────────────────────────────────
# On Windows RDP, sys.stdout and sys.stderr default to the system code page
# (usually cp1252). Any emoji or non-ASCII character in a log message will
# raise UnicodeEncodeError and crash the bot immediately.
# Reconfigure both streams to UTF-8 before anything else runs.
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr.encoding and sys.stderr.encoding.lower() != "utf-8":
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
# ─────────────────────────────────────────────────────────────────────────────

# ── config.py ────────────────────────────────────────────────────────────────
ADMIN_ID         = 6013092363
MASTER_BOT_TOKEN = "8615315287:AAFmzxLHRFtT0uBp6teqdTaj8m7kSWF8gek"
BASE_DIR         = os.path.dirname(os.path.abspath(__file__))
BOTS_BASE_DIR    = os.path.join(BASE_DIR, "bots")
PYTHON_PATH      = sys.executable
os.makedirs(BOTS_BASE_DIR, exist_ok=True)

# ── user_db.py ────────────────────────────────────────────────────────────────

# users.json lives alongside this script so the path is stable regardless
# of which working directory the process is launched from.
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.json")
BOT_LIMIT_SETTINGS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "bot_limit_settings.json",
)
DEPLOYMENT_SETTINGS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "deployment_settings.json",
)
DEPLOYMENT_ACCESS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "deployment_access.json",
)
REQUIRED_CHANNELS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "required_channels.json",
)
ADMIN_IDS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "admins.json",
)


def load_users() -> dict:
    """Return the full user dict from disk; empty dict on any error."""
    if not os.path.exists(DB_PATH):
        return {}
    try:
        with open(DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_users(users: dict) -> None:
    """Atomically persist the user dict to disk."""
    with open(DB_PATH, "w", encoding="utf-8") as f:
        json.dump(users, f, ensure_ascii=False, indent=2)


def load_admin_ids() -> set[int]:
    """Return persisted admin IDs, always including the master ADMIN_ID."""
    admin_ids = {ADMIN_ID}
    if not os.path.exists(ADMIN_IDS_PATH):
        return admin_ids
    try:
        with open(ADMIN_IDS_PATH, "r", encoding="utf-8") as f:
            saved_ids = json.load(f)
        if isinstance(saved_ids, list):
            admin_ids.update(
                int(user_id)
                for user_id in saved_ids
                if isinstance(user_id, int) or (
                    isinstance(user_id, str) and user_id.isdigit()
                )
            )
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        pass
    return admin_ids


def save_admin_ids(admin_ids: set[int]) -> None:
    """Persist admin IDs without ever removing the master admin."""
    with open(ADMIN_IDS_PATH, "w", encoding="utf-8") as f:
        json.dump(sorted({ADMIN_ID, *admin_ids}), f, ensure_ascii=False, indent=2)


def is_deployment_enabled() -> bool:
    """Return the global deployment switch; enabled by default."""
    if not os.path.exists(DEPLOYMENT_SETTINGS_PATH):
        return True
    try:
        with open(DEPLOYMENT_SETTINGS_PATH, "r", encoding="utf-8") as f:
            settings = json.load(f)
        return settings.get("deployment_enabled", True) is True
    except (json.JSONDecodeError, OSError, AttributeError):
        return True


def set_deployment_enabled(enabled: bool) -> None:
    """Persist the global deployment switch."""
    with open(DEPLOYMENT_SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump({"deployment_enabled": enabled}, f, ensure_ascii=False, indent=2)


def load_deployment_access() -> dict[str, Any]:
    """Return users allowed to deploy while global deployment is disabled."""
    if not os.path.exists(DEPLOYMENT_ACCESS_PATH):
        return {}
    try:
        with open(DEPLOYMENT_ACCESS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return {
            str(user_id): record
            for user_id, record in data.items()
            if str(user_id).isdigit() and isinstance(record, (str, dict))
        }
    except (json.JSONDecodeError, OSError, TypeError):
        return {}


def save_deployment_access(access: dict[str, Any]) -> None:
    """Persist deployment exceptions atomically enough for this single-process bot."""
    with open(DEPLOYMENT_ACCESS_PATH, "w", encoding="utf-8") as f:
        json.dump(access, f, ensure_ascii=False, indent=2)


def grant_deployment_access(user_id: int, expires_at: str) -> bool:
    """Grant deployment access; return False if it already exists."""
    access = load_deployment_access()
    uid = str(user_id)
    if uid in access and has_deployment_access(user_id):
        return False
    access[uid] = {
        "granted_at": datetime.now().astimezone().isoformat(),
        "expires_at": expires_at,
    }
    save_deployment_access(access)
    return True


def revoke_deployment_access(user_id: int | str) -> bool:
    """Revoke deployment access; return False if it was not granted."""
    access = load_deployment_access()
    uid = str(user_id)
    if uid not in access:
        return False
    access.pop(uid)
    save_deployment_access(access)
    return True


def has_deployment_access(user_id: int | str) -> bool:
    record = load_deployment_access().get(str(user_id))
    if record is None:
        return False
    if isinstance(record, str):
        # Backward compatibility for access granted by the previous version.
        return True
    expires_at = record.get("expires_at")
    if not expires_at:
        return True
    try:
        expiry = datetime.fromisoformat(expires_at)
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return datetime.now().astimezone() < expiry
    except (TypeError, ValueError):
        return False


def load_required_channels() -> dict[str, dict]:
    """Return required channel records keyed by Telegram chat ID."""
    if not os.path.exists(REQUIRED_CHANNELS_PATH):
        return {}
    try:
        with open(REQUIRED_CHANNELS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError, TypeError):
        return {}


def save_required_channels(channels: dict[str, dict]) -> None:
    with open(REQUIRED_CHANNELS_PATH, "w", encoding="utf-8") as f:
        json.dump(channels, f, ensure_ascii=False, indent=2)


def add_required_channel(chat_id: int | str, name: str, link: str) -> bool:
    channels = load_required_channels()
    key = str(chat_id)
    if key in channels:
        return False
    channels[key] = {
        "chat_id": int(chat_id),
        "name": name,
        "link": link,
        "added_at": datetime.now().astimezone().isoformat(),
    }
    save_required_channels(channels)
    return True


def remove_required_channel(chat_id: int | str) -> bool:
    channels = load_required_channels()
    key = str(chat_id)
    if key not in channels:
        return False
    channels.pop(key)
    save_required_channels(channels)
    return True


def add_admin(user_id: int) -> bool:
    """Add a user to the admin list; return False if already an admin."""
    admin_ids = load_admin_ids()
    if user_id in admin_ids:
        return False
    admin_ids.add(user_id)
    save_admin_ids(admin_ids)
    return True


def remove_admin(user_id: int) -> bool:
    """Remove a non-master admin; return False if removal is not allowed."""
    if user_id == ADMIN_ID:
        return False
    admin_ids = load_admin_ids()
    if user_id not in admin_ids:
        return False
    admin_ids.remove(user_id)
    save_admin_ids(admin_ids)
    return True


def load_bot_limit_settings() -> dict:
    """Return the persisted global bot-limit settings."""
    if not os.path.exists(BOT_LIMIT_SETTINGS_PATH):
        return {}
    try:
        with open(BOT_LIMIT_SETTINGS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def get_default_bot_limit() -> int | None:
    """Return the global default bot limit; None means unlimited."""
    value = load_bot_limit_settings().get("default_bot_limit")
    if isinstance(value, int) and value >= 0:
        return value
    return None


def set_default_bot_limit(limit: int | None) -> None:
    """Persist the global default bot limit."""
    with open(BOT_LIMIT_SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump({"default_bot_limit": limit}, f, ensure_ascii=False, indent=2)


def register_user(user_id: int, username: str) -> None:
    """Insert a new user or refresh their username. Never overwrites is_blocked."""
    users = load_users()
    uid = str(user_id)
    if uid not in users:
        users[uid] = {
            "user_id": user_id,
            "username": username or "",
            "is_blocked": False,
            "bot_limit": None,
            "hosting_expires_at": None,
            "registered_at": datetime.utcnow().isoformat(),
        }
        save_users(users)
    elif users[uid].get("username") != (username or ""):
        users[uid]["username"] = username or ""
        save_users(users)


def is_blocked(user_id: int) -> bool:
    users = load_users()
    return users.get(str(user_id), {}).get("is_blocked", False)


def get_user(user_id: int) -> dict | None:
    return load_users().get(str(user_id))


def get_all_users() -> dict:
    return load_users()


def get_bot_limit(user_id: int | str) -> int | None:
    """Return the user's limit, falling back to the global default."""
    value = load_users().get(str(user_id), {}).get("bot_limit")
    if isinstance(value, int) and value >= 0:
        return value
    return get_default_bot_limit()


def set_bot_limit(user_id: int | str, limit: int | None) -> bool:
    """Persist a bot limit for an existing user; None removes the limit."""
    users = load_users()
    uid = str(user_id)
    if uid not in users:
        return False
    users[uid]["bot_limit"] = limit
    save_users(users)
    return True


def add_user_hosting_limit(
    user_id: int | str,
    duration_seconds: int,
    bot_limit_add: int,
) -> tuple[bool, int | None, str]:
    """Extend a user's hosting time and add to their bot limit."""
    users = load_users()
    uid = str(user_id)
    if uid not in users:
        return False, None, ""

    user = users[uid]
    current_limit = get_bot_limit(user_id)
    new_limit = None if current_limit is None else current_limit + bot_limit_add
    user["bot_limit"] = new_limit

    now = datetime.now().astimezone()
    current_expiry = user.get("hosting_expires_at")
    try:
        expiry = datetime.fromisoformat(current_expiry) if current_expiry else now
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=now.tzinfo)
    except (TypeError, ValueError):
        expiry = now
    expiry = max(now, expiry) + timedelta(seconds=duration_seconds)
    user["hosting_expires_at"] = expiry.isoformat()
    save_users(users)
    return True, new_limit, user["hosting_expires_at"]


def hosting_expired(user_id: int | str) -> bool:
    expiry = (get_user(user_id) or {}).get("hosting_expires_at")
    if not expiry:
        return False
    try:
        expiry_dt = datetime.fromisoformat(expiry)
        if expiry_dt.tzinfo is None:
            expiry_dt = expiry_dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return datetime.now().astimezone() >= expiry_dt
    except (TypeError, ValueError):
        return False


def block_user(user_id: int) -> bool:
    users = load_users()
    uid = str(user_id)
    if uid not in users:
        return False
    users[uid]["is_blocked"] = True
    save_users(users)
    return True


def unblock_user(user_id: int) -> bool:
    users = load_users()
    uid = str(user_id)
    if uid not in users:
        return False
    users[uid]["is_blocked"] = False
    save_users(users)
    return True

# ── process_manager.py ───────────────────────────────────────────────────────
"""
process_manager.py
------------------
Tracks running sub-bot processes in a JSON file (active_processes.json)
so the master bot remembers which bots are alive after it restarts.

Schema of active_processes.json:
{
  "bot_<uid>_<ts>": {
    "pid":     12345,
    "folder":  "C:\\bots\\<uid>_<ts>",
    "user_id": "123456789"
  },
  ...
}
"""



# Always store the JSON file next to this module (inside bot/)
_BASE = os.path.dirname(os.path.abspath(__file__))
PROCS_FILE = os.path.join(_BASE, "active_processes.json")


# ─── Internal I/O ─────────────────────────────────────────────────────────────

def _load() -> dict:
    if not os.path.exists(PROCS_FILE):
        return {}
    try:
        with open(PROCS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(data: dict) -> None:
    """Atomic write: write to .tmp then rename so we never corrupt the file."""
    tmp = PROCS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PROCS_FILE)


# ─── Public helpers ────────────────────────────────────────────────────────────

def is_alive(pid: int) -> bool:
    """Return True if the process with the given PID is currently running."""
    try:
        p = psutil.Process(pid)
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
        return False


def register(bot_name: str, pid: int, folder: str, user_id: int | str) -> None:
    """Add or update a tracked bot process."""
    data = _load()
    data[bot_name] = {
        "pid":     pid,
        "folder":  folder,
        "user_id": str(user_id),
    }
    _save(data)


def unregister(bot_name: str) -> None:
    """Remove a bot from the tracking file."""
    data = _load()
    data.pop(bot_name, None)
    _save(data)


def update_pid(bot_name: str, new_pid: int) -> None:
    """Update only the PID for an existing entry (used after restart)."""
    data = _load()
    if bot_name in data:
        data[bot_name]["pid"] = new_pid
        _save(data)


def get_user_procs(user_id: int | str) -> list[dict]:
    """
    Return all tracked bots belonging to user_id.
    Each dict: {name, pid, folder, alive}
    """
    data = _load()
    result = []
    for name, entry in data.items():
        if str(entry.get("user_id")) == str(user_id):
            pid = entry.get("pid", -1)
            result.append({
                "name":   name,
                "pid":    pid,
                "folder": entry.get("folder", ""),
                "alive":  is_alive(pid),
            })
    return result


def get_all_procs() -> list[dict]:
    """
    Return all tracked bots (admin view).
    Each dict: {name, pid, folder, user_id, alive}
    """
    data = _load()
    result = []
    for name, entry in data.items():
        pid = entry.get("pid", -1)
        result.append({
            "name":    name,
            "pid":     pid,
            "folder":  entry.get("folder", ""),
            "user_id": entry.get("user_id", "?"),
            "alive":   is_alive(pid),
        })
    return result


def load_raw() -> dict:
    """Return the raw JSON dict — used by System Restart."""
    return _load()

# Preserve the original process_manager alias used by the handlers.
pm = sys.modules[__name__]

# ── keyboards.py ─────────────────────────────────────────────────────────────


# ─── Reply Keyboards (persistent buttons at the bottom of the mobile app) ───

def main_reply_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """
    Main persistent keyboard.
    When is_admin=True an extra '🛡 Admin Panel' row is appended.
    """
    rows = [
        [
            KeyboardButton(text="➕ Upload New Bot"),
            KeyboardButton(text="🤖 My Bots"),
        ]
    ]
    rows.append([
        KeyboardButton(text="👤 My Profile"),
        KeyboardButton(text="🆘 Support"),
    ])
    if is_admin:
        rows.append([KeyboardButton(text="🛡 Admin Panel")])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Choose an option from the menu...",
    )


def blocked_user_keyboard() -> ReplyKeyboardMarkup:
    """The only reply keyboard available to a blocked user."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🆘 Support")]],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Contact Admin through Support...",
    )


def upload_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="✅ Upload Done"),
                KeyboardButton(text="❌ Cancel Upload"),
            ]
        ],
        resize_keyboard=True,
        input_field_placeholder="Send a ZIP file...",
    )


def replace_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="❌ Cancel Replace")]
        ],
        resize_keyboard=True,
        input_field_placeholder="Send the replacement file...",
    )


# ─── Inline Keyboards (Dynamic Content) ──────────────────────────────────────

def mybots_keyboard(bots: list) -> InlineKeyboardMarkup:
    """
    bots: list of dicts from process_manager.get_user_procs()
          Each dict has: {name, pid, folder, alive}
    """
    buttons = []
    for bot in bots:
        name  = bot["name"]
        alive = bot.get("alive", False)
        emoji = "🟢" if alive else "🔴"
        label = "Running" if alive else "Stopped"
        buttons.append([
            InlineKeyboardButton(
                text=f"{emoji} {name} [{label}]",
                callback_data=f"bot_info_{name}",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def bot_action_keyboard(bot_name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 View Logs",  callback_data=f"view_logs_{bot_name}")],
        [InlineKeyboardButton(text="📁 View Files", callback_data=f"view_files_{bot_name}")],
        [InlineKeyboardButton(text="🗑 Delete Bot", callback_data=f"stop_bot_{bot_name}")],
        [InlineKeyboardButton(text="⬅️ Back to List", callback_data="back_bots")],
    ])


def files_keyboard(bot_name: str, filenames: list) -> InlineKeyboardMarkup:
    buttons = []
    for fname in filenames:
        cb = f"fi_{bot_name}|{fname}"
        if len(cb.encode()) <= 64:
            buttons.append([
                InlineKeyboardButton(text=f"📄 {fname}", callback_data=cb)
            ])
    buttons.append([
        InlineKeyboardButton(text="⬅️ Back", callback_data=f"bot_info_{bot_name}")
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def file_action_keyboard(bot_name: str, filename: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Download",           callback_data=f"dl_{bot_name}|{filename}")],
        [InlineKeyboardButton(text="➕ Upload/Replace File", callback_data=f"rp_{bot_name}|{filename}")],
        [InlineKeyboardButton(text="⬅️ Back to Files",      callback_data=f"view_files_{bot_name}")],
    ])

# ── admin_keyboards.py ───────────────────────────────────────────────────────


# ─── Admin Panel — Persistent Reply Keyboard (mobile app) ───────────────────

def admin_reply_keyboard() -> ReplyKeyboardMarkup:
    """
    Shown at the bottom of the screen whenever the admin is in the Admin Panel.
    Replaces the main user keyboard while the admin is operating admin features.
    """
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📊 System Stats"),   KeyboardButton(text="🤖 Active Bots")],
            [KeyboardButton(text="👥 User Manager"),   KeyboardButton(text="⚙️ User Setting")],
            [KeyboardButton(text="📢 Broadcast"),      KeyboardButton(text="🔄 System Restart")],
            [
                KeyboardButton(text="👑 Admin Management"),
                KeyboardButton(text=f"🚦 Deployment: {'ON' if is_deployment_enabled() else 'OFF'}"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Admin Panel — choose an option...",
    )


def admin_management_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="➕ Add Admin"),
                KeyboardButton(text="➖ Remove Admin"),
            ],
            [
                KeyboardButton(text="📋 Admin List"),
                KeyboardButton(text="🔙 Back to Admin Panel"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Admin Management — choose an option...",
    )


def admin_management_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="❌ Cancel Admin Action")],
            [KeyboardButton(text="🔙 Back to Admin Management")],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Enter a numeric Telegram User ID...",
    )


# ─── User Info — Block / Unblock Toggle (Inline) ─────────────────────────────

def admin_user_info_keyboard(user_id: int, blocked: bool) -> InlineKeyboardMarkup:
    if blocked:
        toggle_text = "✅ Unblock User"
        toggle_cb   = f"admin_unblock_{user_id}"
    else:
        toggle_text = "🚫 Block User"
        toggle_cb   = f"admin_block_{user_id}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=toggle_text, callback_data=toggle_cb)],
    ])


# ─── FSM Reply Keyboards (while the Admin is in an FSM state) ───────────────

def broadcast_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Cancel Broadcast")]],
        resize_keyboard=True,
        input_field_placeholder="Send the message to broadcast...",
    )


def user_lookup_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Cancel Lookup")]],
        resize_keyboard=True,
        input_field_placeholder="Enter the numeric User ID...",
    )


def user_manager_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="🚫 Ban / Unban User"),
                KeyboardButton(text="📋 All Users & Excel"),
            ],
            [
                KeyboardButton(text="🚫 Banned Users"),
                KeyboardButton(text="🔙 Back to Admin Panel"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Choose a User Manager option...",
    )


def user_setting_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="⚙️ Bot Limit"),
                KeyboardButton(text="📥 User ZIP Download"),
            ],
            [
                KeyboardButton(text="👤 Add User Limit"),
                KeyboardButton(text="🚀 Deployment Access"),
            ],
            [KeyboardButton(text="📢 Channel Verification")],
            [KeyboardButton(text="🔙 Back to Admin Panel")],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Choose a User Setting option...",
    )


def deployment_access_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="➕ Grant Deployment Access"),
                KeyboardButton(text="📋 Access List & Excel"),
            ],
            [
                KeyboardButton(text="🔙 Back to User Setting"),
                KeyboardButton(text="🔙 Back to Admin Panel"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Choose a Deployment Access option...",
    )


def deployment_access_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="❌ Cancel Deployment Access"),
                KeyboardButton(text="🔙 Back to Deployment Access"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Enter the numeric Telegram User ID...",
    )


def channel_management_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="➕ Add Required Channel"),
                KeyboardButton(text="📋 Channel List & Remove"),
            ],
            [
                KeyboardButton(text="🔙 Back to User Setting"),
                KeyboardButton(text="🔙 Back to Admin Panel"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Choose a Channel Verification option...",
    )


def channel_name_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="❌ Cancel Channel Add"),
                KeyboardButton(text="🔙 Back to Channel Verification"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Enter the Channel name...",
    )


def channel_link_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="❌ Cancel Channel Add"),
                KeyboardButton(text="🔙 Back to Channel Verification"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Enter the public Channel link...",
    )


def deployment_access_keyboard(user_ids: list[int]) -> InlineKeyboardMarkup:
    buttons = []
    for index in range(0, len(user_ids), 2):
        row = [
            InlineKeyboardButton(
                text=f"❌ Revoke {user_id}",
                callback_data=f"revoke_deploy_{user_id}",
            )
            for user_id in user_ids[index:index + 2]
        ]
        buttons.append(row)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def channel_verification_keyboard(channels: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for channel in channels:
        link = channel.get("link", "")
        if link:
            buttons.append([
                InlineKeyboardButton(
                    text=f"📢 Join {channel.get('name', 'Channel')}",
                    url=link,
                )
            ])
    buttons.append([
        InlineKeyboardButton(
            text="✅ Verify Membership",
            callback_data="verify_required_channels",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def required_channels_admin_keyboard(channel_ids: list[str]) -> InlineKeyboardMarkup:
    buttons = []
    for index in range(0, len(channel_ids), 2):
        buttons.append([
            InlineKeyboardButton(
                text=f"❌ Remove {channel_id}",
                callback_data=f"remove_required_channel_{channel_id}",
            )
            for channel_id in channel_ids[index:index + 2]
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def settings_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔙 Back to Admin Panel")],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Choose a Settings option...",
    )


def add_limit_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="❌ Cancel Add Limit"),
                KeyboardButton(text="🔙 Back to User Setting"),
            ],
        ],
        resize_keyboard=True,
        persistent=True,
        input_field_placeholder="Enter the User ID...",
    )


def bot_limit_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Cancel Bot Limit")]],
        resize_keyboard=True,
        input_field_placeholder="Enter the default Bot limit...",
    )


def bot_limit_cancel_inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ Cancel",
                    callback_data="cancel_default_bot_limit",
                )
            ]
        ]
    )


def zip_download_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Cancel ZIP Download")]],
        resize_keyboard=True,
        input_field_placeholder="Enter the User ID...",
    )


def admin_zip_download_keyboard(bots: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for bot in bots:
        name = bot["name"]
        source_status = "✅" if os.path.exists(original_zip_path_from_name(name)) else "⚠️"
        buttons.append([
            InlineKeyboardButton(
                text=f"{source_status} {name}",
                callback_data=f"admin_zip_download_{name}",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_users_excel(users: dict) -> bytes:
    """Create a dependency-free .xlsx file containing every stored user field."""
    rows = []
    headers = []
    for uid, user in users.items():
        row = {"user_id": user.get("user_id", uid), **user}
        rows.append(row)
        for key in row:
            if key not in headers:
                headers.append(key)

    def cell(column: int, row_number: int, value: Any) -> str:
        letters = ""
        number = column
        while number:
            number, remainder = divmod(number - 1, 26)
            letters = chr(65 + remainder) + letters
        text = html.escape("" if value is None else str(value), quote=True)
        return (
            f'<c r="{letters}{row_number}" t="inlineStr">'
            f"<is><t>{text}</t></is></c>"
        )

    sheet_rows = []
    all_rows = [headers] + [[row.get(header, "") for header in headers] for row in rows]
    for row_number, row in enumerate(all_rows, start=1):
        cells = "".join(cell(column, row_number, value) for column, value in enumerate(row, start=1))
        sheet_rows.append(f'<row r="{row_number}">{cells}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows)}</sheetData>"
        "</worksheet>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Users" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return output.getvalue()

# ── middleware.py ────────────────────────────────────────────────────────────




class UserMiddleware(BaseMiddleware):
    """
    Global middleware that runs before every Message and CallbackQuery handler.

    Responsibilities
    ────────────────
    1. Register the user in users.json (first touch or username update).
    2. If the user is blocked, silently stop execution and notify them.
       The admin (ADMIN_ID) is always allowed through unconditionally.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict], Awaitable[Any]],
        event: TelegramObject,
        data: dict,
    ) -> Any:
        user = None
        if isinstance(event, Message):
            user = event.from_user
        elif isinstance(event, CallbackQuery):
            user = event.from_user

        if user:
            register_user(user.id, user.username or "")

            # Admin is unconditionally allowed; everyone else is checked.
            if not is_admin(user.id) and is_blocked(user.id):
                # A blocked user may use only the Support button so they can
                # contact the Admin. Every other message and callback is halted.
                if isinstance(event, Message) and event.text == "🆘 Support":
                    return await handler(event, data)
                if isinstance(event, Message):
                    await event.answer(
                        "⛔ <b>You are blocked from this Bot.</b>\n\n"
                        "You can only use the Support button to contact the Admin.",
                        reply_markup=blocked_user_keyboard(),
                        parse_mode="HTML",
                    )
                elif isinstance(event, CallbackQuery):
                    await event.answer(
                        "⛔ You are blocked. Only Support is available.",
                        show_alert=True,
                    )
                return  # Halt — do not call downstream handlers

        return await handler(event, data)

# ── handlers.py ──────────────────────────────────────────────────────────────




router = Router()

# ─── Button Text Constants ─────────────────────────────────────────────────────
BTN_UPLOAD   = "➕ Upload New Bot"
BTN_MYBOTS   = "🤖 My Bots"
BTN_DONE     = "✅ Upload Done"
BTN_CANCEL   = "❌ Cancel Upload"
BTN_CANCEL_R = "❌ Cancel Replace"

# ─── Cross-platform Temporary Directory ───────────────────────────────────────
# tempfile.gettempdir() returns:
#   Windows → C:\Users\<user>\AppData\Local\Temp
#   Linux   → /tmp
TMP_DIR = os.path.join(tempfile.gettempdir(), "master_bot_tmp")
ORIGINAL_ZIPS_DIR = os.path.join(BOTS_BASE_DIR, "_original_zips")


# ─── FSM States ──────────────────────────────────────────────────────────────

class BotStates(StatesGroup):
    waiting_for_zip          = State()
    waiting_for_replace_file = State()
    waiting_for_channel_name = State()
    waiting_for_channel_link = State()


def deployment_is_allowed(user_id: int) -> bool:
    """Global ON allows deployment; when OFF only explicitly granted users may deploy."""
    return is_deployment_enabled() or has_deployment_access(user_id)


async def user_has_required_channel_membership(
    bot: Bot,
    user_id: int,
) -> tuple[bool, list[dict]]:
    """Check membership in every configured channel."""
    channels = list(load_required_channels().values())
    missing = []
    for channel in channels:
        try:
            member = await bot.get_chat_member(
                chat_id=int(channel["chat_id"]),
                user_id=user_id,
            )
            is_member = member.status in {"creator", "administrator", "member"}
            if member.status == "restricted":
                is_member = bool(getattr(member, "is_member", False))
            if not is_member:
                missing.append(channel)
        except Exception:
            # A channel that cannot be checked must not grant access.
            missing.append(channel)
    return not missing, missing


async def ensure_user_channel_verified(message: Message, bot: Bot) -> bool:
    """Show the verification panel and block user-panel access when needed."""
    if is_admin(message.from_user.id):
        return True
    verified, missing = await user_has_required_channel_membership(
        bot,
        message.from_user.id,
    )
    if verified:
        return True
    await message.answer(
        "🔒 <b>Channel Verification Required</b>\n\n"
        "Join every required channel below, then press "
        "<b>✅ Verify Membership</b> to use the User Panel.",
        reply_markup=channel_verification_keyboard(missing),
        parse_mode="HTML",
    )
    return False


# ─── Helpers ──────────────────────────────────────────────────────────────────

def is_admin(user_id: int) -> bool:
    return user_id in load_admin_ids()


def get_user_bots(user_id: int) -> list[dict]:
    """
    Return tracked bots for this user from active_processes.json.
    Each dict: {name, pid, folder, alive}
    """
    return pm.get_user_procs(user_id)


def format_duration(seconds: float) -> str:
    """Format a duration for the user profile."""
    total_seconds = max(0, int(seconds))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)

    parts = []
    if days:
        parts.append(f"{days} days")
    if hours:
        parts.append(f"{hours} hours")
    if minutes or not parts:
        parts.append(f"{minutes} minutes")
    return " ".join(parts)


def get_bot_runtime_seconds(bot_info: dict) -> float:
    """Return the current runtime for a running tracked bot."""
    if not bot_info.get("alive"):
        return 0
    try:
        process = psutil.Process(int(bot_info.get("pid", -1)))
        return max(0, time.time() - process.create_time())
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, TypeError):
        return 0


def bot_folder_from_name(bot_name: str) -> str:
    """
    bot_name format: bot_<uid>_<timestamp>
    folder  format: <uid>_<timestamp>  inside BOTS_BASE_DIR
    """
    parts = bot_name.split("_", 2)   # ["bot", "<uid>", "<ts>"]
    if len(parts) == 3:
        return os.path.join(BOTS_BASE_DIR, f"{parts[1]}_{parts[2]}")
    return ""


def original_zip_path_from_name(bot_name: str) -> str:
    return os.path.join(ORIGINAL_ZIPS_DIR, f"{bot_name}.zip")


def bot_python_path(bot_folder: str) -> str:
    """Return the platform-specific Python executable inside a bot venv."""
    if os.name == "nt":
        return os.path.join(bot_folder, ".venv", "Scripts", "python.exe")
    return os.path.join(bot_folder, ".venv", "bin", "python")


def install_requirements(bot_folder: str) -> tuple[bool, str]:
    """Create an isolated venv and install the bot's dependencies into it."""
    req_file = os.path.join(bot_folder, "requirements.txt")
    venv_dir = os.path.join(bot_folder, ".venv")
    venv_python = bot_python_path(bot_folder)
    try:
        if not os.path.exists(venv_python):
            create_venv = subprocess.run(
                [PYTHON_PATH, "-m", "venv", venv_dir],
                capture_output=True, text=True, timeout=120,
            )
            if create_venv.returncode != 0:
                error = create_venv.stderr or create_venv.stdout
                return False, (
                    "Could not create the bot virtual environment. "
                    "Install Python with the venv module and try again.\n"
                    f"{error[:1000]}"
                )

        if not os.path.exists(req_file):
            return True, ""

        result = subprocess.run(
            [venv_python, "-m", "pip", "install", "-r", req_file, "--quiet"],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            return False, result.stderr[:1200]
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "Virtual environment setup or pip install timed out (120s)."
    except Exception as e:
        return False, str(e)


def list_bot_files(bot_folder: str) -> list[str]:
    try:
        return sorted(
            f for f in os.listdir(bot_folder)
            if os.path.isfile(os.path.join(bot_folder, f))
        )
    except Exception:
        return []


def spawn_bot(bot_folder: str) -> subprocess.Popen:
    """
    Launch a sub-bot in its own console window so it runs independently.
    stdout/stderr are redirected to bot.log for Telegram log viewing.

    On Windows: CREATE_NEW_CONSOLE opens a visible terminal window per bot.
    The file handle redirect (via STARTF_USESTDHANDLES inside Popen) takes
    precedence, so all print() / logging output lands in bot.log as well.

    PYTHONUTF8=1 and PYTHONIOENCODING=utf-8 are injected so that any emoji
    inside the sub-bot's own print() / logging calls never raises
    UnicodeEncodeError on a cp1252 Windows system — without touching the
    sub-bot's source code at all.
    """
    log_path = os.path.join(bot_folder, "bot.log")
    log_file = open(log_path, "a", encoding="utf-8", errors="replace")

    # Build a UTF-8-safe environment for the child process
    env = os.environ.copy()
    env["PYTHONUTF8"]        = "1"       # PEP 540: force UTF-8 mode globally
    env["PYTHONIOENCODING"]  = "utf-8"   # legacy fallback for older Pythons

    flags = 0
    # CREATE_NEW_CONSOLE is only valid on Windows; skip on Linux/Replit preview
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_CONSOLE

    proc = subprocess.Popen(
        [bot_python_path(bot_folder), "main.py"],
        cwd=bot_folder,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=flags,
    )
    return proc


BOT_STATUS_CHECK_INTERVAL = 10


def get_bot_stop_reason(proc_info: dict) -> str:
    """Return a useful reason from the bot log when a process is no longer alive."""
    bot_folder = proc_info.get("folder", "")
    log_path = os.path.join(bot_folder, "bot.log") if bot_folder else ""

    if log_path and os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as log_file:
                log_file.seek(0, os.SEEK_END)
                log_file.seek(max(0, log_file.tell() - 2000))
                lines = [line.strip() for line in log_file.read().splitlines() if line.strip()]
            if lines:
                return f"Last log: {lines[-1][:700]}"
        except OSError:
            pass

    return "The process stopped unexpectedly or is no longer running."


async def notify_bot_status_change(
    bot: Bot,
    proc_info: dict,
    was_alive: bool,
    is_alive_now: bool,
) -> None:
    """Notify the bot owner and Admin after a tracked bot changes state."""
    bot_name = html.escape(str(proc_info.get("name", "Unknown Bot")))
    bot_pid = html.escape(str(proc_info.get("pid", "—")))
    checked_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")

    if was_alive and not is_alive_now:
        reason = html.escape(get_bot_stop_reason(proc_info))
        text = (
            "🔴 <b>Bot has stopped</b>\n\n"
            f"🤖 Bot: <code>{bot_name}</code>\n"
            f"🕒 Time: <code>{checked_at}</code>\n"
            f"🆔 PID: <code>{bot_pid}</code>\n"
            f"📌 Reason: {reason}"
        )
    elif not was_alive and is_alive_now:
        text = (
            "🟢 <b>Bot has started again</b>\n\n"
            f"🤖 Bot: <code>{bot_name}</code>\n"
            f"🕒 Time: <code>{checked_at}</code>\n"
            f"🆔 New PID: <code>{bot_pid}</code>"
        )
    else:
        return

    recipient_ids = {ADMIN_ID}
    try:
        recipient_ids.add(int(proc_info.get("user_id")))
    except (TypeError, ValueError):
        pass

    for recipient_id in recipient_ids:
        try:
            await bot.send_message(recipient_id, text, parse_mode="HTML")
        except Exception as exc:
            logger.warning(
                "Could not send bot status notification to %s: %s",
                recipient_id,
                exc,
            )


async def monitor_bot_status(bot: Bot) -> None:
    """Regularly check tracked bot processes and notify on state changes."""
    previous_status: dict[str, bool] = {}

    try:
        while True:
            try:
                tracked_processes = pm.get_all_procs()
                current_names = set()

                for proc_info in tracked_processes:
                    bot_name = str(proc_info.get("name", ""))
                    if not bot_name:
                        continue

                    current_names.add(bot_name)
                    current_alive = bool(proc_info.get("alive", False))
                    previous_alive = previous_status.get(bot_name)

                    # The first observation establishes the baseline and avoids
                    # duplicate notifications after the master bot restarts.
                    if previous_alive is not None and previous_alive != current_alive:
                        await notify_bot_status_change(
                            bot,
                            proc_info,
                            previous_alive,
                            current_alive,
                        )

                    previous_status[bot_name] = current_alive

                # Explicitly unregistered bots should no longer be monitored.
                for bot_name in set(previous_status) - current_names:
                    previous_status.pop(bot_name, None)
            except Exception:
                logger.exception("Bot status check failed; retrying.")

            await asyncio.sleep(BOT_STATUS_CHECK_INTERVAL)
    except asyncio.CancelledError:
        raise


async def _restore_main_menu(target: Message, text: str) -> None:
    is_admin_user = is_admin(target.from_user.id)
    await target.answer(text, reply_markup=main_reply_keyboard(is_admin=is_admin_user), parse_mode="HTML")


# ════════════════════════════════════════════════════════════════════════════════
# /start
# ════════════════════════════════════════════════════════════════════════════════

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, bot: Bot):
    await state.clear()
    if not await ensure_user_channel_verified(message, bot):
        return
    is_admin_user = is_admin(message.from_user.id)
    await message.answer(
        "🤖 <b>Master Bot Manager V2</b>\n\nChoose an option from the menu:",
        reply_markup=main_reply_keyboard(is_admin=is_admin_user),
        parse_mode="HTML",
    )


# ════════════════════════════════════════════════════════════════════════════════
# Main Menu Reply Keyboard Buttons
# ════════════════════════════════════════════════════════════════════════════════

@router.message(StateFilter("*"), F.text == BTN_UPLOAD)
async def btn_upload_new(message: Message, state: FSMContext, bot: Bot):
    if not await ensure_user_channel_verified(message, bot):
        return
    if not deployment_is_allowed(message.from_user.id):
        await state.clear()
        await message.answer(
            "⛔ <b>Bot deployment is temporarily disabled by Admin.</b>\n\n"
            "🆘 If you want to deploy a Bot, please contact the Admin "
            "through <b>Support</b>.",
            parse_mode="HTML",
        )
        return
    if hosting_expired(message.from_user.id):
        await message.answer(
            "⏳ Your hosting time has expired. Contact the Admin to add more time.",
        )
        return
    await state.clear()
    await state.set_state(BotStates.waiting_for_zip)
    await message.answer(
        "📦 <b>Send a ZIP file.</b>\n\n"
        "It must contain <code>main.py</code>.\n"
        "Then press <b>✅ Upload Done</b>.",
        reply_markup=upload_reply_keyboard(),
        parse_mode="HTML",
    )


@router.message(StateFilter("*"), F.text == BTN_MYBOTS)
async def btn_my_bots(message: Message, state: FSMContext, bot: Bot):
    if not await ensure_user_channel_verified(message, bot):
        return
    current = await state.get_state()
    if current is not None:
        await state.clear()
        await _restore_main_menu(message, "⚠️ The previous action was cancelled.")

    user_bots = get_user_bots(message.from_user.id)
    if not user_bots:
        await message.answer(
            "You have no tracked Bots.\nPress <b>➕ Upload New Bot</b> to add one.",
            parse_mode="HTML",
        )
        return
    await message.answer(
        f"🤖 <b>Your Bot List ({len(user_bots)}):</b>\nTap one to manage it:",
        reply_markup=mybots_keyboard(user_bots),
        parse_mode="HTML",
    )


@router.message(StateFilter("*"), F.text == "👤 My Profile")
async def btn_my_profile(message: Message, state: FSMContext, bot: Bot):
    if not await ensure_user_channel_verified(message, bot):
        return
    await state.clear()

    user_id = message.from_user.id
    user_data = get_user(user_id) or {}
    user_bots = get_user_bots(user_id)
    running_bots = [bot for bot in user_bots if bot.get("alive")]
    stopped_bots = len(user_bots) - len(running_bots)

    user_name = message.from_user.full_name or "—"
    username = user_data.get("username") or message.from_user.username or ""
    username_text = f"@{username}" if username else "—"
    registered_at = user_data.get("registered_at", "—")
    if registered_at != "—":
        registered_at = f"{registered_at[:19].replace('T', ' ')} UTC"

    bot_limit = get_bot_limit(user_id)
    if bot_limit is None:
        limit_text = "Unlimited"
        remaining_text = "Unlimited"
    else:
        remaining = max(0, bot_limit - len(user_bots))
        limit_text = str(bot_limit)
        remaining_text = str(remaining)

    total_runtime_seconds = sum(
        get_bot_runtime_seconds(bot) for bot in running_bots
    )
    if user_data.get("is_blocked", False):
        status_text = "🚫 Blocked"
    else:
        status_text = "✅ Active"
    hosting_until = user_data.get("hosting_expires_at")
    hosting_text = (
        "Unlimited" if not hosting_until
        else hosting_until[:19].replace("T", " ")
    )

    bot_lines = []
    for bot in user_bots:
        bot_name = html.escape(str(bot.get("name", "Unknown Bot")))
        if bot.get("alive"):
            runtime = format_duration(get_bot_runtime_seconds(bot))
            bot_lines.append(f"🟢 <code>{bot_name}</code> — {runtime}")
        else:
            bot_lines.append(f"🔴 <code>{bot_name}</code> — Stopped")

    bot_details = "\n".join(bot_lines) if bot_lines else "No tracked Bots."
    profile_text = (
        "👤 <b>My Profile</b>\n\n"
        f"🧑 Name: <b>{html.escape(user_name)}</b>\n"
        f"📛 Username: <code>{html.escape(username_text)}</code>\n"
        f"🆔 User ID: <code>{user_id}</code>\n"
        f"📅 Registration: <code>{html.escape(str(registered_at))}</code>\n"
        f"📌 Status: {status_text}\n\n"
        "🤖 <b>Bot Information</b>\n"
        f"📦 Total Bots: <b>{len(user_bots)}</b>\n"
        f"🟢 Running: <b>{len(running_bots)}</b>\n"
        f"🔴 Stopped: <b>{stopped_bots}</b>\n"
        f"🎯 Bot Limit: <b>{limit_text}</b>\n"
        f"📊 Remaining: <b>{remaining_text}</b>\n"
        f"⏳ Hosting Until: <b>{html.escape(hosting_text)}</b>\n"
        f"⏱ Total Runtime: <b>{format_duration(total_runtime_seconds)}</b>\n\n"
        "📋 <b>Bot Runtime</b>\n"
        f"{bot_details}"
    )
    await message.answer(
        profile_text,
        reply_markup=main_reply_keyboard(is_admin=is_admin(user_id)),
        parse_mode="HTML",
    )


@router.message(StateFilter("*"), F.text == "🆘 Support")
async def btn_support(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "🆘 <b>Support</b>\n\nOpen the support chat using the button below.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🆘 Open Support Chat",
                        url="https://t.me/Limonff143",
                    )
                ]
            ]
        ),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "verify_required_channels")
async def callback_verify_required_channels(callback: CallbackQuery, bot: Bot):
    if is_admin(callback.from_user.id):
        verified, missing = True, []
    else:
        verified, missing = await user_has_required_channel_membership(
            bot,
            callback.from_user.id,
        )

    if not verified:
        await callback.answer(
            "❌ You have not joined all required Channels yet.",
            show_alert=True,
        )
        if callback.message:
            await callback.message.edit_reply_markup(
                reply_markup=channel_verification_keyboard(missing),
            )
        return

    if callback.message:
        await callback.message.edit_text(
            "✅ <b>Membership verified successfully.</b>\n\n"
            "You can now use the User Panel.",
            parse_mode="HTML",
        )
        await callback.message.answer(
            "🏠 <b>User Panel</b>",
            reply_markup=main_reply_keyboard(is_admin=False),
            parse_mode="HTML",
        )
    await callback.answer("✅ Verified.")


# ════════════════════════════════════════════════════════════════════════════════
# Upload Flow  (waiting_for_zip state)
# ════════════════════════════════════════════════════════════════════════════════

@router.message(BotStates.waiting_for_zip, F.text == BTN_CANCEL)
async def btn_cancel_upload(message: Message, state: FSMContext):
    data = await state.get_data()
    zip_path = data.get("zip_path")
    if zip_path:
        try:
            os.remove(zip_path)
        except OSError:
            pass
    await state.clear()
    await _restore_main_menu(message, "❌ Upload was cancelled.")


@router.message(BotStates.waiting_for_zip, F.document)
async def handle_zip_upload(message: Message, state: FSMContext, bot: Bot):
    if not await ensure_user_channel_verified(message, bot):
        await state.clear()
        return
    if not deployment_is_allowed(message.from_user.id):
        await state.clear()
        await message.answer(
            "⛔ <b>Bot deployment is temporarily disabled by Admin.</b>\n\n"
            "🆘 If you want to deploy a Bot, please contact the Admin "
            "through <b>Support</b>.",
            parse_mode="HTML",
        )
        return
    document = message.document
    if not document.file_name.lower().endswith(".zip"):
        await message.answer(
            "❌ Only <b>.zip</b> files are allowed.",
            parse_mode="HTML",
        )
        return

    try:
        os.makedirs(TMP_DIR, exist_ok=True)
    except Exception as e:
        await message.answer(
            f"❌ Could not create the temporary folder:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        return

    tmp_path = os.path.join(TMP_DIR, f"{message.from_user.id}.zip")

    try:
        file_info   = await bot.get_file(document.file_id)
        destination = open(tmp_path, "wb")
        try:
            await bot.download_file(file_info.file_path, destination=destination)
        finally:
            destination.flush()
            destination.close()
    except Exception as e:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        await message.answer(f"❌ File Download Error:\n<code>{html.escape(str(e))}</code>", parse_mode="HTML")
        return

    await state.update_data(zip_path=tmp_path)
    await message.answer(
        "📦 File received ✅\n\nNow press <b>✅ Upload Done</b>.",
        parse_mode="HTML",
    )


@router.message(BotStates.waiting_for_zip, F.text == BTN_DONE)
async def btn_upload_done(message: Message, state: FSMContext, bot: Bot):
    if not await ensure_user_channel_verified(message, bot):
        await state.clear()
        return
    if not deployment_is_allowed(message.from_user.id):
        data = await state.get_data()
        zip_path = data.get("zip_path")
        if zip_path:
            try:
                os.remove(zip_path)
            except OSError:
                pass
        await state.clear()
        await message.answer(
            "⛔ <b>Bot deployment is temporarily disabled by Admin.</b>\n\n"
            "🆘 If you want to deploy a Bot, please contact the Admin "
            "through <b>Support</b>.",
            parse_mode="HTML",
        )
        return
    data     = await state.get_data()
    zip_path = data.get("zip_path")
    if not zip_path or not os.path.exists(zip_path):
        await message.answer("❌ Send the ZIP file first!")
        return

    user_id    = message.from_user.id
    if hosting_expired(user_id):
        await message.answer(
            "⏳ Your hosting time has expired. Contact the Admin to add more time.",
        )
        return
    bot_limit  = get_bot_limit(user_id)
    current_bot_count = len(get_user_bots(user_id))
    if bot_limit is not None and current_bot_count >= bot_limit:
        await message.answer(
            f"⛔ Your Bot limit has been reached.\n"
            f"📊 Current: <b>{current_bot_count}</b> / <b>{bot_limit}</b>\n\n"
            "Contact the Admin to start a new Bot.",
            parse_mode="HTML",
        )
        return

    timestamp  = int(time.time())
    bot_name   = f"bot_{user_id}_{timestamp}"
    bot_folder = os.path.join(BOTS_BASE_DIR, f"{user_id}_{timestamp}")

    status_msg = await message.answer("⏳ Processing... Please wait.")

    # ── 1. Create bot folder ───────────────────────────────────────────────────
    try:
        os.makedirs(bot_folder, exist_ok=True)
    except Exception as e:
        await status_msg.edit_text(
            f"❌ Could not create the folder:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    # ── 2. Extract ZIP ─────────────────────────────────────────────────────────
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(bot_folder)
    except zipfile.BadZipFile:
        shutil.rmtree(bot_folder, ignore_errors=True)
        await status_msg.edit_text("❌ The ZIP file is corrupt or invalid.")
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return
    except Exception as e:
        shutil.rmtree(bot_folder, ignore_errors=True)
        await status_msg.edit_text(
            f"❌ Extract Error:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    # ── 3. Validate main.py presence ──────────────────────────────────────────
    if not os.path.exists(os.path.join(bot_folder, "main.py")):
        shutil.rmtree(bot_folder, ignore_errors=True)
        await status_msg.edit_text("❌ The ZIP does not contain <code>main.py</code>!", parse_mode="HTML")
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    # ── 4. Preserve the original ZIP for Admin download ───────────────────────
    source_zip_path = original_zip_path_from_name(bot_name)
    try:
        os.makedirs(ORIGINAL_ZIPS_DIR, exist_ok=True)
        shutil.copy2(zip_path, source_zip_path)
    except Exception as e:
        shutil.rmtree(bot_folder, ignore_errors=True)
        await status_msg.edit_text(
            f"❌ Could not save the original ZIP:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    # ── 5. Install requirements ────────────────────────────────────────────────
    await status_msg.edit_text("⏳ Installing dependencies...")
    ok, err = install_requirements(bot_folder)
    if not ok:
        shutil.rmtree(bot_folder, ignore_errors=True)
        try:
            os.remove(source_zip_path)
        except OSError:
            pass
        await status_msg.edit_text(
            f"❌ pip install failed:\n<code>{html.escape(str(err))}</code>",
            parse_mode="HTML",
        )
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    # ── 6. Spawn the sub-bot with subprocess.Popen ────────────────────────────
    await status_msg.edit_text("⏳ Starting the Bot...")
    try:
        proc = spawn_bot(bot_folder)
    except Exception as e:
        shutil.rmtree(bot_folder, ignore_errors=True)
        try:
            os.remove(source_zip_path)
        except OSError:
            pass
        await status_msg.edit_text(
            f"❌ Bot start error:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    # ── 7. Register PID in active_processes.json ──────────────────────────────
    pm.register(bot_name, proc.pid, bot_folder, user_id)

    await state.clear()
    try:
        os.remove(zip_path)
    except OSError:
        pass

    await status_msg.edit_text(
        f"🚀 <b>Bot started!</b>\n\n"
        f"🤖 Name:   <code>{bot_name}</code>\n"
        f"🔢 PID:    <code>{proc.pid}</code>\n"
        f"📂 Folder: <code>{html.escape(bot_folder)}</code>\n"
        f"📋 Logs:   <code>bot.log</code> (use the View Logs button)\n"
        f"✅ Running",
        parse_mode="HTML",
    )
    await message.answer(
        "Use the buttons below to manage your Bot:",
        reply_markup=main_reply_keyboard(is_admin=is_admin(user_id)),
    )


@router.message(BotStates.waiting_for_zip, ~F.document)
async def handle_wrong_zip_input(message: Message):
    if message.text and (
        message.text.startswith("/")
        or message.text in (BTN_UPLOAD, BTN_MYBOTS, "👤 My Profile", "🆘 Support", BTN_DONE, BTN_CANCEL)
    ):
        return
    await message.answer("❌ Send only a <b>.zip</b> file.", parse_mode="HTML")


# ════════════════════════════════════════════════════════════════════════════════
# Inline Callbacks — Bot List & Navigation
# ════════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "back_bots")
async def callback_back_bots(callback: CallbackQuery):
    user_bots = get_user_bots(callback.from_user.id)
    if not user_bots:
        await callback.message.edit_text("You have no tracked Bots.")
        await callback.answer()
        return
    await callback.message.edit_text(
        f"🤖 <b>Your Bot List ({len(user_bots)}):</b>",
        reply_markup=mybots_keyboard(user_bots),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("bot_info_"))
async def callback_bot_info(callback: CallbackQuery):
    bot_name = callback.data[len("bot_info_"):]
    user_id  = str(callback.from_user.id)
    if not bot_name.startswith(f"bot_{user_id}_"):
        await callback.answer("❌ This is not your Bot!", show_alert=True)
        return

    # Live status via psutil
    procs = pm.get_user_procs(callback.from_user.id)
    entry = next((p for p in procs if p["name"] == bot_name), None)
    if entry:
        status = "🟢 Running" if entry["alive"] else "🔴 Stopped"
        pid_txt = str(entry["pid"])
    else:
        status  = "❓ Unknown"
        pid_txt = "—"

    await callback.message.edit_text(
        f"🤖 <b>{html.escape(bot_name)}</b>\n\n"
        f"📌 Status: {status}\n"
        f"🔢 PID:    <code>{pid_txt}</code>\n\n"
        f"What would you like to do?",
        reply_markup=bot_action_keyboard(bot_name),
        parse_mode="HTML",
    )
    await callback.answer()


# ════════════════════════════════════════════════════════════════════════════════
# View Logs — reads bot.log from the bot's folder
# ════════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("view_logs_"))
async def callback_view_logs(callback: CallbackQuery):
    bot_name = callback.data[len("view_logs_"):]
    user_id  = str(callback.from_user.id)
    if not bot_name.startswith(f"bot_{user_id}_"):
        await callback.answer("❌ This is not your Bot!", show_alert=True)
        return

    await callback.answer("⏳ Loading logs...")

    bot_folder = bot_folder_from_name(bot_name)
    log_path   = os.path.join(bot_folder, "bot.log")

    if not bot_folder or not os.path.exists(bot_folder):
        await callback.message.answer("❌ The Bot folder was not found.")
        return

    if not os.path.exists(log_path):
        await callback.message.answer(
            f"📋 <b>Logs — {html.escape(bot_name)}:</b>\n\n"
            "<i>⚠️ bot.log has not been created yet. The Bot may have just started.</i>",
            parse_mode="HTML",
            reply_markup=bot_action_keyboard(bot_name),
        )
        return

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()

        # Show last 3500 chars so it fits in a Telegram message
        if not content.strip():
            display = "<i>⚠️ The log file is still empty.</i>"
        else:
            tail    = content[-3500:]
            display = f"<pre>{html.escape(tail)}</pre>"

        await callback.message.answer(
            f"📋 <b>Logs — {html.escape(bot_name)}:</b>\n\n{display}",
            parse_mode="HTML",
            reply_markup=bot_action_keyboard(bot_name),
        )
    except Exception as e:
        await callback.message.answer(
            f"❌ Could not read the log:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )


# ════════════════════════════════════════════════════════════════════════════════
# View Files
# ════════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("view_files_"))
async def callback_view_files(callback: CallbackQuery):
    bot_name   = callback.data[len("view_files_"):]
    user_id    = str(callback.from_user.id)
    if not bot_name.startswith(f"bot_{user_id}_"):
        await callback.answer("❌ This is not your Bot!", show_alert=True)
        return
    bot_folder = bot_folder_from_name(bot_name)
    if not bot_folder or not os.path.exists(bot_folder):
        await callback.answer("❌ The Bot folder was not found.", show_alert=True)
        return
    files = list_bot_files(bot_folder)
    if not files:
        await callback.answer("❌ The folder is empty.", show_alert=True)
        return
    await callback.message.edit_text(
        f"📁 <b>{html.escape(bot_name)}</b>\nFiles ({len(files)}) — tap one to manage it:",
        reply_markup=files_keyboard(bot_name, files),
        parse_mode="HTML",
    )
    await callback.answer()


# ════════════════════════════════════════════════════════════════════════════════
# File Actions (Download / Replace)
# ════════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("fi_"))
async def callback_file_info(callback: CallbackQuery):
    raw = callback.data[3:]
    if "|" not in raw:
        await callback.answer("❌ Invalid data.", show_alert=True)
        return
    bot_name, filename = raw.split("|", 1)
    user_id = str(callback.from_user.id)
    if not bot_name.startswith(f"bot_{user_id}_"):
        await callback.answer("❌ This is not your Bot!", show_alert=True)
        return
    await callback.message.edit_text(
        f"📄 <b>{html.escape(filename)}</b>\n\nWhat would you like to do?",
        reply_markup=file_action_keyboard(bot_name, filename),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("dl_"))
async def callback_download_file(callback: CallbackQuery, bot: Bot):
    raw = callback.data[3:]
    if "|" not in raw:
        await callback.answer("❌ Invalid data.", show_alert=True)
        return
    bot_name, filename = raw.split("|", 1)
    user_id = str(callback.from_user.id)
    if not bot_name.startswith(f"bot_{user_id}_"):
        await callback.answer("❌ This is not your Bot!", show_alert=True)
        return
    bot_folder = bot_folder_from_name(bot_name)
    file_path  = os.path.join(bot_folder, filename)
    if not os.path.abspath(file_path).startswith(os.path.abspath(bot_folder)):
        await callback.answer("❌ Invalid path.", show_alert=True)
        return
    if not os.path.exists(file_path):
        await callback.answer("❌ The file was not found.", show_alert=True)
        return
    await callback.answer("⏳ Sending the file...")
    try:
        with open(file_path, "rb") as f:
            data = f.read()
        await bot.send_document(
            chat_id=callback.from_user.id,
            document=BufferedInputFile(data, filename=filename),
            caption=f"📄 <b>{html.escape(filename)}</b>\n📂 {html.escape(bot_name)}",
            parse_mode="HTML",
        )
    except Exception as e:
        await callback.message.answer(
            f"❌ Could not send the file:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("rp_"))
async def callback_replace_trigger(callback: CallbackQuery, state: FSMContext):
    raw = callback.data[3:]
    if "|" not in raw:
        await callback.answer("❌ Invalid data.", show_alert=True)
        return
    bot_name, filename = raw.split("|", 1)
    user_id = str(callback.from_user.id)
    if not bot_name.startswith(f"bot_{user_id}_"):
        await callback.answer("❌ This is not your Bot!", show_alert=True)
        return
    bot_folder = bot_folder_from_name(bot_name)
    await state.set_state(BotStates.waiting_for_replace_file)
    await state.update_data(
        replace_bot_name=bot_name,
        replace_filename=filename,
        replace_folder=bot_folder,
    )
    await callback.message.answer(
        f"📤 Send a new file to replace <b>{html.escape(filename)}</b>:",
        reply_markup=replace_reply_keyboard(),
        parse_mode="HTML",
    )
    await callback.answer()


# ════════════════════════════════════════════════════════════════════════════════
# Replace File — FSM (waiting_for_replace_file)
# ════════════════════════════════════════════════════════════════════════════════

@router.message(BotStates.waiting_for_replace_file, F.text == BTN_CANCEL_R)
async def btn_cancel_replace(message: Message, state: FSMContext):
    await state.clear()
    await _restore_main_menu(message, "❌ Replace was cancelled.")


@router.message(BotStates.waiting_for_replace_file, F.document)
async def handle_replace_file(message: Message, state: FSMContext, bot: Bot):
    data       = await state.get_data()
    bot_name   = data.get("replace_bot_name")
    filename   = data.get("replace_filename")
    bot_folder = data.get("replace_folder")

    if not all([bot_name, filename, bot_folder]):
        await message.answer("❌ Session data was lost. Please try again.")
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    if not os.path.exists(bot_folder):
        await message.answer("❌ The Bot folder was not found.")
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    dest_path = os.path.join(bot_folder, filename)
    if not os.path.abspath(dest_path).startswith(os.path.abspath(bot_folder)):
        await message.answer("❌ Invalid file path.")
        await state.clear()
        await _restore_main_menu(message, "❌ The operation failed.")
        return

    try:
        os.makedirs(TMP_DIR, exist_ok=True)
    except Exception as e:
        await message.answer(
            f"❌ Could not create the temporary folder:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        return

    tmp_path = os.path.join(TMP_DIR, f"replace_{message.from_user.id}_{int(time.time())}")

    try:
        file_info   = await bot.get_file(message.document.file_id)
        destination = open(tmp_path, "wb")
        try:
            await bot.download_file(file_info.file_path, destination=destination)
        finally:
            destination.flush()
            destination.close()
    except Exception as e:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        await message.answer(
            f"❌ Download Error:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        return

    try:
        shutil.move(tmp_path, dest_path)
    except Exception as e:
        await message.answer(
            f"❌ Could not save the file:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return

    await state.clear()
    await message.answer(
        f"✅ <b>{html.escape(filename)}</b> was replaced successfully!\n\n"
        f"♻️ Restart the Bot to apply the changes.",
        reply_markup=main_reply_keyboard(is_admin=is_admin(message.from_user.id)),
        parse_mode="HTML",
    )


@router.message(BotStates.waiting_for_replace_file, ~F.document)
async def handle_wrong_replace_input(message: Message):
    if message.text and (
        message.text.startswith("/")
        or message.text in (BTN_UPLOAD, BTN_MYBOTS, "👤 My Profile", "🆘 Support", BTN_CANCEL_R)
    ):
        return
    await message.answer("❌ Send only one <b>file</b>.", parse_mode="HTML")


# ════════════════════════════════════════════════════════════════════════════════
# Delete Bot — kill PID + unregister + delete folder
# ════════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("stop_bot_"))
async def callback_stop_bot(callback: CallbackQuery):
    bot_name = callback.data[len("stop_bot_"):]
    user_id  = str(callback.from_user.id)
    if not bot_name.startswith(f"bot_{user_id}_"):
        await callback.answer("❌ This is not your Bot!", show_alert=True)
        return

    errors: list[str] = []

    # ── 1. Kill the process if alive ──────────────────────────────────────────
    procs = pm.get_user_procs(callback.from_user.id)
    entry = next((p for p in procs if p["name"] == bot_name), None)
    if entry and entry["alive"]:
        try:
            proc = psutil.Process(entry["pid"])
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except psutil.TimeoutExpired:
                proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            errors.append(f"kill: {e}")

    # ── 2. Remove from tracking JSON ──────────────────────────────────────────
    pm.unregister(bot_name)

    # ── 3. Delete bot folder from disk ────────────────────────────────────────
    bot_folder = bot_folder_from_name(bot_name)
    if bot_folder and os.path.exists(bot_folder):
        try:
            shutil.rmtree(bot_folder)
        except Exception as e:
            errors.append(f"rmtree: {e}")

    source_zip_path = original_zip_path_from_name(bot_name)
    if os.path.exists(source_zip_path):
        try:
            os.remove(source_zip_path)
        except Exception as e:
            errors.append(f"source_zip: {e}")

    if errors:
        result_text = (
            f"⚠️ Partially Deleted <code>{html.escape(bot_name)}</code>\n"
            + "\n".join(f"• {html.escape(str(e))}" for e in errors)
        )
    else:
        result_text = f"🗑 Deleted ✅ <code>{html.escape(bot_name)}</code>"

    await callback.message.edit_text(result_text, parse_mode="HTML")
    await callback.message.answer(
        "🏠 Main Menu:",
        reply_markup=main_reply_keyboard(is_admin=is_admin(callback.from_user.id)),
    )
    await callback.answer()

# ── admin_handlers.py ────────────────────────────────────────────────────────




admin_router = Router()

# ─── Button Text Constants ────────────────────────────────────────────────────
BTN_ADMIN_PANEL      = "🛡 Admin Panel"
BTN_STATS            = "📊 System Stats"
BTN_BROADCAST        = "📢 Broadcast"
BTN_USERS            = "👥 User Manager"
BTN_BAN_UNBAN        = "🚫 Ban / Unban User"
BTN_ALL_USERS        = "📋 All Users & Excel"
BTN_BOTS             = "🤖 Active Bots"
BTN_RESTART          = "🔄 System Restart"
BTN_BACK_USER_MENU   = "🔙 Back to User Menu"
BTN_BOT_LIMIT        = "⚙️ Bot Limit"
BTN_USER_SETTING     = "⚙️ User Setting"
BTN_ZIP_DOWNLOAD     = "📥 User ZIP Download"
BTN_BACK_ADMIN_PANEL = "🔙 Back to Admin Panel"
BTN_SETTINGS         = "⚙️ Settings"
BTN_ADD_USER_LIMIT   = "👤 Add User Limit"
BTN_BACK_USER_SETTING = "🔙 Back to User Setting"
BTN_BANNED_USERS     = "🚫 Banned Users"
BTN_CANCEL_ADD_LIMIT = "❌ Cancel Add Limit"
BTN_CANCEL_BROADCAST = "❌ Cancel Broadcast"
BTN_CANCEL_LOOKUP    = "❌ Cancel Lookup"
BTN_CANCEL_BOT_LIMIT = "❌ Cancel Bot Limit"
BTN_CANCEL_ZIP       = "❌ Cancel ZIP Download"
BTN_DEPLOYMENT_ACCESS = "🚀 Deployment Access"
BTN_GRANT_DEPLOYMENT_ACCESS = "➕ Grant Deployment Access"
BTN_ACCESS_LIST = "📋 Access List & Excel"
BTN_CANCEL_DEPLOYMENT_ACCESS = "❌ Cancel Deployment Access"
BTN_BACK_DEPLOYMENT_ACCESS = "🔙 Back to Deployment Access"
BTN_DEPLOYMENT_ACCESS_DURATION = "❌ Cancel Deployment Access Duration"
BTN_CHANNEL_VERIFICATION = "📢 Channel Verification"
BTN_ADD_REQUIRED_CHANNEL = "➕ Add Required Channel"
BTN_CHANNEL_LIST_REMOVE = "📋 Channel List & Remove"
BTN_CANCEL_CHANNEL_ADD = "❌ Cancel Channel Add"
BTN_BACK_CHANNEL_VERIFICATION = "🔙 Back to Channel Verification"


# ─── Admin FSM States ─────────────────────────────────────────────────────────

class AdminStates(StatesGroup):
    waiting_for_broadcast    = State()
    waiting_for_user_id      = State()
    waiting_for_default_bot_limit = State()
    waiting_for_zip_download_user_id = State()
    waiting_for_add_limit_user_id = State()
    waiting_for_add_limit_value = State()
    waiting_for_add_admin_id = State()
    waiting_for_remove_admin_id = State()
    waiting_for_deployment_access_user_id = State()
    waiting_for_deployment_access_duration = State()
    waiting_for_channel_name = State()
    waiting_for_channel_link = State()


# ─── Guard helpers ────────────────────────────────────────────────────────────

def _is_admin(user_id: int) -> bool:
    return is_admin(user_id)


def _is_master_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


async def _admin_only_msg(message: Message) -> bool:
    if not _is_admin(message.from_user.id):
        await message.answer("❌ Only the Admin can perform this action.")
        return False
    return True


async def _admin_only_cb(callback: CallbackQuery) -> bool:
    if not _is_admin(callback.from_user.id):
        await callback.answer("❌ Admin access required.", show_alert=True)
        return False
    return True


async def _master_only_msg(message: Message) -> bool:
    if not _is_master_admin(message.from_user.id):
        await message.answer("❌ Only the Master Admin can manage admins.")
        return False
    return True


# ─── Restore admin panel keyboard ────────────────────────────────────────────

async def _restore_admin_kb(target: Message, text: str) -> None:
    await target.answer(
        text,
        reply_markup=admin_reply_keyboard(),
        parse_mode="HTML",
    )


# ════════════════════════════════════════════════════════════════════════════════
# 🛡 Admin Panel — Entry
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_ADMIN_PANEL)
async def btn_admin_panel(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "🛡 <b>Admin Panel</b>\n\nChoose an option below:",
        reply_markup=admin_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text.startswith("🚦 Deployment:"))
async def btn_toggle_deployment(message: Message, state: FSMContext, bot: Bot):
    if not await _master_only_msg(message):
        return

    enabled = not is_deployment_enabled()
    set_deployment_enabled(enabled)
    status_text = "ON" if enabled else "OFF"
    await state.clear()

    await message.answer(
        f"✅ <b>Bot Deployment is now {status_text}</b>.",
        reply_markup=admin_reply_keyboard(),
        parse_mode="HTML",
    )

    notification = (
        "✅ <b>Bot deployment is available again.</b>\n\n"
        "You can deploy a new Bot normally."
        if enabled
        else
        "⛔ <b>Bot deployment is temporarily disabled by Admin.</b>\n\n"
        "If you want to deploy a Bot, please contact the Admin "
        "through <b>Support</b>."
    )

    success = 0
    failed = 0
    for user_id in get_all_users():
        try:
            await bot.send_message(int(user_id), notification, parse_mode="HTML")
            success += 1
        except Exception:
            failed += 1

    await message.answer(
        f"📢 User notification completed.\n"
        f"✅ Sent: {success}\n"
        f"❌ Failed: {failed}",
        reply_markup=admin_reply_keyboard(),
    )


@admin_router.message(StateFilter("*"), F.text == BTN_SETTINGS)
async def btn_admin_settings(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "⚙️ <b>Settings</b>\n\nChoose a setting below:",
        reply_markup=settings_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    StateFilter("*"),
    F.text == BTN_ADD_USER_LIMIT,
)
async def btn_add_user_limit(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_add_limit_user_id)
    await message.answer(
        "👤 Enter the specific User ID:",
        reply_markup=add_limit_cancel_reply_keyboard(),
    )


@admin_router.message(
    AdminStates.waiting_for_add_limit_user_id,
    F.text == BTN_CANCEL_ADD_LIMIT,
)
async def btn_cancel_add_limit(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "❌ Add Limit was cancelled.",
        reply_markup=user_setting_reply_keyboard(),
    )


@admin_router.message(
    AdminStates.waiting_for_add_limit_user_id,
    F.text == BTN_BACK_USER_SETTING,
)
async def btn_back_user_setting(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "⚙️ <b>User Setting</b>\n\nChoose a setting below:",
        reply_markup=user_setting_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_add_limit_user_id, F.text)
async def handle_add_limit_user_id(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("❌ Enter a numeric User ID.")
        return
    target_id = int(raw)
    if not get_user(target_id):
        await message.answer(
            f"❌ <code>{target_id}</code> — this User is not in the database.",
            parse_mode="HTML",
        )
        return
    await state.update_data(add_limit_user_id=target_id)
    await state.set_state(AdminStates.waiting_for_add_limit_value)
    await message.answer(
        "⏳ Enter duration and how many additional Bots to allow.\n\n"
        "Format: <code>7d 3</code> or <code>12h 2</code>\n"
        "(days/hours, then additional bot count)",
        reply_markup=add_limit_cancel_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    AdminStates.waiting_for_add_limit_value,
    F.text.in_({BTN_CANCEL_ADD_LIMIT, BTN_BACK_USER_SETTING}),
)
async def btn_cancel_add_limit_value(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "⚙️ <b>User Setting</b>\n\nChoose a setting below:",
        reply_markup=user_setting_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_add_limit_value, F.text)
async def handle_add_limit_value(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return

    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|d|day|days)"
        r"\s*[,\s]+\s*(\d+)\s*",
        message.text,
        re.IGNORECASE,
    )
    if not match:
        await message.answer(
            "❌ Invalid format. Use <code>7d 3</code> or <code>12h 2</code>.",
            parse_mode="HTML",
        )
        return

    duration_value = float(match.group(1))
    unit = match.group(2).lower()
    bot_limit_add = int(match.group(3))
    if duration_value <= 0 or bot_limit_add <= 0:
        await message.answer("❌ Duration and additional bot count must be greater than 0.")
        return

    multiplier = 3600 if unit.startswith("h") else 86400
    duration_seconds = int(duration_value * multiplier)
    data = await state.get_data()
    target_id = data.get("add_limit_user_id")
    success, new_limit, expiry = add_user_hosting_limit(
        target_id, duration_seconds, bot_limit_add
    )
    if not success:
        await state.clear()
        await _restore_admin_kb(message, "❌ User was not found.")
        return

    await state.clear()
    limit_text = "Unlimited" if new_limit is None else str(new_limit)
    await _restore_admin_kb(
        message,
        f"✅ User <code>{target_id}</code> limit updated.\n\n"
        f"➕ Additional Bots: <b>{bot_limit_add}</b>\n"
        f"🎯 Total Bot Limit: <b>{limit_text}</b>\n"
        f"⏳ Hosting Until: <code>{html.escape(expiry[:19].replace('T', ' '))}</code>",
    )


@admin_router.message(StateFilter("*"), F.text == "👑 Admin Management")
async def btn_admin_management(message: Message, state: FSMContext):
    if not await _master_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "👑 <b>Admin Management</b>\n\nChoose an option below:",
        reply_markup=admin_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == "📋 Admin List")
async def btn_admin_list(message: Message, state: FSMContext):
    if not await _master_only_msg(message):
        return
    await state.clear()
    admin_ids = sorted(load_admin_ids())
    lines = ["👑 <b>Admin List</b>", ""]
    for number, user_id in enumerate(admin_ids, start=1):
        role = " — Master Admin" if user_id == ADMIN_ID else ""
        lines.append(f"{number}. <code>{user_id}</code>{role}")
    await message.answer(
        "\n".join(lines),
        reply_markup=admin_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == "➕ Add Admin")
async def btn_add_admin(message: Message, state: FSMContext):
    if not await _master_only_msg(message):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_add_admin_id)
    await message.answer(
        "➕ Enter the numeric Telegram User ID to add as an Admin:",
        reply_markup=admin_management_cancel_reply_keyboard(),
    )


@admin_router.message(StateFilter("*"), F.text == "➖ Remove Admin")
async def btn_remove_admin(message: Message, state: FSMContext):
    if not await _master_only_msg(message):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_remove_admin_id)
    await message.answer(
        "➖ Enter the numeric Telegram User ID to remove from Admins:",
        reply_markup=admin_management_cancel_reply_keyboard(),
    )


@admin_router.message(
    AdminStates.waiting_for_add_admin_id,
    F.text.in_({"❌ Cancel Admin Action", "🔙 Back to Admin Management"}),
)
@admin_router.message(
    AdminStates.waiting_for_remove_admin_id,
    F.text.in_({"❌ Cancel Admin Action", "🔙 Back to Admin Management"}),
)
async def btn_cancel_admin_action(message: Message, state: FSMContext):
    if not await _master_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "👑 <b>Admin Management</b>\n\nChoose an option below:",
        reply_markup=admin_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_add_admin_id, F.text)
async def handle_add_admin_id(message: Message, state: FSMContext):
    if not await _master_only_msg(message):
        return
    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("❌ Enter a numeric Telegram User ID.")
        return
    target_id = int(raw)
    if not add_admin(target_id):
        await message.answer(
            f"ℹ️ <code>{target_id}</code> is already an Admin.",
            parse_mode="HTML",
        )
        return
    await state.clear()
    await message.answer(
        f"✅ <code>{target_id}</code> has been added as an Admin.",
        reply_markup=admin_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_remove_admin_id, F.text)
async def handle_remove_admin_id(message: Message, state: FSMContext):
    if not await _master_only_msg(message):
        return
    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("❌ Enter a numeric Telegram User ID.")
        return
    target_id = int(raw)
    if target_id == ADMIN_ID:
        await message.answer("❌ The Master Admin cannot be removed.")
        return
    if not remove_admin(target_id):
        await message.answer(
            f"ℹ️ <code>{target_id}</code> is not in the Admin list.",
            parse_mode="HTML",
        )
        return
    await state.clear()
    await message.answer(
        f"✅ <code>{target_id}</code> has been removed from Admins.",
        reply_markup=admin_management_reply_keyboard(),
        parse_mode="HTML",
    )


# ════════════════════════════════════════════════════════════════════════════════
# ⚙️ User Bot Limit — FSM
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_USER_SETTING)
async def btn_admin_user_setting(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "⚙️ <b>User Setting</b>\n\nChoose a setting below:",
        reply_markup=user_setting_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == BTN_CHANNEL_VERIFICATION)
async def btn_channel_verification(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "📢 <b>Channel Verification</b>\n\n"
        "Users must join every Channel/Group listed here before using the User Panel.",
        reply_markup=channel_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == BTN_ADD_REQUIRED_CHANNEL)
async def btn_add_required_channel(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_channel_name)
    await message.answer(
        "📢 Enter the Channel/Group name:",
        reply_markup=channel_name_cancel_reply_keyboard(),
    )


@admin_router.message(
    AdminStates.waiting_for_channel_name,
    F.text.in_({BTN_CANCEL_CHANNEL_ADD, BTN_BACK_CHANNEL_VERIFICATION}),
)
async def cancel_channel_name(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "📢 <b>Channel Verification</b>\n\nChoose an option below:",
        reply_markup=channel_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_channel_name, F.text)
async def handle_channel_name(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    channel_name = message.text.strip()
    if not channel_name:
        await message.answer("❌ Channel name cannot be empty.")
        return
    await state.update_data(channel_name=channel_name)
    await state.set_state(AdminStates.waiting_for_channel_link)
    await message.answer(
        "🔗 Now send the Channel/Group link.\n\n"
        "Use a public link such as <code>https://t.me/your_channel</code>.",
        reply_markup=channel_link_cancel_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    AdminStates.waiting_for_channel_link,
    F.text.in_({BTN_CANCEL_CHANNEL_ADD, BTN_BACK_CHANNEL_VERIFICATION}),
)
async def cancel_channel_link(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "📢 <b>Channel Verification</b>\n\nChoose an option below:",
        reply_markup=channel_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_channel_link, F.text)
async def handle_channel_link(
    message: Message,
    state: FSMContext,
    bot: Bot,
):
    if not await _admin_only_msg(message):
        return

    link = message.text.strip()
    match = re.fullmatch(
        r"(?:https?://)?t\.me/([A-Za-z0-9_]{5,})/?",
        link,
        re.IGNORECASE,
    )
    if link.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_]{5,}", link):
        lookup = link
        public_link = f"https://t.me/{link[1:]}"
    elif match:
        lookup = f"@{match.group(1)}"
        public_link = f"https://t.me/{match.group(1)}"
    else:
        await message.answer(
            "❌ Invalid Channel/Group link.\n"
            "Send a public link like <code>https://t.me/your_channel</code>.",
            parse_mode="HTML",
        )
        return

    try:
        chat = await bot.get_chat(chat_id=lookup)
    except Exception as exc:
        await message.answer(
            "❌ Could not find this Channel/Group. Make sure the link is public "
            "and the Bot is an Admin in that chat.\n\n"
            f"<code>{html.escape(str(exc))}</code>",
            parse_mode="HTML",
        )
        return

    chat_type = getattr(chat.type, "value", chat.type)
    if str(chat_type).lower() not in {"channel", "group", "supergroup"}:
        await message.answer(
            "❌ The provided link is not a Telegram Channel/Group.\n"
            f"Detected type: <code>{html.escape(str(chat_type))}</code>",
            parse_mode="HTML",
        )
        return

    data = await state.get_data()
    channel_name = data.get("channel_name", "").strip()
    if not add_required_channel(chat.id, channel_name, public_link):
        await message.answer(
            f"ℹ️ This Channel is already in the required list.\n"
            f"🆔 ID: <code>{chat.id}</code>",
            parse_mode="HTML",
        )
        return

    await state.clear()
    await message.answer(
        f"✅ <b>Required Channel added.</b>\n\n"
        f"📢 Name: <b>{html.escape(channel_name)}</b>\n"
        f"🔗 Link: <code>{html.escape(public_link)}</code>\n"
        f"🆔 Channel ID: <code>{chat.id}</code>",
        reply_markup=channel_management_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == BTN_CHANNEL_LIST_REMOVE)
async def btn_channel_list_remove(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    channels = load_required_channels()
    if not channels:
        await message.answer(
            "📢 <b>Required Channel List</b>\n\n"
            "<i>No required Channels have been added.</i>",
            reply_markup=channel_management_reply_keyboard(),
            parse_mode="HTML",
        )
        return

    lines = ["📢 <b>Required Channel List</b>", f"Total: <b>{len(channels)}</b>", ""]
    for number, channel in enumerate(channels.values(), start=1):
        lines.append(
            f"{number}. 📢 <b>{html.escape(str(channel.get('name', 'Channel')))}</b>\n"
            f"   🆔 ID: <code>{channel.get('chat_id', '—')}</code>\n"
            f"   🔗 {html.escape(str(channel.get('link', '—')))}"
        )
    await message.answer(
        "\n".join(lines),
        reply_markup=required_channels_admin_keyboard(list(channels)),
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("remove_required_channel_"))
async def callback_remove_required_channel(callback: CallbackQuery):
    if not await _admin_only_cb(callback):
        return
    chat_id = callback.data[len("remove_required_channel_"):]
    if not chat_id.lstrip("-").isdigit():
        await callback.answer("❌ Invalid Channel ID.", show_alert=True)
        return
    if not remove_required_channel(chat_id):
        await callback.answer("ℹ️ This Channel was already removed.", show_alert=True)
        return

    channels = load_required_channels()
    if not channels:
        await callback.message.edit_text(
            "📢 <b>Required Channel List</b>\n\n"
            "<i>No required Channels have been added.</i>",
            parse_mode="HTML",
        )
    else:
        lines = [
            "📢 <b>Required Channel List</b>",
            f"Total: <b>{len(channels)}</b>",
            "",
        ]
        for number, channel in enumerate(channels.values(), start=1):
            lines.append(
                f"{number}. 📢 <b>{html.escape(str(channel.get('name', 'Channel')))}</b>\n"
                f"   🆔 ID: <code>{channel.get('chat_id', '—')}</code>\n"
                f"   🔗 {html.escape(str(channel.get('link', '—')))}"
            )
        await callback.message.edit_text(
            "\n".join(lines),
            reply_markup=required_channels_admin_keyboard(list(channels)),
            parse_mode="HTML",
        )
    await callback.answer(f"✅ Channel {chat_id} removed.")


@admin_router.message(StateFilter("*"), F.text == BTN_DEPLOYMENT_ACCESS)
async def btn_admin_deployment_access(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "🚀 <b>Deployment Access</b>\n\n"
        "When global Deployment is OFF, only users listed here can deploy new Bots.",
        reply_markup=deployment_access_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == BTN_BACK_USER_SETTING)
async def btn_back_to_user_setting(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "⚙️ <b>User Setting</b>\n\nChoose a setting below:",
        reply_markup=user_setting_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == BTN_GRANT_DEPLOYMENT_ACCESS)
async def btn_grant_deployment_access(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_deployment_access_user_id)
    await message.answer(
        "➕ Enter the numeric User ID to grant Deployment Access:",
        reply_markup=deployment_access_cancel_reply_keyboard(),
    )


@admin_router.message(StateFilter("*"), F.text == BTN_BACK_DEPLOYMENT_ACCESS)
async def btn_back_deployment_access(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "🚀 <b>Deployment Access</b>\n\nChoose an option below:",
        reply_markup=deployment_access_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    AdminStates.waiting_for_deployment_access_user_id,
    F.text.in_({BTN_CANCEL_DEPLOYMENT_ACCESS, BTN_BACK_DEPLOYMENT_ACCESS}),
)
async def btn_cancel_deployment_access(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "🚀 <b>Deployment Access</b>\n\nChoose an option below:",
        reply_markup=deployment_access_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_deployment_access_user_id, F.text)
async def handle_deployment_access_user_id(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return

    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("❌ Enter a numeric User ID.")
        return

    target_id = int(raw)
    user_data = get_user(target_id)
    if not user_data:
        await message.answer(
            f"❌ <code>{target_id}</code> — this User is not in the database.",
            parse_mode="HTML",
        )
        return

    if has_deployment_access(target_id):
        await message.answer(
            f"ℹ️ <code>{target_id}</code> already has Deployment Access.",
            parse_mode="HTML",
        )
        return

    await state.update_data(deployment_access_user_id=target_id)
    await state.set_state(AdminStates.waiting_for_deployment_access_duration)
    await message.answer(
        f"⏳ How long should User <code>{target_id}</code> be allowed "
        "to host Bots?\n\n"
        "Format: <code>7d</code>, <code>12h</code>, or <code>2.5d</code>.",
        reply_markup=deployment_access_cancel_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    AdminStates.waiting_for_deployment_access_duration,
    F.text.in_({BTN_CANCEL_DEPLOYMENT_ACCESS, BTN_BACK_DEPLOYMENT_ACCESS}),
)
async def cancel_deployment_access_duration(
    message: Message,
    state: FSMContext,
):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "🚀 <b>Deployment Access</b>\n\nChoose an option below:",
        reply_markup=deployment_access_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    AdminStates.waiting_for_deployment_access_duration,
    F.text,
)
async def handle_deployment_access_duration(
    message: Message,
    state: FSMContext,
):
    if not await _admin_only_msg(message):
        return

    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|d|day|days)\s*",
        message.text,
        re.IGNORECASE,
    )
    if not match:
        await message.answer(
            "❌ Invalid format. Use <code>7d</code>, <code>12h</code>, "
            "or <code>2.5d</code>.",
            parse_mode="HTML",
        )
        return

    duration_value = float(match.group(1))
    unit = match.group(2).lower()
    if duration_value <= 0:
        await message.answer("❌ Hosting duration must be greater than 0.")
        return

    multiplier = 3600 if unit.startswith("h") else 86400
    duration_seconds = int(duration_value * multiplier)
    data = await state.get_data()
    target_id = data.get("deployment_access_user_id")
    if not target_id or has_deployment_access(target_id):
        await state.clear()
        await _restore_admin_kb(message, "❌ This Deployment Access session is no longer valid.")
        return

    # The requested duration extends the user's actual hosting expiry as well
    # as the temporary deployment permission.
    success, _new_limit, expires_at = add_user_hosting_limit(
        target_id,
        duration_seconds,
        0,
    )
    if not success or not grant_deployment_access(target_id, expires_at):
        await state.clear()
        await _restore_admin_kb(message, "❌ Could not grant Deployment Access.")
        return

    await state.clear()
    user_data = get_user(target_id) or {}
    username = html.escape(str(user_data.get("username") or "—"))
    await message.answer(
        f"✅ <b>Deployment Access granted.</b>\n\n"
        f"🆔 User ID: <code>{target_id}</code>\n"
        f"📛 Username: @{username}\n"
        f"⏳ Hosting Until: <code>{html.escape(expires_at[:19].replace('T', ' '))}</code>",
        reply_markup=deployment_access_reply_keyboard(),
        parse_mode="HTML",
    )


def deployment_access_report() -> tuple[str, list[int], bytes]:
    access = load_deployment_access()
    users = get_all_users()
    user_ids = sorted(int(uid) for uid in access if uid.isdigit())

    lines = [
        "🚀 <b>Deployment Access List</b>",
        f"Total: <b>{len(user_ids)}</b>",
        "",
    ]
    report_users = {}
    for number, user_id in enumerate(user_ids, start=1):
        uid = str(user_id)
        user = users.get(uid, {})
        username = user.get("username") or "—"
        record = access.get(uid, "—")
        if isinstance(record, dict):
            granted_at = record.get("granted_at", "—")
            expires_at = record.get("expires_at", "—")
        else:
            granted_at = record
            expires_at = "Unlimited (legacy access)"
        access_active = has_deployment_access(user_id)
        status = "Blocked" if user.get("is_blocked") else "Active"
        lines.extend([
            f"{number}. 🆔 <code>{user_id}</code>",
            f"   📛 Username: @{html.escape(str(username).lstrip('@'))}",
            f"   📌 User Status: {status}",
            f"   🚦 Access Status: {'Active' if access_active else 'Expired'}",
            f"   ✅ Access Granted: <code>{html.escape(str(granted_at)[:19].replace('T', ' '))}</code>",
            f"   ⏳ Access Until: <code>{html.escape(str(expires_at)[:19].replace('T', ' '))}</code>",
            "",
        ])
        report_users[uid] = {
            "user_id": user_id,
            "username": username,
            "user_status": status,
            "deployment_access": "Granted",
            "access_granted_at": granted_at,
            "access_expires_at": expires_at,
            "access_status": "Active" if access_active else "Expired",
        }

    if not user_ids:
        lines.append("<i>No users currently have Deployment Access.</i>")

    return "\n".join(lines), user_ids, build_users_excel(report_users)


async def send_deployment_access_report(message: Message, bot: Bot) -> None:
    report_text, user_ids, excel_data = deployment_access_report()
    chunks = []
    current = ""
    for line in report_text.splitlines():
        if current and len(current) + len(line) + 1 > 4000:
            chunks.append(current.rstrip())
            current = ""
        current += line + "\n"
    if current.strip():
        chunks.append(current.rstrip())

    for chunk in chunks:
        await message.answer(
            chunk,
            reply_markup=deployment_access_keyboard(user_ids) if chunk == chunks[-1] else None,
            parse_mode="HTML",
        )

    await bot.send_document(
        chat_id=message.from_user.id,
        document=BufferedInputFile(
            excel_data,
            filename="deployment_access_users.xlsx",
        ),
        caption="📊 Excel file with Deployment Access users.",
    )
    await message.answer(
        "🚀 Deployment Access:",
        reply_markup=deployment_access_reply_keyboard(),
    )


@admin_router.message(StateFilter("*"), F.text == BTN_ACCESS_LIST)
async def btn_deployment_access_list(
    message: Message,
    state: FSMContext,
    bot: Bot,
):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await send_deployment_access_report(message, bot)


@admin_router.callback_query(F.data.startswith("revoke_deploy_"))
async def callback_revoke_deployment_access(callback: CallbackQuery):
    if not await _admin_only_cb(callback):
        return

    raw_user_id = callback.data[len("revoke_deploy_"):]
    if not raw_user_id.isdigit():
        await callback.answer("❌ Invalid User ID.", show_alert=True)
        return

    target_id = int(raw_user_id)
    if not revoke_deployment_access(target_id):
        await callback.answer("ℹ️ This access was already revoked.", show_alert=True)
        return

    report_text, user_ids, _ = deployment_access_report()
    await callback.message.edit_text(
        report_text,
        reply_markup=deployment_access_keyboard(user_ids),
        parse_mode="HTML",
    )
    await callback.answer(f"✅ Deployment Access revoked for {target_id}.")


@admin_router.message(StateFilter("*"), F.text == BTN_BOT_LIMIT)
async def btn_admin_bot_limit(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_default_bot_limit)
    current_limit = get_default_bot_limit()
    current_text = str(current_limit) if current_limit is not None else "Unlimited"
    await message.answer(
        "⚙️ <b>Default User Bot Limit</b>\n\n"
        f"Current default limit: <b>{current_text}</b>\n\n"
        "Enter the new maximum Bot count for all Users.\n"
        "<i>Enter -1 for Unlimited.</i>",
        reply_markup=bot_limit_cancel_inline_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    AdminStates.waiting_for_default_bot_limit,
    F.text == BTN_CANCEL_BOT_LIMIT,
)
async def btn_cancel_bot_limit(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await _restore_admin_kb(message, "❌ Bot limit setup was cancelled.")


@admin_router.callback_query(
    AdminStates.waiting_for_default_bot_limit,
    F.data == "cancel_default_bot_limit",
)
async def callback_cancel_bot_limit(callback: CallbackQuery, state: FSMContext):
    if not await _admin_only_cb(callback):
        return
    await state.clear()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "❌ Bot limit setup was cancelled.",
        reply_markup=admin_reply_keyboard(),
    )
    await callback.answer()


@admin_router.message(AdminStates.waiting_for_default_bot_limit, F.text)
async def handle_default_bot_limit_value(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return

    raw = message.text.strip()
    if raw == "-1":
        new_limit = None
    elif raw.isdigit():
        new_limit = int(raw)
    else:
        await message.answer(
            "❌ Enter a valid number: 0 or higher for a limit, or -1 for Unlimited."
        )
        return

    set_default_bot_limit(new_limit)
    limit_text = str(new_limit) if new_limit is not None else "Unlimited"
    total_users = len(get_all_users())
    await state.clear()
    await _restore_admin_kb(
        message,
        f"✅ Default Bot limit <b>{limit_text}</b> set for all Users.\n"
        f"👥 Total Users: <b>{total_users}</b>",
    )


# ════════════════════════════════════════════════════════════════════════════════
# 🔙 Back to User Menu
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_BACK_ADMIN_PANEL)
async def btn_back_admin_panel(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "🛡 <b>Admin Panel</b>\n\nChoose an option below:",
        reply_markup=admin_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == BTN_BACK_USER_MENU)
async def btn_back_user_menu(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await message.answer(
        "🤖 <b>Master Bot Manager V2</b>\n\nChoose an option from the menu:",
        reply_markup=main_reply_keyboard(is_admin=True),
        parse_mode="HTML",
    )


# ════════════════════════════════════════════════════════════════════════════════
# 📊 System Stats
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_STATS)
async def btn_admin_stats(message: Message):
    if not await _admin_only_msg(message):
        return
    try:
        cpu_pct = psutil.cpu_percent(interval=1)
        ram     = psutil.virtual_memory()
        disk    = psutil.disk_usage(os.path.abspath("/"))

        ram_used   = ram.used  / (1024 ** 3)
        ram_total  = ram.total / (1024 ** 3)
        disk_used  = disk.used  / (1024 ** 3)
        disk_total = disk.total / (1024 ** 3)
        disk_free  = disk.free  / (1024 ** 3)

        text = (
            "📊 <b>System Stats (Real-time)</b>\n\n"
            f"🖥  <b>CPU Usage:</b>  {cpu_pct:.1f}%\n\n"
            f"🧠 <b>RAM:</b>\n"
            f"   • Used:  {ram_used:.2f} GB\n"
            f"   • Total: {ram_total:.2f} GB\n"
            f"   • Usage: {ram.percent:.1f}%\n\n"
            f"💾 <b>Disk:</b>\n"
            f"   • Used:  {disk_used:.2f} GB\n"
            f"   • Free:  {disk_free:.2f} GB\n"
            f"   • Total: {disk_total:.2f} GB\n"
            f"   • Usage: {disk.percent:.1f}%"
        )
    except Exception as e:
        text = f"❌ Could not fetch stats:\n<code>{html.escape(str(e))}</code>"

    await message.answer(text, parse_mode="HTML")


# ════════════════════════════════════════════════════════════════════════════════
# 📢 Broadcast — FSM
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_BROADCAST)
async def btn_admin_broadcast(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.set_state(AdminStates.waiting_for_broadcast)
    await message.answer(
        "📢 <b>Broadcast Message</b>\n\n"
        "Send the message you want to broadcast now.\n"
        "Text, photos, videos, and other content are supported.",
        reply_markup=broadcast_cancel_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(AdminStates.waiting_for_broadcast, F.text == BTN_CANCEL_BROADCAST)
async def btn_cancel_broadcast(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await _restore_admin_kb(message, "❌ Broadcast was cancelled.")


@admin_router.message(AdminStates.waiting_for_broadcast)
async def handle_broadcast_message(message: Message, state: FSMContext, bot: Bot):
    if not await _admin_only_msg(message):
        return

    await state.clear()
    users   = get_all_users()
    uids    = list(users.keys())
    total   = len(uids)
    success = 0
    failed  = 0

    status_msg = await message.answer(
        f"⏳ Broadcast is starting... ({total} Users)",
        reply_markup=admin_reply_keyboard(),
    )

    for uid in uids:
        try:
            await bot.copy_message(
                chat_id=int(uid),
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            success += 1
        except Exception:
            failed += 1

    await status_msg.edit_text(
        f"📢 <b>Broadcast completed!</b>\n\n"
        f"✅ Successful: {success}\n"
        f"❌ Failed: {failed}\n"
        f"👥 Total: {total}",
        parse_mode="HTML",
    )


# ════════════════════════════════════════════════════════════════════════════════
# 👥 User Manager — FSM
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_USERS)
async def btn_admin_users(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return

    users   = get_all_users()
    total   = len(users)
    blocked = sum(1 for u in users.values() if u.get("is_blocked"))

    await state.clear()
    await message.answer(
        f"👥 <b>User Manager</b>\n\n"
        f"📋 Registered: <b>{total}</b>\n"
        f"🚫 Blocked:    <b>{blocked}</b>\n\n"
        f"Choose an option:",
        reply_markup=user_manager_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(StateFilter("*"), F.text == BTN_BAN_UNBAN)
async def btn_admin_user_lookup(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.set_state(AdminStates.waiting_for_user_id)
    await message.answer(
        "Enter a User ID to view, ban, or unban:",
        reply_markup=user_lookup_cancel_reply_keyboard(),
    )


@admin_router.message(StateFilter("*"), F.text == BTN_ALL_USERS)
async def btn_admin_all_users(message: Message, state: FSMContext, bot: Bot):
    if not await _admin_only_msg(message):
        return
    await send_all_users_report(message, state, bot)


@admin_router.callback_query(F.data == "admin_all_users")
async def callback_admin_all_users(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if not await _admin_only_cb(callback):
        return
    await send_all_users_report(callback.message, state, bot)
    await callback.answer()


async def send_all_users_report(message: Message, state: FSMContext, bot: Bot):
    users = get_all_users()
    await state.clear()

    if not users:
        await message.answer("❌ No users found.")
        return

    detail_lines = ["👥 <b>All Registered Users</b>", f"Total: <b>{len(users)}</b>", ""]
    for number, (uid, user) in enumerate(users.items(), start=1):
        username = user.get("username") or "—"
        status = "Blocked" if user.get("is_blocked") else "Active"
        limit = user.get("bot_limit")
        limit_text = "Unlimited" if limit is None else str(limit)
        registered = user.get("registered_at", "—")
        detail_lines.append(
            f"{number}. 🆔 <code>{html.escape(str(user.get('user_id', uid)))}</code> | "
            f"📛 @{html.escape(str(username).lstrip('@'))}\n"
            f"   📌 {status} | 🎯 Limit: {html.escape(limit_text)} | "
            f"📅 {html.escape(str(registered)[:19].replace('T', ' '))}"
        )

    detail_text = "\n".join(detail_lines)
    if len(detail_text) <= 4096:
        await message.answer(detail_text, parse_mode="HTML")
    else:
        # Telegram has a 4096-character message limit; keep the requested
        # single-message view usable by showing every user's core details.
        compact_lines = [
            "👥 <b>All Registered Users</b>",
            f"Total: <b>{len(users)}</b>",
            "",
        ]
        for number, (uid, user) in enumerate(users.items(), start=1):
            compact_lines.append(
                f"{number}. <code>{html.escape(str(user.get('user_id', uid)))}</code> "
                f"@{html.escape(str(user.get('username') or '—').lstrip('@'))} "
                f"({'Blocked' if user.get('is_blocked') else 'Active'})"
            )
        compact_text = "\n".join(compact_lines)
        await message.answer(compact_text[:4090], parse_mode="HTML")

    excel_data = build_users_excel(users)
    await bot.send_document(
        chat_id=message.from_user.id,
        document=BufferedInputFile(excel_data, filename="all_users.xlsx"),
        caption="📊 Excel file with all user details.",
    )
    await message.answer("✅ User details and Excel file sent.")


@admin_router.message(StateFilter("*"), F.text == BTN_BANNED_USERS)
async def btn_admin_banned_users(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return

    await state.clear()
    banned_users = [
        user for user in get_all_users().values()
        if user.get("is_blocked", False)
    ]
    if not banned_users:
        await message.answer(
            "🚫 <b>Banned Users</b>\n\n<i>No users are currently banned.</i>",
            reply_markup=admin_reply_keyboard(),
            parse_mode="HTML",
        )
        return

    lines = [
        "🚫 <b>Banned Users</b>",
        f"Total: <b>{len(banned_users)}</b>",
        "",
    ]
    for number, user in enumerate(banned_users, start=1):
        user_id = user.get("user_id", "—")
        username = user.get("username") or "—"
        registered = str(user.get("registered_at", "—"))
        hosting_until = user.get("hosting_expires_at") or "Unlimited"
        bot_limit = user.get("bot_limit")
        bot_limit_text = "Default" if bot_limit is None else str(bot_limit)
        managed_bots = len(get_user_bots(user_id)) if str(user_id).isdigit() else 0
        lines.extend([
            f"{number}. 🆔 User ID: <code>{html.escape(str(user_id))}</code>",
            f"   📛 Username: @{html.escape(str(username).lstrip('@'))}",
            f"   📅 Registered: <code>{html.escape(registered[:19].replace('T', ' '))}</code>",
            f"   ⏳ Hosting Until: <code>{html.escape(str(hosting_until)[:19].replace('T', ' '))}</code>",
            f"   🎯 Bot Limit: <b>{html.escape(bot_limit_text)}</b>",
            f"   🤖 Managed Bots: <b>{managed_bots}</b>",
            "",
        ])

    # Send the complete report in Telegram-safe chunks.
    chunks = []
    current = ""
    for line in lines:
        if current and len(current) + len(line) + 1 > 4000:
            chunks.append(current.rstrip())
            current = ""
        current += line + "\n"
    if current.strip():
        chunks.append(current.rstrip())

    for chunk in chunks:
        await message.answer(chunk, parse_mode="HTML")
    await message.answer("🛡 Admin Panel:", reply_markup=admin_reply_keyboard())


@admin_router.message(AdminStates.waiting_for_user_id, F.text == BTN_CANCEL_LOOKUP)
async def btn_cancel_lookup(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await _restore_admin_kb(message, "❌ Lookup was cancelled.")


@admin_router.message(AdminStates.waiting_for_user_id, F.text)
async def handle_user_id_input(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return

    raw = message.text.strip()
    if not raw.lstrip("-").isdigit():
        await message.answer("❌ Enter a numeric User ID.")
        return

    target_id = int(raw)
    user_data = get_user(target_id)
    if not user_data:
        await message.answer(
            f"❌ <code>{target_id}</code> — this User is not in the database.",
            parse_mode="HTML",
        )
        return

    await state.clear()

    username   = user_data.get("username") or "—"
    blocked    = user_data.get("is_blocked", False)
    reg_at     = user_data.get("registered_at", "—")
    status_txt = "🚫 Blocked" if blocked else "✅ Active"

    await message.answer(
        f"👤 <b>User Info</b>\n\n"
        f"🆔 ID:         <code>{target_id}</code>\n"
        f"📛 Username:   @{html.escape(username)}\n"
        f"📌 Status:     {status_txt}\n"
        f"📅 Registered: {reg_at[:19].replace('T', ' ')}",
        reply_markup=admin_user_info_keyboard(target_id, blocked),
        parse_mode="HTML",
    )
    await _restore_admin_kb(message, "🛡 Admin Panel:")


# ════════════════════════════════════════════════════════════════════════════════
# 📥 User ZIP Download — FSM + Callback
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_ZIP_DOWNLOAD)
async def btn_admin_zip_download(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_zip_download_user_id)
    await message.answer(
        "📥 <b>User ZIP Download</b>\n\n"
        "Enter the User ID whose Bot ZIP you want to download.",
        reply_markup=zip_download_cancel_reply_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(
    AdminStates.waiting_for_zip_download_user_id,
    F.text == BTN_CANCEL_ZIP,
)
async def btn_cancel_zip_download(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return
    await state.clear()
    await _restore_admin_kb(message, "❌ ZIP Download was cancelled.")


@admin_router.message(AdminStates.waiting_for_zip_download_user_id, F.text)
async def handle_zip_download_user_id(message: Message, state: FSMContext):
    if not await _admin_only_msg(message):
        return

    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("❌ Enter a numeric User ID.")
        return

    target_id = int(raw)
    if not get_user(target_id):
        await message.answer(
            f"❌ <code>{target_id}</code> — this User is not in the database.",
            parse_mode="HTML",
        )
        return

    bots = pm.get_user_procs(target_id)
    if not bots:
        await state.clear()
        await _restore_admin_kb(
            message,
            f"❌ User <code>{target_id}</code> has no managed Bots.",
        )
        return

    await state.update_data(zip_download_user_id=target_id)
    await message.answer(
        f"📥 Select a Bot for User <code>{target_id}</code>:\n"
        "✅ = original ZIP is available, ⚠️ = original ZIP is missing.",
        reply_markup=admin_zip_download_keyboard(bots),
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("admin_zip_download_"))
async def callback_admin_zip_download(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
):
    if not await _admin_only_cb(callback):
        return

    bot_name = callback.data[len("admin_zip_download_"):]
    if not any(proc["name"] == bot_name for proc in pm.get_all_procs()):
        await callback.answer("❌ Bot not found.", show_alert=True)
        return

    source_zip_path = original_zip_path_from_name(bot_name)
    if not os.path.exists(source_zip_path):
        await callback.answer(
            "⚠️ The original ZIP for this Bot is not available.",
            show_alert=True,
        )
        return

    await callback.answer("⏳ Sending the original ZIP...")
    try:
        with open(source_zip_path, "rb") as source_file:
            data = source_file.read()
        await bot.send_document(
            chat_id=callback.from_user.id,
            document=BufferedInputFile(data, filename=f"{bot_name}.zip"),
            caption=(
                f"📥 <b>Original ZIP</b>\n"
                f"🤖 Bot: <code>{html.escape(bot_name)}</code>"
            ),
            parse_mode="HTML",
        )
        await state.clear()
        if callback.message:
            await callback.message.answer(
                "🛡 Admin Panel:",
                reply_markup=admin_reply_keyboard(),
            )
    except Exception as e:
        await callback.message.answer(
            f"❌ Could not send the ZIP:\n<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )


# ─── Block / Unblock Inline Callbacks ────────────────────────────────────────

@admin_router.callback_query(F.data.startswith("admin_block_"))
async def callback_block_user(callback: CallbackQuery, bot: Bot):
    if not await _admin_only_cb(callback):
        return
    target_id = int(callback.data[len("admin_block_"):])

    if target_id == ADMIN_ID:
        await callback.answer("❌ The Admin cannot be blocked.", show_alert=True)
        return

    ok = block_user(target_id)
    if not ok:
        await callback.answer("❌ User not found.", show_alert=True)
        return

    await callback.message.edit_reply_markup(
        reply_markup=admin_user_info_keyboard(target_id, blocked=True)
    )
    try:
        await bot.send_message(
            chat_id=target_id,
            text=(
                "⛔ <b>You are blocked from this Bot.</b>\n\n"
                "You can only use the Support button to contact the Admin."
            ),
            reply_markup=blocked_user_keyboard(),
            parse_mode="HTML",
        )
    except Exception:
        # The user may not have started the Bot or may have blocked it.
        pass
    await callback.answer(f"✅ {target_id} has been blocked.")


@admin_router.callback_query(F.data.startswith("admin_unblock_"))
async def callback_unblock_user(callback: CallbackQuery):
    if not await _admin_only_cb(callback):
        return
    target_id = int(callback.data[len("admin_unblock_"):])

    ok = unblock_user(target_id)
    if not ok:
        await callback.answer("❌ User not found.", show_alert=True)
        return

    await callback.message.edit_reply_markup(
        reply_markup=admin_user_info_keyboard(target_id, blocked=False)
    )
    await callback.answer(f"✅ {target_id} has been unblocked.")


# ════════════════════════════════════════════════════════════════════════════════
# 🤖 Active Bots Summary — reads active_processes.json via process_manager
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_BOTS)
async def btn_admin_bots(message: Message):
    if not await _admin_only_msg(message):
        return

    all_procs = pm.get_all_procs()

    if not all_procs:
        await message.answer(
            "🤖 <b>Active Bots Summary</b>\n\n<i>No managed Bots.</i>",
            parse_mode="HTML",
        )
        return

    running = sum(1 for p in all_procs if p["alive"])
    stopped = len(all_procs) - running

    # Group by user_id
    user_map: dict[str, list[str]] = {}
    for p in all_procs:
        emoji = "🟢" if p["alive"] else "🔴"
        label = "Running" if p["alive"] else "Stopped"
        uid   = p["user_id"]
        entry = f"{emoji} {p['name']} [PID:{p['pid']}] [{label}]"
        user_map.setdefault(uid, []).append(entry)

    lines = [
        "🤖 <b>Active Bots Summary</b>\n",
        f"📦 Total Tracked: <b>{len(all_procs)}</b>",
        f"🟢 Running:       <b>{running}</b>",
        f"🔴 Stopped:       <b>{stopped}</b>",
        "\n<b>── Per-User Breakdown ──</b>",
    ]
    for uid, bot_list in user_map.items():
        lines.append(f"\n👤 User <code>{uid}</code>:")
        for entry in bot_list:
            lines.append(f"   {entry}")

    await message.answer("\n".join(lines), parse_mode="HTML")


# ════════════════════════════════════════════════════════════════════════════════
# 🔄 System Restart — kill all tracked PIDs and respawn via Popen
# ════════════════════════════════════════════════════════════════════════════════

@admin_router.message(StateFilter("*"), F.text == BTN_RESTART)
async def btn_admin_restart(message: Message):
    if not await _admin_only_msg(message):
        return

    all_procs = pm.get_all_procs()

    if not all_procs:
        await message.answer(
            "ℹ️ No tracked Bots. There is nothing to restart.",
            parse_mode="HTML",
        )
        return

    status_msg = await message.answer(
        f"⏳ Restarting {len(all_procs)} Bots...",
        parse_mode="HTML",
    )

    ok_count    = 0
    fail_count  = 0
    result_lines: list[str] = []

    for proc_info in all_procs:
        bot_name   = proc_info["name"]
        old_pid    = proc_info["pid"]
        bot_folder = proc_info["folder"]

        # ── Kill existing process ──────────────────────────────────────────────
        if proc_info["alive"]:
            try:
                old_proc = psutil.Process(old_pid)
                old_proc.terminate()
                try:
                    old_proc.wait(timeout=5)
                except psutil.TimeoutExpired:
                    old_proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass  # Already gone — fine

        # ── Validate folder still exists ──────────────────────────────────────
        if not bot_folder or not os.path.exists(bot_folder):
            result_lines.append(f"❌ {html.escape(bot_name)}: folder not found, skipped.")
            fail_count += 1
            pm.unregister(bot_name)
            continue

        # ── Spawn fresh process ───────────────────────────────────────────────
        try:
            ok, err = install_requirements(bot_folder)
            if not ok:
                result_lines.append(
                    f"❌ {html.escape(bot_name)}: environment setup failed — "
                    f"{html.escape(err[:500])}"
                )
                fail_count += 1
                continue

            log_path = os.path.join(bot_folder, "bot.log")
            log_file = open(log_path, "a", encoding="utf-8", errors="replace")

            # Force UTF-8 in the child so emoji print() never crashes on cp1252
            env = os.environ.copy()
            env["PYTHONUTF8"]       = "1"
            env["PYTHONIOENCODING"] = "utf-8"

            flags = 0
            if os.name == "nt":
                flags = subprocess.CREATE_NEW_CONSOLE

            new_proc = subprocess.Popen(
                [bot_python_path(bot_folder), "main.py"],
                cwd=bot_folder,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=flags,
            )
            pm.update_pid(bot_name, new_proc.pid)
            result_lines.append(
                f"✅ {html.escape(bot_name)}: PID {old_pid} → {new_proc.pid}"
            )
            ok_count += 1
        except Exception as e:
            result_lines.append(f"❌ {html.escape(bot_name)}: {html.escape(str(e))}")
            fail_count += 1

    summary = (
        f"🔄 <b>System Restart completed!</b>\n\n"
        f"✅ Successful: {ok_count}\n"
        f"❌ Failed: {fail_count}\n\n"
        + "\n".join(result_lines)
    )
    await status_msg.edit_text(summary, parse_mode="HTML")


# ── main.py entrypoint ───────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        # Explicitly pass UTF-8 so logging never falls back to cp1252 on Windows
        logging.StreamHandler(stream=sys.stderr),
    ],
)
# Patch the handler's stream encoding just in case reconfigure() was not enough
for _h in logging.root.handlers:
    if hasattr(_h, "stream") and hasattr(_h.stream, "reconfigure"):
        try:
            _h.stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

logger = logging.getLogger(__name__)


async def main():
    bot     = Bot(token=MASTER_BOT_TOKEN)
    storage = MemoryStorage()
    dp      = Dispatcher(storage=storage)

    # Global middleware — registers every user and enforces block list.
    # Must be registered on the dispatcher so it runs for ALL updates.
    dp.message.outer_middleware(UserMiddleware())
    dp.callback_query.outer_middleware(UserMiddleware())

    # admin_router first so its StateFilter("*") handlers for BTN_ADMIN_PANEL
    # are matched before the user router's StateFilter("*") handlers.
    dp.include_router(admin_router)
    dp.include_router(router)

    logger.info("Master Bot Manager V2 starting...")
    status_monitor_task = asyncio.create_task(monitor_bot_status(bot))

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        status_monitor_task.cancel()
        try:
            await status_monitor_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()
        logger.info("Bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
