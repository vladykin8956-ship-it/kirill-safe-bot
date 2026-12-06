#!/usr/bin/env python3
"""Сейф Кирилла (@kirill_keys_bot) — хранилище: текст, ключи, фото, видео, файлы."""

import copy
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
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

# Лимит Bot API на скачивание файла; больше — храним только ссылку (file_id)
TG_MAX_DOWNLOAD = 20 * 1024 * 1024

_lock = threading.Lock()
_vault = None          # кэш в памяти: сейф — источник данных, Supabase — персистентность
_pending = {}          # user_id -> ключ: ждём медиа/текст после /save имя

ICONS = {
    "text": "📝", "photo": "🖼", "video": "🎬", "document": "📄",
    "audio": "🎵", "voice": "🎙", "video_note": "⭕",
}
SEND_MAP = {
    "photo": ("sendPhoto", "photo"),
    "video": ("sendVideo", "video"),
    "document": ("sendDocument", "document"),
    "audio": ("sendAudio", "audio"),
    "voice": ("sendVoice", "voice"),
    "video_note": ("sendVideoNote", "video_note"),
}


def fmt_size(n):
    if not n:
        return "?"
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} МБ"
    return f"{max(1, n // 1024)} КБ"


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


def storage_upload(path, data, mime):
    req = urllib.request.Request(
        f"{SB_URL}/storage/v1/object/{BUCKET}/{path}",
        data=data,
        method="POST",
        headers={
            "apikey": SB_KEY,
            "Authorization": "Bearer " + SB_KEY,
            "Content-Type": mime or "application/octet-stream",
            "x-upsert": "true",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        resp.read()


def storage_download(path):
    req = urllib.request.Request(
        f"{SB_URL}/storage/v1/object/{BUCKET}/{path}",
        headers={"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def storage_delete(path):
    req = urllib.request.Request(
        f"{SB_URL}/storage/v1/object/{BUCKET}/{path}",
        method="DELETE",
        headers={"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001
        log.warning("storage delete failed: %s", exc)


def vault_init():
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

def tg_api(method, payload, timeout=60):
    req = urllib.request.Request(
        f"{API}/{method}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send(chat_id, text):
    if TEST_MODE:
        log.info("TEST reply -> %s: %s", chat_id, text)
        return
    try:
        tg_api("sendMessage", {"chat_id": chat_id, "text": text})
    except Exception as exc:  # noqa: BLE001
        log.warning("sendMessage failed: %s", exc)


def send_file_multipart(chat_id, method, field, filename, content, mime, caption=None):
    if TEST_MODE:
        log.info("TEST file -> %s: %s %s (%s)", chat_id, method, filename, fmt_size(len(content)))
        return
    boundary = uuid.uuid4().hex
    parts = []

    def add_field(name, value):
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
             f"{value}\r\n").encode()
        )

    add_field("chat_id", str(chat_id))
    if caption:
        add_field("caption", caption)
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
         f"filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n").encode()
        + content + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"{API}/{method}",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "send failed"))


def tg_get_file(file_id):
    data = tg_api("getFile", {"file_id": file_id})
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "getFile failed"))
    return data["result"]["file_path"]


