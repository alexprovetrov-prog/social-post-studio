#!/usr/bin/env python3
"""Local social post workbench. No network calls except explicit publish."""
import argparse
import datetime as dt
import html
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import subprocess
import webbrowser
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BROWSER_URLS = {
    "vk": "https://vk.com/",
    "telegram": "https://web.telegram.org/",
    "youtube": "https://studio.youtube.com/",
    "instagram": "https://www.instagram.com/",
    "tiktok": "https://www.tiktok.com/upload",
    "facebook": "https://business.facebook.com/",
    "linkedin": "https://www.linkedin.com/feed/",
}
PLATFORMS = ("telegram", "mastodon", "vk", "youtube", "instagram", "tiktok", "facebook", "linkedin", "manual")
LIMITS = {p: 100000 for p in PLATFORMS}
LIMITS.update({"telegram": 4096, "mastodon": 500})
DB_DEFAULT = ".social-post-studio.sqlite3"

def utcnow():
    return dt.datetime.now(dt.timezone.utc)

def parse_date(value):
    if not value:
        return None
    try:
        d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Дата должна быть ISO 8601 с часовым поясом.")
    if d.tzinfo is None:
        raise ValueError("Укажите часовой пояс, например 2027-01-02T10:00:00+03:00.")
    return d.astimezone(dt.timezone.utc).isoformat()

