import base64
import json
import logging
import os
import re
import time
import urllib.parse
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()  # loads .env locally; on Render uses real env vars

# ── logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ── config ────────────────────────────────────────────────────────────────────
BOT_TOKEN    = os.environ["BOT_TOKEN"]
CHANNEL_ID   = os.environ["CHANNEL_ID"]      # public/main channel where DB messages are posted
STORAGE_ID   = os.environ["STORAGE_ID"]      # private channel where JSON state is stored
ALLOWED_USER = int(os.environ.get("ALLOWED_USER_ID", "0"))

TG        = f"https://api.telegram.org/bot{BOT_TOKEN}"
STORE_KEY = "PANEL_BOT_DB"   # marker so we can find the storage message

# ── persistence (Telegram-based, survives restarts) ───────────────────────────

def _get_updates_from_storage() -> tuple[int | None, dict]:
    """
    Scan messages in STORAGE_ID channel by fetching via getUpdates trick —
    actually we use copyMessage/forwardMessage workaround.
    Real approach: send to storage channel, remember msg_id via a known first message.
    We store: first message = "PANEL_BOT_DB_ID:<msg_id_of_data_message>"
              second message = actual JSON data
    We find them by checking last ~20 messages via channel history (getUpdates offset trick).
    """
    # Use updates with negative chat: not available directly.
    # Reliable approach: store msg_id of data in env-like pinned, 
    # but since pinned is unreliable, we just always re-send and track via first message.
    # 
    # SIMPLEST RELIABLE METHOD:
    # Keep a local cache in memory (survives within same process run).
    # On startup, try getChat pinned. If that fails, create fresh storage.
    pass


# In-memory cache so we don't re-fetch every time within same run
_cache: dict = {}          # the data
_cache_msg_id: int | None = None   # message_id of the storage message in STORAGE_ID


def load_db() -> tuple[int | None, dict]:
    global _cache, _cache_msg_id
    if _cache_msg_id is not None:
        return _cache_msg_id, _cache

    # Try to find via pinned message
    r = requests.get(f"{TG}/getChat", params={"chat_id": STORAGE_ID})
    if r.ok:
        pinned = r.json().get("result", {}).get("pinned_message")
        if pinned and pinned.get("text", "").startswith(STORE_KEY + "\n"):
            try:
                data = json.loads(pinned["text"][len(STORE_KEY) + 1:])
                _cache_msg_id = pinned["message_id"]
                _cache = data
                log.info(f"Loaded DB from pinned message (msg_id={_cache_msg_id}), {len(data)} entries")
                return _cache_msg_id, _cache
            except Exception as e:
                log.warning(f"Failed to parse pinned message JSON: {e}")

    log.info("No existing storage found, starting fresh")
    return None, {}


def save_db(store_msg_id: int | None, data: dict) -> int:
    global _cache, _cache_msg_id
    text = STORE_KEY + "\n" + json.dumps(data)

    if store_msg_id:
        r = requests.post(f"{TG}/editMessageText", json={
            "chat_id": STORAGE_ID,
            "message_id": store_msg_id,
            "text": text,
        })
        if r.ok:
            _cache = data
            _cache_msg_id = store_msg_id
            log.info(f"Updated storage message (msg_id={store_msg_id}), {len(data)} entries")
            return store_msg_id
        else:
            log.warning(f"Edit failed: {r.text} — will create new storage message")

    # Create new
    r = requests.post(f"{TG}/sendMessage", json={
        "chat_id": STORAGE_ID,
        "text": text,
        "disable_notification": True,
    })
    if r.ok:
        msg_id = r.json()["result"]["message_id"]
        # Try to pin it
        pr = requests.post(f"{TG}/pinChatMessage", json={
            "chat_id": STORAGE_ID,
            "message_id": msg_id,
            "disable_notification": True,
        })
        if not pr.ok:
            log.warning(f"Pinning failed (bot may not be admin): {pr.text}")
        _cache = data
        _cache_msg_id = msg_id
        log.info(f"Created new storage message (msg_id={msg_id})")
        return msg_id

    log.error(f"save_db totally failed: {r.text}")
    return store_msg_id

# ── decoders ──────────────────────────────────────────────────────────────────