def tg_download(file_path):
    req = urllib.request.Request(
        f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return resp.read()


HELP = (
    "🔐 Сейф Кирилла — текст, ключи, фото, видео, файлы\n\n"
    "/save <имя> <текст> — сохранить текст\n"
    "/save <имя> — сохранить медиа: пришлите фото/видео/файл\n"
    "  (или сразу отправьте медиа с подписью /save имя)\n"
    "/get <имя> — достать\n"
    "/list — список всех записей\n"
    "/del <имя> — удалить\n"
    "/reload — обновить из хранилища\n"
    "/help — эта подсказка\n\n"
    "Лимит полной копии файла: 20 МБ. Больше — сохраняется ссылка.\n"
    "Сейф работает только для владельца."
)


def extract_media(msg):
    if msg.get("photo"):
        p = msg["photo"][-1]
        return {"type": "photo", "file_id": p["file_id"], "unique": p["file_unique_id"],
                "size": p.get("file_size") or 0, "mime": "image/jpeg",
                "filename": f"{p['file_unique_id']}.jpg"}
    if msg.get("video"):
        v = msg["video"]
        return {"type": "video", "file_id": v["file_id"], "unique": v["file_unique_id"],
                "size": v.get("file_size") or 0, "mime": v.get("mime_type") or "video/mp4",
                "filename": v.get("file_name") or f"{v['file_unique_id']}.mp4"}
    if msg.get("document"):
        d = msg["document"]
        return {"type": "document", "file_id": d["file_id"], "unique": d["file_unique_id"],
                "size": d.get("file_size") or 0,
                "mime": d.get("mime_type") or "application/octet-stream",
                "filename": d.get("file_name") or f"{d['file_unique_id']}.bin"}
    if msg.get("audio"):
        a = msg["audio"]
        return {"type": "audio", "file_id": a["file_id"], "unique": a["file_unique_id"],
                "size": a.get("file_size") or 0, "mime": a.get("mime_type") or "audio/mpeg",
                "filename": a.get("file_name") or f"{a['file_unique_id']}.mp3"}
    if msg.get("voice"):
        v = msg["voice"]
        return {"type": "voice", "file_id": v["file_id"], "unique": v["file_unique_id"],
                "size": v.get("file_size") or 0, "mime": "audio/ogg",
                "filename": f"{v['file_unique_id']}.oga"}
    if msg.get("video_note"):
        v = msg["video_note"]
        return {"type": "video_note", "file_id": v["file_id"], "unique": v["file_unique_id"],
                "size": v.get("file_size") or 0, "mime": "video/mp4",
                "filename": f"{v['file_unique_id']}.mp4"}
    return None


def save_media_locked(key, msg, media, description=""):
    """Сохранить медиа под key. Полная копия в Supabase, иначе ссылка на Telegram."""
    m = media
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    item = {"type": m["type"], "file_id": m["file_id"], "size": m["size"],
            "mime": m["mime"], "filename": m["filename"], "updated_at": now}
    if description:
        item["caption"] = description
    try:
        file_path = tg_get_file(m["file_id"])
        data = tg_download(file_path)
        if len(data) > TG_MAX_DOWNLOAD:
            raise RuntimeError("file too big")
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", m["unique"])[:80]
        ext = os.path.splitext(m["filename"])[1] or ""
        path = f"media/{safe}{ext}"
        storage_upload(path, data, m["mime"])
        item.update({"mode": "store", "path": path, "size": len(data)})
        _vault.setdefault("items", {})[key] = item
        vault_persist()
        icon = ICONS.get(m["type"], "📎")
        return (f"✅ Сохранено: {key} ({icon} {fmt_size(len(data))})\n"
                f"Полная копия в хранилище.")
    except Exception as exc:  # noqa: BLE001
        log.warning("media store failed (%s), fallback to ref", exc)
        item.update({"mode": "ref"})
        _vault.setdefault("items", {})[key] = item
        vault_persist()
        icon = ICONS.get(m["type"], "📎")
        return (f"⚠️ Сохранена ссылка: {key} ({icon} {fmt_size(m['size'])})\n"
                f"Полная копия не поместилась — пересылка из кэша Telegram.")


def send_stored(chat_id, key, item):
    t = item.get("type", "text")
    if t == "text":
        send(chat_id, item.get("value", ""))
        return
    method, field = SEND_MAP.get(t, ("sendDocument", "document"))
    caption = item.get("caption")
    if item.get("mode") == "store" and item.get("path"):
        data = storage_download(item["path"])
        send_file_multipart(chat_id, method, field,
                            item.get("filename") or key, data,
                            item.get("mime") or "application/octet-stream", caption)
    else:
        if TEST_MODE:
            log.info("TEST ref-file -> %s: %s %s", chat_id, method, item.get("file_id"))
            return
        payload = {"chat_id": chat_id, field: item["file_id"]}
        if caption:
            payload["caption"] = caption
        data = tg_api(method, payload, timeout=300)
        if not data.get("ok"):
            raise RuntimeError(data.get("description", "send failed"))


def handle_message(msg):
    global _vault
    text = (msg.get("text") or "").strip()
    caption = (msg.get("caption") or "").strip()
    media = extract_media(msg)

    # Медиа с подписью-командой (/save ключ ...) — это команда
    if media and caption.startswith("/"):
        text = caption

    chat_id = msg["chat"]["id"]
    user_id = (msg.get("from") or {}).get("id")

    # ----- не-команда: медиа или длинный текст (через /save имя) -----
    if not text.startswith("/"):
        with _lock:
            if _vault is None:
                vault_init()
            if _vault.get("owner") != user_id:
                send(chat_id, "🔒 Сейф закрыт. Он принадлежит владельцу.")
                return
            key = _pending.pop(user_id, None)
            if key is None:
                hint = ("Пришлите медиа с подписью /save имя — или сначала "
                        "/save имя, затем сам файл/текст.")
                if media:
                    send(chat_id, "🖼 " + hint)
                elif text:
                    send(chat_id, "📝 " + hint)
                else:
                    send(chat_id, hint)
                return
            if media:
                reply = save_media_locked(key, msg, media, description=caption or text)
            else:
                _vault.setdefault("items", {})[key] = {
                    "type": "text", "value": text,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                vault_persist()
                reply = f"✅ Сохранено: {key} (📝 текст, {len(text)} симв.)"
            send(chat_id, reply)
        return

    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1] if len(parts) > 1 else ""
    # значение = всё после «/save имя» (только если есть 3+ слов)
    rest = text.split(None, 2)[2].strip() if len(parts) >= 3 else ""

    with _lock:
        if _vault is None:
            vault_init()
        owner = _vault.get("owner")

        # Первый /start закрепляет владельца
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
            if not arg:
                send(chat_id, "Формат: /save имя значение\n"
                              "Или: /save имя → пришлите файл/фото/видео")
                return
            if media:
                # /save ключ с приложенным медиа
                send(chat_id, save_media_locked(arg, msg, media, description=rest))
                return
            if rest:
                items[arg] = {"type": "text", "value": rest,
                              "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
                vault_persist()
                send(chat_id, f"✅ Сохранено: {arg} (📝 текст)")
                return
            # /save имя — ждём следующее сообщение (медиа или текст)
            _pending[user_id] = arg
            send(chat_id, f"⏳ Жду контент для «{arg}» — пришлите фото, видео, "
                          f"файл или отправьте текст.")
            return

        if cmd == "/get":
            if not arg:
                send(chat_id, "Формат: /get имя")
                return
            item = items.get(arg)
            if not item:
                send(chat_id, f"❌ Не найдено: {arg}")
                return
            try:
                send_stored(chat_id, arg, item)
            except Exception as exc:  # noqa: BLE001
                log.exception("get failed")
                send(chat_id, f"❌ Не удалось отправить: {exc}")
            return

        if cmd == "/list":
            if not items:
                send(chat_id, "📭 Пусто. Добавьте: /save имя значение")
                return
            lines = []
            for k, v in sorted(items.items()):
                t = v.get("type", "text")
                icon = ICONS.get(t, "📎")
                if t == "text":
                    meta = f"текст, {len(v.get('value', ''))} симв."
                elif v.get("mode") == "store":
                    meta = f"{fmt_size(v.get('size'))} в хранилище"
                else:
                    meta = f"{fmt_size(v.get('size'))} ↗ в Telegram"
                lines.append(f"• {k} — {icon} {meta}")
            send(chat_id, f"📦 Сейф ({len(items)}):\n\n" + "\n".join(lines))
            return

        if cmd == "/del":
            if not arg:
                send(chat_id, "Формат: /del имя")
                return
            item = items.pop(arg, None)
            if item is None:
                send(chat_id, f"❌ Не найдено: {arg}")
                return
            if item.get("mode") == "store" and item.get("path"):
                storage_delete(item["path"])
            vault_persist()
            send(chat_id, f"🗑 Удалено: {arg}")
            return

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


# ---------- Самопроверка (TEST_MODE=1) ----------

def self_test():
    vault_init()
    snapshot = copy.deepcopy(_vault)
    owner = snapshot.get("owner") or 7770001
    stranger = 7770002
    chat = 111111

    def m(uid, t):
        return {"chat": {"id": chat}, "from": {"id": uid}, "text": t}

    handle_message(m(owner, "/start"))
    handle_message(m(owner, "/save demo ABC def"))
    handle_message(m(owner, "/get demo"))
    handle_message(m(owner, "/list"))
    handle_message(m(stranger, "/list"))
    # поток «/save имя → текст»
    handle_message(m(owner, "/save later"))
    handle_message(m(owner, "текст через отложенное сохранение"))
    handle_message(m(owner, "/get later"))
    handle_message(m(owner, "/list"))
    handle_message(m(owner, "/del demo"))
    handle_message(m(owner, "/del later"))
    handle_message(m(owner, "/list"))
    # чужой без ключа
    handle_message(m(stranger, "привет"))

    with _lock:
        _vault.clear()
        _vault.update(snapshot)
        _pending.clear()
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