def connect(path):
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS posts (
      id TEXT PRIMARY KEY, platform TEXT NOT NULL, destination TEXT NOT NULL,
      body TEXT NOT NULL, due TEXT, status TEXT NOT NULL, created TEXT NOT NULL,
      remote_id TEXT, error TEXT)""")
    if "media" not in {r["name"] for r in db.execute("PRAGMA table_info(posts)")}:
        db.execute("ALTER TABLE posts ADD COLUMN media TEXT")
    db.commit()
    return db

def validate(platform, destination, body):
    if platform not in PLATFORMS:
        raise ValueError("Неизвестная площадка.")
    if not body.strip():
        raise ValueError("Текст пуст.")
    if len(body) > LIMITS[platform]:
        raise ValueError("Текст превышает лимит адаптера.")
    if platform == "telegram" and not re.fullmatch(r"(@[A-Za-z0-9_]{5,}|-?\d+)", destination):
        raise ValueError("Для Telegram нужен числовой chat_id или @имя канала.")
    if platform == "mastodon":
        mastodon_origin(destination)
    if len(destination) > 200:
        raise ValueError("Слишком длинный адресат.")

def media_paths(paths):
    result = []
    for value in paths or []:
        p = Path(value).expanduser().resolve()
        if not p.is_file():
            raise ValueError("Медиафайл не найден: " + str(p))
        result.append(str(p))
    return result

def add(db, platform, destination, body, due=None, media=None):
    destination, body = destination.strip(), body.strip()
    validate(platform, destination, body)
    due = parse_date(due)
    key = uuid.uuid4().hex[:12]
    files = json.dumps(media_paths(media), ensure_ascii=False)
    with db:
        db.execute("INSERT INTO posts(id,platform,destination,body,due,status,created,media) VALUES(?,?,?,?,?,?,?,?)",
                   (key, platform, destination, body, due, "draft", utcnow().isoformat(), files))
    return key

def add_bundle(db, bundle):
    """Validate every target before atomically creating a set of local drafts."""
    if not isinstance(bundle, dict) or not isinstance(bundle.get("targets"), list) or not bundle["targets"]:
        raise ValueError("В пакете нужен непустой список targets.")
    due = parse_date(bundle.get("due"))
    rows, seen = [], set()
    for target in bundle["targets"]:
        if not isinstance(target, dict):
            raise ValueError("Некорректная цель.")
        platform = target.get("platform", "")
        destination = target.get("destination", "").strip()
        body = target.get("text", bundle.get("text", "")).strip()
        validate(platform, destination, body)
        pair = (platform, destination)
        if pair in seen:
            raise ValueError("Повтор площадки и адресата в пакете.")
        seen.add(pair)
        target_due = parse_date(target["due"]) if "due" in target else due
        paths = target.get("media", bundle.get("media", []))
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ValueError("media должен быть списком путей к файлам.")
        files = json.dumps(media_paths(paths), ensure_ascii=False)
        rows.append((uuid.uuid4().hex[:12], platform, destination, body, target_due, "draft", utcnow().isoformat(), files))
    with db:
        db.executemany("INSERT INTO posts(id,platform,destination,body,due,status,created,media) VALUES(?,?,?,?,?,?,?,?)", rows)
    return [r[0] for r in rows]

def edit(db, key, body):
    post = get(db, key)
    if post["status"] != "draft":
        raise ValueError("Редактировать можно только неотправленный черновик.")
    body = body.strip()
    validate(post["platform"], post["destination"], body)
    with db:
        n = db.execute("UPDATE posts SET body=? WHERE id=? AND status='draft'", (body, key)).rowcount
        if n != 1:
            raise ValueError("Статус изменился.")

def get(db, key):
    row = db.execute("SELECT * FROM posts WHERE id=?", (key,)).fetchone()
    if not row:
        raise ValueError("Черновик не найден.")
    return dict(row)

def due_now(post, now=None):
    return not post["due"] or dt.datetime.fromisoformat(post["due"]) <= (now or utcnow())

def export(db):
    return [dict(r) for r in db.execute("SELECT * FROM posts ORDER BY created,id")]

def mastodon_origin(raw):
    try:
        u = urllib.parse.urlsplit(raw)
        host = u.hostname or ""
        if (u.scheme != "https" or not host or u.username or u.password or u.port
            or u.path not in ("", "/") or u.query or u.fragment
            or "." not in host or host.endswith((".local", ".localhost", ".internal"))):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
            raise ValueError
        return "https://" + host.lower()
    except (ValueError, TypeError):
        raise ValueError("MASTODON_URL должен быть HTTPS-адресом вашего сервера без пути.")

def request_spec(post, env):
    platform = post["platform"]
    validate(platform, post["destination"], post["body"])
    if platform == "telegram":
        token = env.get("TELEGRAM_BOT_TOKEN", "")
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise ValueError("Не задан корректный TELEGRAM_BOT_TOKEN.")
        return ("https://api.telegram.org/bot" + token + "/sendMessage",
                {"Content-Type": "application/json"},
                {"chat_id": post["destination"], "text": post["body"], "protect_content": False})
    if platform == "mastodon":
        origin = mastodon_origin(env.get("MASTODON_URL", ""))
        if origin != mastodon_origin(post["destination"]):
            raise ValueError("Адресат Mastodon не совпадает с MASTODON_URL.")
        token = env.get("MASTODON_ACCESS_TOKEN", "")
        if not token or "\n" in token or "\r" in token:
            raise ValueError("Не задан корректный MASTODON_ACCESS_TOKEN.")
        return (origin + "/api/v1/statuses",
                {"Content-Type": "application/json", "Authorization": "Bearer " + token,
                 "Idempotency-Key": post["id"]},
                {"status": post["body"], "visibility": "public"})
    raise ValueError("Для manual доступен только экспорт.")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def transport(url, headers, data):
    req = urllib.request.Request(url, json.dumps(data).encode("utf-8"), headers, method="POST")
    opener = urllib.request.build_opener(NoRedirect)
    with opener.open(req, timeout=30) as response:
        return json.loads(response.read(1048576).decode("utf-8"))

def publish(db, key, confirmation, env=None, send=transport):
    if confirmation != "PUBLISH " + key:
        raise ValueError("Требуется точное подтверждение PUBLISH <id>.")
    post = get(db, key)
    if post["status"] != "draft":
        raise ValueError("Уже отправлялся или требует ручной сверки; повтор запрещён.")
    if not due_now(post):
        raise ValueError("Указанное время ещё не наступило.")
    if post.get("media") and json.loads(post["media"]):
        raise ValueError("API-адаптеры отправляют только текст. Для медиа используйте браузер.")
    spec = request_spec(post, os.environ if env is None else env)
    # Claim once before network; even a crash cannot trigger automatic retry.
    with db:
        count = db.execute("UPDATE posts SET status='sending' WHERE id=? AND status='draft'", (key,)).rowcount
        if count != 1:
            raise ValueError("Черновик уже обрабатывается.")
    try:
        result = send(*spec)
        if post["platform"] == "telegram":
            if not result.get("ok") or not isinstance(result.get("result"), dict):
                raise RuntimeError("invalid response")
            remote = result["result"].get("message_id")
        else:
            remote = result.get("id")
        if remote is None:
            raise RuntimeError("missing id")
    except Exception:
        # Network failure may occur after remote acceptance. Never retry blindly.
        with db:
            db.execute("UPDATE posts SET status='unknown',error=? WHERE id=?",
                       ("Не подтверждено. Проверьте площадку вручную; повтор заблокирован.", key))
        raise ValueError("Результат неизвестен. Проверьте площадку вручную; повтор заблокирован.") from None
    with db:
        db.execute("UPDATE posts SET status='published',remote_id=?,error=NULL WHERE id=?",
                   (str(remote), key))
    return str(remote)

def assist(db, key, copy=False, open_browser=False, clipboard=None, opener=None):
    post = get(db, key)
    if post["status"] != "draft":
        raise ValueError("Браузер доступен только для неотправленного черновика.")
    url = BROWSER_URLS.get(post["platform"])
    if not url:
        raise ValueError("Для этой площадки нет готовой ссылки. Откройте её вручную.")
    files = json.loads(post.get("media") or "[]")
    media_paths(files)  # Fail before opening if an attachment disappeared.
    if copy:
        if clipboard is None:
            def clipboard(text):
                try:
                    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=5)
                except (OSError, subprocess.SubprocessError):
                    raise ValueError("Буфер обмена macOS недоступен; скопируйте текст из show.") from None
        clipboard(post["body"])
    if open_browser:
        if not (opener or webbrowser.open)(url):
            raise ValueError("Не удалось открыть браузер. Откройте ссылку вручную.")
    return {"url": url, "text": post["body"], "media": files, "destination": post["destination"]}

def mark_manual(db, key, confirmation, url=None):
    if confirmation != "MARK " + key:
        raise ValueError("Введите точную фразу MARK <id> после фактической публикации.")
    if url:
        u = urllib.parse.urlsplit(url)
        if u.scheme != "https" or not u.hostname or u.username or u.password:
            raise ValueError("Ссылка должна быть HTTPS без учётных данных.")
    post = get(db, key)
    if post["status"] != "draft":
        raise ValueError("Отметить можно только черновик.")
    with db:
        n = db.execute("UPDATE posts SET status='manual_published',remote_id=? WHERE id=? AND status='draft'",
                       (url, key)).rowcount
        if n != 1: raise ValueError("Статус изменился.")

PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Social Post Studio</title><style>
body{font:16px/1.5 system-ui,sans-serif;max-width:850px;margin:2em auto;padding:0 1em;color:#18342e;background:#f7f8f4}
section,article{padding:1em;background:white;border:1px solid #d5ded6;border-radius:12px;margin:1em 0}
label{display:block;margin:.6em 0}input,textarea,select,button{font:inherit;padding:.5em;border:1px solid #a8b6ad;border-radius:6px;max-width:100%%;box-sizing:border-box}
textarea,input{width:100%%}button{background:#185947;color:white;cursor:pointer}small{color:#53655b}pre{white-space:pre-wrap;overflow-wrap:anywhere}
</style><h1>Social Post Studio</h1><p>Локальная очередь. Панель создаёт только черновики; отправка отдельно через CLI.</p>
%s
<section><h2>Новый черновик</h2><form method="post" action="/draft">
<input type="hidden" name="csrf" value="%s">
<label>Площадка <select name="platform">%s</select></label>
<label>Адресат (Telegram: @канал или chat_id; Mastodon: https://сервер)<input name="destination"></label>
<label>Текст<textarea name="body" rows="6" required></textarea></label>
<label>Не раньше (ISO 8601 с часовым поясом; необязательно)<input name="due" placeholder="2027-01-02T10:00:00+03:00"></label>
<button>Сохранить черновик</button></form></section><h2>Очередь</h2>%s</html>"""