def decode_s(b64: str) -> tuple[str, str]:
    try:
        decoded = base64.b64decode(b64 + "==").decode("utf-8")
        parts   = decoded.split("|||")
        db_url  = parts[0].strip() if len(parts) > 0 else ""
        api_key = parts[1].strip() if len(parts) > 1 else ""
        return db_url, api_key
    except Exception:
        return "", ""


def parse_panel(url: str) -> tuple[str, str]:
    """Extract (db_url, api_key) from any panel URL format."""
    url = url.strip()
    try:
        p  = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(p.query)
        if "fb" in qs:
            return urllib.parse.unquote(qs["fb"][0]), qs.get("key", [""])[0]
        if "s" in qs:
            return decode_s(qs["s"][0])
    except Exception:
        pass
    return "", ""

# ── firebase checker ──────────────────────────────────────────────────────────

def check_db(db_url: str, api_key: str = "") -> tuple[bool, str]:
    endpoint = db_url.rstrip("/") + "/.json?shallow=true"
    if api_key:
        endpoint += f"&auth={api_key}"
    try:
        r = requests.get(endpoint, timeout=8)
        if r.status_code in (200, 401, 403):
            return True, f"HTTP {r.status_code}"
        return False, f"HTTP {r.status_code}"
    except requests.exceptions.Timeout:
        return False, "Timeout"
    except requests.exceptions.ConnectionError:
        return False, "Connection error"
    except Exception as e:
        return False, str(e)

# ── telegram helpers ──────────────────────────────────────────────────────────

def escape(text: str) -> str:
    return re.sub(r"([\_\*\[\]\(\)\~\`\>\#\+\-\=\|\{\}\.\!])", r"\\\1", text)


def build_msg(db_url: str, api_key: str, status: str = None, checked_at: str = None) -> str:
    key_line = f"`{escape(api_key)}`" if api_key else "_none_"
    msg = (
        f"🗄 DB:\n`{escape(db_url)}`\n\n"
        f"🔑 API KEY:\n{key_line}"
    )
    if status and checked_at:
        msg += f"\n\nStatus: {status}\nChecked on: {escape(checked_at)}"
    return msg


def tg_send(text: str, chat_id: str = None) -> int | None:
    r = requests.post(f"{TG}/sendMessage", json={
        "chat_id": chat_id or CHANNEL_ID,
        "text": text,
        "parse_mode": "MarkdownV2",
        "disable_web_page_preview": True,
    })
    if r.ok:
        return r.json()["result"]["message_id"]
    log.error(f"sendMessage failed: {r.text}")
    return None


def tg_edit(message_id: int, text: str) -> bool:
    r = requests.post(f"{TG}/editMessageText", json={
        "chat_id": CHANNEL_ID,
        "message_id": message_id,
        "text": text,
        "parse_mode": "MarkdownV2",
        "disable_web_page_preview": True,
    })
    return r.ok


def tg_reply(chat_id: int, text: str):
    requests.post(f"{TG}/sendMessage", json={
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "MarkdownV2",
        "disable_web_page_preview": True,
    })

# ── core actions ──────────────────────────────────────────────────────────────

def add_url(url: str, chat_id: int) -> str:
    """Parse a panel URL, post to channel, save message_id, return status."""
    db_url, api_key = parse_panel(url)
    if not db_url:
        return "❌ Could not decode a Firebase URL from that link\\."

    store_id, db = load_db()
    if db_url.strip("/") in {k.strip("/") for k in db}:
        return "⚠️ Already added this DB\\."

    msg_id = tg_send(build_msg(db_url, api_key))
    if not msg_id:
        return "❌ Failed to post to channel\\."

    db[db_url] = {"message_id": msg_id, "api_key": api_key}
    save_db(store_id, db)

    proj = re.search(r"https://([^.]+)\.firebaseio\.com", db_url)
    proj = proj.group(1) if proj else db_url
    return f"✅ Posted `{escape(proj)}` to channel\\."


def check_one(db_url: str) -> bool:
    """Check a single DB and edit its channel message. Returns alive status."""
    _, db = load_db()
    entry = db.get(db_url)
    if not entry:
        return False

    api_key    = entry.get("api_key", "")
    message_id = entry["message_id"]
    alive, reason = check_db(db_url, api_key)
    checked_at  = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
    status_line = "✅" if alive else "❌"

    tg_edit(message_id, build_msg(db_url, api_key, status_line, checked_at))
    return alive


