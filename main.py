#!/usr/bin/env python3
"""Сейф Кирилла (@kirill_keys_bot) — личное хранилище токенов и ключей."""

import copy
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("safe")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
API = "https://api.telegram.org/bot" + BOT_TOKEN
SB_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_KEY", "")
BUCKET = "kirill-safe"
VAULT_PATH = "vault.json"
PORT = int(os.environ.get("PORT", "8080"))
TEST_MODE = os.environ.get("TEST_MODE") == "1"

_lock = threading.Lock()
_vault = None  # кэш в памяти: сейф — источник данных, Supabase — персистентность


# ---------- Supabase Storage ----------

def vault_fetch():
    req = urllib.request.Request(
        f"{SB_URL}/storage/v1/object/{BUCKET}/{VAULT_PATH}",
        headers={"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"owner": None, "items": {}}
        raise


def vault_persist():
    data = json.dumps(_vault, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{SB_URL}/storage/v1/object/{BUCKET}/{VAULT_PATH}",
        data=data,
        method="POST",
        headers={
            "apikey": SB_KEY,
            "Authorization": "Bearer " + SB_KEY,
            "Content-Type": "application/json",
            "x-upsert": "true",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def vault_init():
    """Загрузить сейф из Supabase в память (с повторами при сетевой ошибке)."""
    global _vault
    while True:
        try:
            _vault = vault_fetch()
            log.info("vault loaded (owner=%s, items=%d)",
                     _vault.get("owner"), len(_vault.get("items", {})))
            return
        except Exception as exc:  # noqa: BLE001
            log.error("vault load failed: %s", exc)
            time.sleep(3)


# ---------- Telegram ----------

def tg_api(method, payload):
    req = urllib.request.Request(
        f"{API}/{method}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send(chat_id, text):
    if TEST_MODE:
        log.info("TEST reply -> %s: %s", chat_id, text)
        return
    try:
        tg_api("sendMessage", {"chat_id": chat_id, "text": text})
    except Exception as exc:  # noqa: BLE001
        log.warning("sendMessage failed: %s", exc)


HELP = (
    "🔐 Сейф Кирилла\n\n"
    "/save <имя> <значение> — сохранить\n"
    "/get <имя> — достать\n"
    "/list — список всех имён\n"
    "/del <имя> — удалить\n"
    "/reload — обновить из хранилища\n"
    "/help — эта подсказка\n\n"
    "Сейф работает только для владельца."
)


def handle_message(msg):
    global _vault
    text = (msg.get("text") or "").strip()
    if not text:
        return
    chat_id = msg["chat"]["id"]
    user_id = (msg.get("from") or {}).get("id")
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1] if len(parts) > 1 else ""
    rest = text.split(None, 1)[1].strip() if len(parts) > 1 else ""

    with _lock:
        if _vault is None:
            vault_init()
        owner = _vault.get("owner")

        # Первый /start закрепляет владельца (обычно — первый, кто запустит бота)
        if cmd == "/start":
            if owner is None:
                _vault["owner"] = user_id
                vault_persist()
                send(chat_id, "🔐 Сейф открыт!\n\n" + HELP)
            else:
                send(chat_id, HELP)
            return

        if cmd == "/help":
            send(chat_id, HELP)
            return

        # /reload доступен всем: им ассистент «будит» бота после правок извне
        if cmd == "/reload":
            vault_init()
            send(chat_id, f"🔄 Обновлено: {len(_vault.get('items', {}))} записей")
            return

        if owner != user_id:
            send(chat_id, "🔒 Сейф закрыт. Он принадлежит владельцу.")
            return

        items = _vault.setdefault("items", {})

        if cmd == "/save":
            if not rest or " " not in rest:
                send(chat_id, "Формат: /save имя значение")
                return
            key, value = rest.split(None, 1)
            items[key] = {
                "value": value,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            vault_persist()
            send(chat_id, f"✅ Сохранено: {key}")

        elif cmd == "/get":
            if not arg:
                send(chat_id, "Формат: /get имя")
                return
            item = items.get(arg)
            if not item:
                send(chat_id, f"❌ Не найдено: {arg}")
                return
            send(chat_id, f"🔑 {arg}\n\n{item['value']}")

        elif cmd == "/list":
            if not items:
                send(chat_id, "📭 Пусто. Добавьте: /save имя значение")
                return
            lines = "\n".join(
                f"• {k} — {v.get('updated_at', '')}" for k, v in sorted(items.items())
            )
            send(chat_id, f"📦 Сейф ({len(items)}):\n\n{lines}")

        elif cmd == "/del":
            if not arg:
                send(chat_id, "Формат: /del имя")
                return
            if arg in items:
                del items[arg]
                vault_persist()
                send(chat_id, f"🗑 Удалено: {arg}")
            else:
                send(chat_id, f"❌ Не найдено: {arg}")
        else:
            send(chat_id, "Неизвестная команда. /help — список команд.")


# ---------- Long polling ----------

def poll_updates():
    offset = 0
    while True:
        try:
            data = tg_api(
                "getUpdates",
                {"offset": offset, "timeout": 50, "allowed_updates": ["message"]},
            )
        except Exception as exc:  # noqa: BLE001
            log.error("getUpdates error: %s", exc)
            time.sleep(5)
            continue
        for upd in data.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message")
            if not msg:
                continue
            try:
                handle_message(msg)
            except Exception:
                log.exception("handle failed")


# ---------- Health endpoint (для Render / cron ping) ----------

class _Health(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path in ("/", "/health"):
            body = json.dumps({"ok": True, "bot": "kirill_keys_bot"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):  # noqa: D102
        pass


# ---------- Самопроверка (TEST_MODE=1): команды без Telegram ----------

def self_test():
    vault_init()
    snapshot = copy.deepcopy(_vault)
    owner = snapshot.get("owner") or 7770001
    stranger = 7770002
    chat = 111111
    handle_message({"chat": {"id": chat}, "from": {"id": owner}, "text": "/start"})
    handle_message({"chat": {"id": chat}, "from": {"id": owner}, "text": "/save demo ABC def"})
    handle_message({"chat": {"id": chat}, "from": {"id": owner}, "text": "/get demo"})
    handle_message({"chat": {"id": chat}, "from": {"id": owner}, "text": "/list"})
    handle_message({"chat": {"id": chat}, "from": {"id": stranger}, "text": "/list"})
    handle_message({"chat": {"id": chat}, "from": {"id": owner}, "text": "/del demo"})
    handle_message({"chat": {"id": chat}, "from": {"id": owner}, "text": "/list"})
    with _lock:
        _vault.clear()
        _vault.update(snapshot)
        vault_persist()
    log.info("self-test done, vault restored (owner=%s)", snapshot.get("owner"))


def main():
    if not BOT_TOKEN or not SB_URL or not SB_KEY:
        raise SystemExit("BOT_TOKEN / SUPABASE_URL / SUPABASE_KEY are required")
    vault_init()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), _Health)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log.info("health endpoint on :%s", PORT)
    if TEST_MODE:
        self_test()
        return
    poll_updates()


if __name__ == "__main__":
    main()