def render_page(posts, csrf):
    articles = "".join("<article><strong>" + html.escape(p["id"] + " · " + p["platform"] + " · " + p["status"]) +
                       "</strong><p>" + html.escape(p["destination"]) + "</p><pre>" +
                       html.escape(p["body"]) + "</pre></article>" for p in posts)
    options = "".join("<option>" + html.escape(p) + "</option>" for p in PLATFORMS)
    return PAGE % ("", csrf, options, articles or "<p>Пока пусто.</p>")

def serve(db, port):
    csrf = secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def trusted(self):
            return self.headers.get("Host") in ("127.0.0.1:" + str(port), "localhost:" + str(port))
        def do_GET(self):
            if not self.trusted():
                self.send_error(403); return
            if self.path != "/":
                self.send_error(404); return
            body = render_page(export(db), csrf).encode("utf-8")
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)
        def do_POST(self):
            if not self.trusted() or self.path != "/draft":
                self.send_error(403); return
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= 500000: raise ValueError()
                data = urllib.parse.parse_qs(self.rfile.read(n).decode(), keep_blank_values=True)
                one = lambda k: data.get(k, [""])[0]
                if not secrets.compare_digest(one("csrf"), csrf):
                    self.send_error(403); return
                add(db, one("platform"), one("destination"), one("body"), one("due"))
            except (ValueError, UnicodeError):
                self.send_error(400, "Invalid draft"); return
            self.send_response(303); self.send_header("Location", "/"); self.end_headers()
    server = HTTPServer(("127.0.0.1", port), Handler)
    print("Панель: http://127.0.0.1:%s/ (Ctrl+C для остановки)" % port, flush=True)
    try: server.serve_forever()
    finally: server.server_close()