def check_all(chat_id: int):
    """Check all saved DBs and report summary."""
    _, db = load_db()
    if not db:
        tg_reply(chat_id, "⚠️ No DBs saved yet\\. Send a panel URL first\\.")
        return

    tg_reply(chat_id, f"🔍 Checking *{escape(str(len(db)))}* DBs\\.\\.\\.")
    alive_count = 0

    for db_url in db:
        ok = check_one(db_url)
        if ok:
            alive_count += 1
        time.sleep(1.2)

    dead = len(db) - alive_count
    summary = (
        f"✅ Check complete\\!\n\n"
        f"🟢 Working: *{alive_count}*\n"
        f"🔴 Dead: *{dead}*\n"
        f"📊 Total: *{len(db)}*"
    )
    tg_reply(chat_id, summary)


def check_by_message_id(raw_id: str, chat_id: int):
    """Find DB by message_id (from /check <msg_id or link>) and recheck it."""
    match = re.search(r"(\d+)$", raw_id.strip().rstrip("/"))
    if not match:
        tg_reply(chat_id, "❌ Invalid message ID or link\\.")
        return

    target_id = int(match.group(1))
    _, db = load_db()

    found_url = None
    for db_url, entry in db.items():
        if entry.get("message_id") == target_id:
            found_url = db_url
            break

    if not found_url:
        tg_reply(chat_id, "❌ No DB found with that message ID\\.")
        return

    check_one(found_url)
    proj = re.search(r"https://([^.]+)\.firebaseio\.com", found_url)
    proj = proj.group(1) if proj else found_url
    tg_reply(chat_id, f"✅ Rechecked `{escape(proj)}`\\. Message updated\\.")


def delete_entry(raw_id: str, chat_id: int):
    """
    Delete a DB entry by message_id, t.me link, or project name.
    Removes from storage and deletes the channel message.
    """
    store_id, db = load_db()
    if not db:
        tg_reply(chat_id, "⚠️ No DBs saved yet\\.")
        return

    found_url = None

    # Try matching by message_id (number or t.me link)
    num_match = re.search(r"(\d+)$", raw_id.strip().rstrip("/"))
    if num_match:
        target_id = int(num_match.group(1))
        for db_url, entry in db.items():
            if entry.get("message_id") == target_id:
                found_url = db_url
                break

    # Try matching by project name (partial)
    if not found_url:
        for db_url in db:
            proj = re.search(r"https://([^.]+)\.firebaseio\.com", db_url)
            proj = proj.group(1) if proj else ""
            if raw_id.lower() in proj.lower():
                found_url = db_url
                break

    if not found_url:
        tg_reply(chat_id, "❌ No DB found matching that ID or name\\.")
        return

    entry = db[found_url]
    msg_id = entry.get("message_id")

    # Delete the channel message
    if msg_id:
        requests.post(f"{TG}/deleteMessage", json={
            "chat_id": CHANNEL_ID,
            "message_id": msg_id,
        })

    # Remove from db and save
    del db[found_url]
    save_db(store_id, db)

    proj = re.search(r"https://([^.]+)\.firebaseio\.com", found_url)
    proj = proj.group(1) if proj else found_url
    tg_reply(chat_id, f"🗑 Deleted `{escape(proj)}`\\.")

# ── update handler ────────────────────────────────────────────────────────────