def main(argv=None):
    parser = argparse.ArgumentParser(description="Локальная очередь публикаций")
    parser.add_argument("--db", default=DB_DEFAULT)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("add")
    p.add_argument("platform", choices=PLATFORMS); p.add_argument("--destination", default="")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--text"); group.add_argument("--file")
    p.add_argument("--due")
    p.add_argument("--media", action="append", default=[], help="Локальный файл, можно повторять")
    p = sub.add_parser("assist"); p.add_argument("id")
    p.add_argument("--copy", action="store_true"); p.add_argument("--open", action="store_true")
    p = sub.add_parser("mark-published"); p.add_argument("id")
    p.add_argument("--confirm"); p.add_argument("--url")
    p = sub.add_parser("bundle"); p.add_argument("--file", required=True)
    p = sub.add_parser("edit"); p.add_argument("id")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--text"); g.add_argument("--file")
    sub.add_parser("list")
    p = sub.add_parser("show"); p.add_argument("id")
    p = sub.add_parser("export"); p.add_argument("--output", required=True)
    p = sub.add_parser("publish"); p.add_argument("id"); p.add_argument("--confirm")
    p = sub.add_parser("serve"); p.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    db = connect(args.db)
    try:
        if args.command == "add":
            body = Path(args.file).read_text(encoding="utf-8") if args.file else args.text
            print(add(db, args.platform, args.destination, body, args.due, args.media))
        elif args.command == "assist":
            result = assist(db, args.id, args.copy, args.open)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            print("Войдите в нужный аккаунт, вставьте текст, прикрепите медиа и опубликуйте вручную.")
        elif args.command == "mark-published":
            confirmation = args.confirm
            if confirmation is None:
                if not sys.stdin.isatty(): raise ValueError("Нужно подтверждение MARK <id>.")
                confirmation = input("Если уже опубликовали вручную, введите MARK " + args.id + ": ")
            mark_manual(db, args.id, confirmation, args.url)
            print("Отмечено со слов пользователя; площадка автоматически не проверялась.")
        elif args.command == "bundle":
            data = json.loads(Path(args.file).read_text(encoding="utf-8"))
            print("\n".join(add_bundle(db, data)))
        elif args.command == "edit":
            body = Path(args.file).read_text(encoding="utf-8") if args.file else args.text
            edit(db, args.id, body)
            print("Черновик обновлён.")
        elif args.command == "list":
            for row in export(db):
                print(row["id"], row["platform"], row["status"], row["due"] or "-", row["destination"])
        elif args.command == "show":
            print(json.dumps(get(db, args.id), ensure_ascii=False, indent=2))
        elif args.command == "export":
            # Export excludes environment credentials; may contain private draft text.
            Path(args.output).write_text(json.dumps(export(db), ensure_ascii=False, indent=2), encoding="utf-8")
            print("Экспорт сохранён.")
        elif args.command == "serve":
            serve(db, args.port)
        elif args.command == "publish":
            row = get(db, args.id)
            print(json.dumps(row, ensure_ascii=False, indent=2))
            print("Отправка в указанную публичную площадку. Проверьте текст и адресат.")
            confirmation = args.confirm
            if confirmation is None:
                if not sys.stdin.isatty(): raise ValueError("Нужно интерактивное подтверждение или --confirm.")
                confirmation = input("Введите PUBLISH " + args.id + ": ")
            print("Подтверждён ID площадки:", publish(db, args.id, confirmation))
    except (ValueError, OSError, sqlite3.Error) as e:
        print("Ошибка:", str(e), file=sys.stderr); return 1
    finally:
        db.close()
    return 0

if __name__ == "__main__":
    sys.exit(main())