def handle_update(update: dict):
    msg = update.get("message") or update.get("channel_post")
    if not msg:
        return

    chat_id = msg["chat"]["id"]
    text    = msg.get("text", "").strip()
    user_id = msg.get("from", {}).get("id", 0)

    # Only respond to the allowed user (if set)
    if ALLOWED_USER and user_id != ALLOWED_USER:
        return

    if not text:
        return

    # /check all
    if re.match(r"^/check\s+all$", text, re.IGNORECASE):
        check_all(chat_id)
        return

    # /check <message_id or t.me link>
    m = re.match(r"^/check\s+(\S+)$", text, re.IGNORECASE)
    if m:
        check_by_message_id(m.group(1), chat_id)
        return

    # /delete <message_id, t.me link, or project name>
    m = re.match(r"^/delete\s+(.+)$", text, re.IGNORECASE)
    if m:
        delete_entry(m.group(1).strip(), chat_id)
        return

    # /list — show all saved DBs
    if re.match(r"^/list$", text, re.IGNORECASE):
        _, db = load_db()
        if not db:
            tg_reply(chat_id, "No DBs saved yet\\.")
            return
        lines = []
        for db_url, entry in db.items():
            proj = re.search(r"https://([^.]+)\.firebaseio\.com", db_url)
            proj = proj.group(1) if proj else db_url
            mid = entry.get("message_id", "?")
            lines.append(f"`{escape(proj)}` — msg `{mid}`")
        tg_reply(chat_id, f"*Saved DBs \\({len(db)}\\):*\n\n" + "\n".join(lines))
        return

    # /help
    if re.match(r"^/(?:help|start)$", text, re.IGNORECASE):
        help_text = (
            "*Panel Checker Bot*\n\n"
            "Paste a panel URL to add it\n\n"
            "*Commands:*\n"
            "/check all — recheck all DBs\n"
            "/check `<msg_id>` — recheck one\n"
            "/delete `<msg_id or name>` — remove a DB\n"
            "/list — show all saved DBs\n"
            "/help — this message"
        )
        tg_reply(chat_id, help_text)
        return

    # One or multiple URLs — extract all http links from the message
    urls = re.findall(r'https?://\S+', text)
    if urls:
        if len(urls) == 1:
            result = add_url(urls[0], chat_id)
            tg_reply(chat_id, result)
        else:
            tg_reply(chat_id, f"📋 Found *{escape(str(len(urls)))}* URLs\\. Processing\\.\\.\\.")
            added, skipped, failed = 0, 0, 0
            for url in urls:
                result = add_url(url, chat_id)
                if result.startswith("✅"):
                    added += 1
                elif result.startswith("⚠️"):
                    skipped += 1
                else:
                    failed += 1
                time.sleep(0.5)  # avoid rate limit
            tg_reply(chat_id,
                f"Done\\!\n"
                f"✅ Added: *{added}*\n"
                f"⚠️ Skipped \\(duplicate\\): *{skipped}*\n"
                f"❌ Failed: *{failed}*"
            )
        return

# ── polling loop ──────────────────────────────────────────────────────────────

import signal
import sys

def _handle_exit(sig, frame):
    log.info("Shutting down...")
    sys.exit(0)

signal.signal(signal.SIGINT, _handle_exit)
signal.signal(signal.SIGTERM, _handle_exit)


def poll():
    offset = None
    log.info("Bot started — polling for updates...")

    while True:
        try:
            params = {"timeout": 0, "allowed_updates": ["message"]}
            if offset:
                params["offset"] = offset

            r = requests.get(f"{TG}/getUpdates", params=params, timeout=5)
            if not r.ok:
                log.warning(f"getUpdates error: {r.text}")
                time.sleep(2)
                continue

            updates = r.json().get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    handle_update(update)
                except Exception as e:
                    log.error(f"Error handling update: {e}")

            time.sleep(1)  # 1s between polls — instant Ctrl+C response

        except requests.exceptions.Timeout:
            continue
        except KeyboardInterrupt:
            log.info("Shutting down...")
            sys.exit(0)
        except Exception as e:
            log.error(f"Polling error: {e}")
            time.sleep(3)

# ── keep-alive web server ─────────────────────────────────────────────────────

from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

class UpHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/up":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # silence HTTP access logs


def start_web_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), UpHandler)
    log.info(f"Web server running on port {port} — ping /up to keep alive")
    server.serve_forever()


# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Start keep-alive web server in background thread
    t = threading.Thread(target=start_web_server, daemon=True)
    t.start()

    # Startup: verify bot can access both channels
    log.info("Checking channel access...")
    for label, cid in [("CHANNEL", CHANNEL_ID), ("STORAGE", STORAGE_ID)]:
        r = requests.get(f"{TG}/getChat", params={"chat_id": cid})
        if r.ok:
            title = r.json().get("result", {}).get("title", "?")
            log.info(f"  ✅ {label}: {title} ({cid})")
        else:
            log.error(f"  ❌ {label}: cannot access {cid} — {r.text}")

    # Try to load existing DB on startup
    store_id, data = load_db()
    if store_id:
        log.info(f"Recovered {len(data)} DB entries from storage")
    else:
        log.info("No existing data — fresh start")

    poll()
