import os, sys, time, hmac, hashlib, base64, secrets, sqlite3, asyncio, json, re, subprocess, shutil
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
os.chdir(os.path.dirname(os.path.abspath(__file__)))   # <- чинит "Directory 'webapp' does not exist" и пустую базу при запуске из другой папки
import httpx, uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Depends, HTTPException, Request, Response, Header, UploadFile, File
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional

load_dotenv()
LOGIN = os.getenv("ADMIN_LOGIN", "cottage_push")
PASSWORD = os.getenv("ADMIN_PASSWORD", "5071")
TG = os.getenv("TG_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
OLLAMA = os.getenv("OLLAMA_URL", "http://localhost:11434")
WORKER_KEY = os.getenv("WORKER_KEY", "")
# Ключ воркера уходит в HTTP-заголовок (только latin-1), поэтому сравниваем хэш:
# так работают и русские буквы в .env, и любые спецсимволы
if WORKER_KEY: WORKER_KEY = hashlib.sha256(WORKER_KEY.encode("utf-8")).hexdigest()
DB, MEDIA_DIR = "bot.db", "bot_media"
os.makedirs(MEDIA_DIR, exist_ok=True); os.makedirs("webapp", exist_ok=True)
if not os.path.exists("secret.key"):
    open("secret.key", "w").write(secrets.token_hex(32))
SECRET = open("secret.key").read().strip().encode()

@asynccontextmanager
async def lifespan(_app):
    init()
    asyncio.create_task(tg_loop()); asyncio.create_task(tg_setup())
    yield

app = FastAPI(lifespan=lifespan)
app.mount("/webapp", StaticFiles(directory="webapp", html=True), name="webapp")
fails, procs = {}, {}
worker_status = {"avito": False, "cian": False, "whatsapp": False, "max": False}
NOTIFY_ONLY = ("avito", "cian")
BOOK = re.compile(r"брон|заброн|заезд|заселен|предоплат|свободн|снять|сним|хотим|приед|нужн|можно|даты|гост", re.I)

def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def init():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY, kind TEXT, title TEXT, ts TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS chat_messages(id INTEGER PRIMARY KEY, chat_id INTEGER, role TEXT, content TEXT, ts TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS knowledge(id INTEGER PRIMARY KEY, content TEXT, ts TEXT DEFAULT CURRENT_TIMESTAMP, active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS dialogs(id INTEGER PRIMARY KEY, platform TEXT, ext_id TEXT, name TEXT, unread INTEGER DEFAULT 0, ts TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(platform, ext_id));
    CREATE TABLE IF NOT EXISTS dmsgs(id INTEGER PRIMARY KEY, dialog_id INTEGER, role TEXT, text TEXT, sent INTEGER DEFAULT 1, ts TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS status_queue(id INTEGER PRIMARY KEY, platform TEXT, text TEXT, files TEXT, processed INTEGER DEFAULT 0, ts TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, dialog_id INTEGER, name TEXT, check_in TEXT, check_out TEXT, amount INTEGER DEFAULT 0, status TEXT DEFAULT 'active', ts TEXT DEFAULT CURRENT_TIMESTAMP);
    """)
    c.execute("PRAGMA journal_mode=WAL")
    for q in ("ALTER TABLE knowledge ADD COLUMN active INTEGER DEFAULT 1", "ALTER TABLE dialogs ADD COLUMN paused INTEGER DEFAULT 0",
              "ALTER TABLE dialogs ADD COLUMN booking INTEGER DEFAULT 0"):
        try: c.execute(q)
        except sqlite3.OperationalError: pass
    for k, v in {"prompt": "Ты — вежливый ассистент по аренде коттеджа.", "keywords": "", "notify": "1", "admin_chat": "",
                 "night_on": "1", "night_start": "23", "night_end": "8", "auto_whatsapp": "1", "auto_max": "1", "night_cnt": "0",
                 "templates": "Здравствуйте! Сейчас уточню.\nНазовите, пожалуйста, даты и количество гостей.\nКоттедж на эти даты свободен.\nСпасибо! Ждём вас."}.items():
        c.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
    c.commit(); c.close()

def gs(k):
    c = db(); r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone(); c.close()
    return r["value"] if r else ""
def ss(k, v):
    c = db(); c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, v)); c.commit(); c.close()

# ---------- авторизация (заголовок ИЛИ cookie — cookie нужна для загрузки файлов) ----------
def make_token():
    ts = str(int(time.time()))
    return base64.urlsafe_b64encode(f"{ts}.{hmac.new(SECRET, ts.encode(), hashlib.sha256).hexdigest()}".encode()).decode()

def auth(request: Request, authorization: str = Header(default="")):
    tok = authorization.replace("Bearer ", "") or request.cookies.get("token", "")
    try:
        ts, sig = base64.urlsafe_b64decode(tok.encode()).decode().split(".")
        if hmac.compare_digest(sig, hmac.new(SECRET, ts.encode(), hashlib.sha256).hexdigest()) and time.time() - int(ts) < 60 * 86400:
            return True
    except Exception: pass
    raise HTTPException(401, "unauthorized")

def worker_auth(request: Request, x_worker_key: str = Header(default="")):
    # Если WORKER_KEY не задан в .env, пускаем только локальные запросы (раньше воркеры молча получали 401)
    if WORKER_KEY:
        if not hmac.compare_digest(x_worker_key, WORKER_KEY): raise HTTPException(401, "bad worker key")
    elif request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(401, "bad worker key")

def is_night():
    if gs("night_on") != "1": return False
    try: a, b = int(gs("night_start")), int(gs("night_end"))
    except ValueError: a, b = 23, 8
    h = datetime.now().hour
    return (h >= a or h < b) if a > b else (a <= h < b)

# ---------- ИИ ----------
async def ai(messages, client=True):
    c = db(); kn = [r["content"] for r in c.execute("SELECT content FROM knowledge WHERE active=1")]; c.close()
    kb = "\n".join("- " + k for k in kn) or "(пусто)"
    if client:
        system = (f"{gs('prompt')}\n\nПРАВИЛА:\n- Отвечай ТОЛЬКО по базе знаний ниже. Не выдумывай цены, даты, адреса, условия.\n"
                  "- Если в базе нет ответа — напиши ровно одно слово: НЕТ_ДАННЫХ\n- 1–3 коротких предложения, вежливо, на «вы».\n"
                  f"- Если клиент здоровается — поприветствуй и спроси, чем помочь.\n\nБАЗА ЗНАНИЙ:\n{kb}")
    else:
        system = (f"{gs('prompt')}\n\nТы говоришь с владельцем коттеджа. Отвечай кратко.\n\n"
                  f"ЖИВОЙ СТАТУС ПАНЕЛИ (используй эти данные, если спрашивают про роботов, брони или деньги):\n{status_text()}\n\n"
                  f"БАЗА ЗНАНИЙ:\n{kb}")
    try:
        async with httpx.AsyncClient(timeout=180) as h:
            r = await h.post(f"{OLLAMA}/api/chat", json={"model": os.getenv("OLLAMA_MODEL"), "stream": False, "keep_alive": -1,
                "options": {"temperature": 0.2}, "messages": [{"role": "system", "content": system}] + messages})
            return r.json()["message"]["content"].strip()
    except Exception as e:
        print("AI error:", e); return None

def train_handle(text):
    """Обучение: понял / забудь / вопрос. Возвращает (ответ, нужен_ли_ИИ)."""
    t = text.strip(); c = db()
    if re.match(r"^\s*(не слушай|забудь|игнорируй|отмени|удали)", t, re.I):
        rows = c.execute("SELECT id, content FROM knowledge WHERE active=1 ORDER BY id DESC").fetchall()
        if re.search(r"\bвс[её]\b", t, re.I):
            c.execute("UPDATE knowledge SET active=0"); c.commit(); c.close(); return "Хорошо, забыл всё.", False
        stem = lambda x: {w[:3] for w in re.findall(r"\w{4,}", x.lower())}
        words = stem(t) - stem("слушай забудь игнорируй отмени удали этот это")
        if not rows: c.close(); return "Нечего забывать — база пуста.", False
        if words:
            scored = [(len(words & stem(r["content"])), r) for r in rows]; sc, best = max(scored, key=lambda x: x[0])
            if sc == 0: c.close(); return "Не нашёл такой факт в базе. Скажите точнее, что забыть.", False
        else: best = rows[0]
        c.execute("UPDATE knowledge SET active=0 WHERE id=?", (best["id"],)); c.commit(); c.close()
        return f"Хорошо, больше не учитываю: «{best['content'][:80]}»", False
    if t.endswith("?"): c.close(); return "", True
    c.execute("INSERT INTO knowledge(content) VALUES(?)", (t,)); c.commit(); c.close()
    return "Да, понял. Запомнил.", False

# ---------- Telegram ----------
async def tg_send(chat_id, text, silent=False, markup=None):
    if not TG: return None
    body = {"chat_id": chat_id, "text": text[:4000], "disable_notification": silent}
    if markup: body["reply_markup"] = markup
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=20) as h:
                r = await h.post(f"https://api.telegram.org/bot{TG}/sendMessage", json=body)
                j = r.json()
                if j.get("ok"): return j
                print("tg_send:", j)
                if j.get("error_code") in (400, 403): return j   # blocked/chat not found — повтор не поможет
        except Exception as e:
            print("tg_send:", e)
        await asyncio.sleep(2)
    return None

async def notify(text):
    if gs("notify") == "1" and gs("admin_chat"): await tg_send(gs("admin_chat"), text, silent=is_night())

def counts():
    c = db(); q = lambda x: c.execute(x).fetchone()[0]
    r = {"unread": q("SELECT COALESCE(SUM(unread),0) FROM dialogs"),
         "today": q("SELECT COUNT(*) FROM dmsgs WHERE role='in' AND date(ts,'localtime')=date('now','localtime')"),
         "ai_today": q("SELECT COUNT(*) FROM dmsgs WHERE role='ai' AND date(ts,'localtime')=date('now','localtime')"),
         "bookings": q("SELECT COUNT(*) FROM dialogs WHERE booking=1"),
         "knowledge": q("SELECT COUNT(*) FROM knowledge WHERE active=1")}
    c.close(); return r

# ---------- брони ----------
MONTHS_RU = [("январ", 1), ("феврал", 2), ("март", 3), ("апрел", 4), ("май", 5), ("мая", 5),
             ("июн", 6), ("июл", 7), ("август", 8), ("сентябр", 9), ("октябр", 10), ("ноябр", 11), ("декабр", 12)]
CANCEL_RE = re.compile(r"отмен|не приед|передума|не будем|неактуальн", re.I)

def parse_booking(text):
    """Вытаскивает даты и сумму из сообщения: «с 12 по 15 января, 30000»."""
    t = text.lower().replace("ё", "е"); now = datetime.now(); dates = []
    for m in re.finditer(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?!\d)", t):
        d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if 1 <= d <= 31 and 1 <= mo <= 12:
            y = int(y) if y else now.year
            if y < 100: y += 2000
            try: dates.append(datetime(y, mo, d))
            except ValueError: pass
    if not dates:
        for stem, mn in MONTHS_RU:
            if stem not in t: continue
            m = re.search(r"(?<!\d)(\d{1,2})(?:\s*(?:[-–—]|по|до)\s*(\d{1,2}))?\s*(?:числа\s+)?" + stem, t) or \
                re.search(stem + r"\s*(\d{1,2})(?:\s*(?:[-–—]|по|до)\s*(\d{1,2}))?", t)
            if m:
                try:
                    dates = [datetime(now.year, mn, int(m.group(1)))]
                    if m.group(2): dates.append(datetime(now.year, mn, int(m.group(2))))
                except ValueError: pass
            break
    if not dates: return None
    dates = [d.replace(year=d.year + 1) if d < now - timedelta(days=30) else d for d in dates]
    ci, co = min(dates), max(dates)
    if len(dates) == 1:
        nights = 1
        m = re.search(r"на\s+(\d+)\s*(дн|ноч|сут)", t)
        if m: nights = max(1, int(m.group(1)))
        co = ci + timedelta(days=nights)
    if co <= ci: co = ci + timedelta(days=1)
    amount = 0
    for m in re.finditer(r"(\d[\d\s]{2,})\s*(?:₽|руб|р\.?\b|тыс|тысяч)?", t):
        raw = m.group(0)
        if re.search(r"[./]", raw): continue
        digits = re.sub(r"\D", "", m.group(1)) or "0"
        if len(digits) == 11: continue          # похоже на телефон
        val = int(digits)
        if re.search(r"тыс|тысяч", raw): val *= 1000
        if 1900 <= val <= 2100 and not re.search(r"₽|руб|тыс", raw): continue   # год
        if val >= 500: amount = max(amount, val)
    return {"check_in": ci.strftime("%Y-%m-%d"), "check_out": co.strftime("%Y-%m-%d"), "amount": amount}

def add_booking(name, ci, co, amount=0, dialog_id=None):
    c = db(); cur = c.execute("INSERT INTO bookings(dialog_id, name, check_in, check_out, amount) VALUES(?,?,?,?,?)",
                             (dialog_id, name, ci, co, amount))
    if dialog_id: c.execute("UPDATE dialogs SET booking=1 WHERE id=?", (dialog_id,))
    c.commit(); i = cur.lastrowid; c.close(); return i

def cancel_booking(bid):
    c = db(); c.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,)); c.commit()
    r = c.execute("SELECT dialog_id FROM bookings WHERE id=?", (bid,)).fetchone()
    if r and r["dialog_id"]:
        left = c.execute("SELECT COUNT(*) FROM bookings WHERE dialog_id=? AND status='active'", (r["dialog_id"],)).fetchone()[0]
        if not left: c.execute("UPDATE dialogs SET booking=0 WHERE id=?", (r["dialog_id"],)); c.commit()
    c.close()

def latest_booking(dialog_id):
    c = db(); r = c.execute("SELECT * FROM bookings WHERE dialog_id=? AND status='active' ORDER BY id DESC LIMIT 1", (dialog_id,)).fetchone(); c.close(); return r

def money_stats():
    c = db()
    total = c.execute("SELECT COALESCE(SUM(amount),0) FROM bookings WHERE status='active'").fetchone()[0]
    month = c.execute("SELECT COALESCE(SUM(amount),0) FROM bookings WHERE status='active' AND substr(check_in,1,7)=?",
                      (datetime.now().strftime("%Y-%m"),)).fetchone()[0]
    c.close(); return total, month

def upcoming_bookings(limit=4):
    c = db(); r = c.execute("SELECT * FROM bookings WHERE status='active' AND check_out>=date('now') ORDER BY check_in LIMIT ?", (limit,)).fetchall(); c.close()
    return "\n".join(f"🏠 {x['check_in']}–{x['check_out']} {x['name'] or 'Клиент'} · {x['amount']} ₽" for x in r)

NAMES = {"avito": "Авито", "cian": "Циан", "whatsapp": "WhatsApp", "max": "MAX"}

# Коды ошибок: одинаковые в логах, в Telegram и в диагностике панели
ERR_CODES = {
    "E-SRV-01": "Порт занят другим процессом",
    "E-SRV-02": "Ошибка обработки команды",
    "E-AI-01": "ИИ (Ollama) не отвечает",
    "E-AI-02": "Модель ИИ не найдена в Ollama",
    "E-TG-01": "TG_TOKEN не задан в .env",
    "E-TG-02": "Telegram-бот не привязан к чату владельца",
    "E-TG-03": "Telegram API не отвечает (интернет/VPN)",
    "E-MD-01": "ffmpeg не установлен",
    "E-ENV-01": "Нет файла .env",
    "E-DB-01": "Ошибка базы данных",
    "E-WA-01": "Нет файла webapp/index.html",
    "E-WK-01": "Браузер робота не запустился",
    "E-WK-02": "Профиль браузера занят",
    "E-WK-03": "Вход в аккаунт площадки не выполнен",
    "E-WK-04": "Капча / WAF-блокировка площадки",
    "E-WK-05": "Окно браузера робота закрыто",
    "E-WK-06": "Сервер панели недоступен роботу",
    "E-WK-07": "Не удалось опубликовать статус",
    "E-WK-08": "Неизвестная ошибка робота",
}

def recent_errors(limit=8):
    """Последние ошибки из логов сервера и роботов (для Telegram и диагностики)."""
    out = []
    files = ["server_err.log"] + [f"worker_{k}.log" for k in worker_status]
    for fn in files:
        try:
            with open(fn, encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()[-500:]
        except OSError: continue
        for ln in lines:
            s = ln.strip()
            if re.search(r"Traceback|Error|Exception|ошибка|не удалось|не запустился|занят|капча|блокиров", s, re.I):
                out.append(f"{fn}: {s[:170]}")
    return out[-limit:]

def worker_summary():
    refresh_workers()
    return "\n".join(f"{'✅' if v else '⛔'} {NAMES.get(k, k)}: {'работает' if v else 'остановлен'}" for k, v in worker_status.items())

def status_text():
    n = counts(); errs = recent_errors(3); total, month = money_stats(); up = upcoming_bookings(3)
    return (f"🧭 Панель Cottage\n{worker_summary()}\n"
            f"🔔 Уведомления: {'вкл' if gs('notify') == '1' else 'выкл'} · Telegram: {'привязан' if gs('admin_chat') else 'нет'}\n"
            f"🌙 Ночной режим: {'сейчас идёт' if is_night() else 'нет'}\n"
            f"📊 Сегодня: {n['today']} сообщений, {n['ai_today']} ответов ИИ, броней {n['bookings']}, непрочитано {n['unread']}\n"
            f"💰 Деньги: за месяц {month} ₽ · всего активных {total} ₽\n"
            + (f"📅 Ближайшие брони:\n{up}\n" if up else "")
            + ("⚠️ Последние ошибки:\n" + "\n".join(errs) if errs else "✅ Ошибок в логах нет"))

async def admin_cmd(cid, text):
    parts = text.split(); cmd = parts[0].lower().split("@")[0] if text.startswith("/") else ""; arg = parts[1].lower() if len(parts) > 1 else ""
    if cmd == "/status":
        await tg_send(cid, status_text())
    elif cmd in ("/notify", "/night") and arg in ("on", "off"):
        key = "notify" if cmd == "/notify" else "night_on"; ss(key, "1" if arg == "on" else "0")
        await tg_send(cid, ("🔔 Уведомления" if cmd == "/notify" else "🌙 Ночной режим") + (" включены" if arg == "on" else " выключены"))
    elif cmd == "/menu":
        if WEBAPP_URL.startswith("https"): await tg_send(cid, "Открыть приложение:", markup={"inline_keyboard": [[{"text": "Открыть", "web_app": {"url": WEBAPP_URL}}]]})
        else: await tg_send(cid, "Приложение открывается на компьютере: http://127.0.0.1:8000")
    elif cmd == "/errors":
        errs = recent_errors(10)
        await tg_send(cid, ("⚠️ Последние ошибки:\n" + "\n".join(errs)) if errs else "✅ Ошибок в логах нет.")
    else:
        await tg_send(cid, "Команды:\n/status — сводка\n/errors — ошибки\n/menu — открыть приложение\n/notify on|off — уведомления\n/night on|off — ночной режим\n\nИли просто спроси по-русски: «авито работает?», «запусти циан», «выключи уведомления».")

async def admin_text(cid, text):
    """Владелец пишет обычным текстом: понимаем команды и вопросы о панели."""
    t = text.lower().strip()
    sites = []
    for s in worker_status:
        if s in t: sites.append(s)
    if "авито" in t or "avito" in t: sites.append("avito")
    if "циан" in t or "cian" in t: sites.append("cian")
    if "ватсап" in t or "вотсап" in t or "whatsapp" in t: sites.append("whatsapp")
    if "макс" in t or "max" in t: sites.append("max")
    sites = list(dict.fromkeys(s for s in sites if s in worker_status))
    stop = any(w in t for w in ("останови", "выключи", "стоп", "убери", "отключи"))
    start = any(w in t for w in ("запусти", "включи", "подними", "старт"))
    if sites and (start or stop) and "уведом" not in t and "ночн" not in t:
        res = []
        for s in sites:
            try: res.append(f"{NAMES[s]}: " + (worker_stop(s) if stop else worker_start(s))["status"])
            except Exception as e: res.append(f"{NAMES[s]}: ошибка ({e})")
        await tg_send(cid, "\n".join(res)); return
    if "ночн" in t and any(w in t for w in ("включ", "выключ")):
        on = "включ" in t and "выключ" not in t
        ss("night_on", "1" if on else "0"); await tg_send(cid, f"🌙 Ночной режим {'включён' if on else 'выключен'}"); return
    if "уведом" in t and any(w in t for w in ("включ", "выключ")):
        on = "включ" in t and "выключ" not in t
        ss("notify", "1" if on else "0"); await tg_send(cid, f"🔔 Уведомления {'включены' if on else 'выключены'}"); return
    if t.startswith(("бронь", "забронируй", "новая бронь", "добавь бронь")):
        pb = parse_booking(text)
        if pb:
            bid = add_booking("Вручную", pb["check_in"], pb["check_out"], pb["amount"])
            await tg_send(cid, f"🏠 Бронь #{bid} добавлена: {pb['check_in']}–{pb['check_out']} · {pb['amount']} ₽")
        else: await tg_send(cid, "Не понял даты. Напиши так: бронь 12.01-15.01 30000")
        return
    if "отмен" in t and "бронь" in t:
        m = re.search(r"\d+", t)
        if m: cancel_booking(int(m.group())); await tg_send(cid, f"Бронь #{m.group()} отменена")
        else: await tg_send(cid, "Укажи номер брони: отмени бронь 3")
        return
    if any(w in t for w in ("ошиб", "сломал", "не работает", "проблем", "лог")) and not sites:
        errs = recent_errors(10)
        await tg_send(cid, ("⚠️ Последние ошибки:\n" + "\n".join(errs)) if errs else "✅ Ошибок в логах нет."); return
    if sites or any(w in t for w in ("статус", "работает", "как дела", "проверь", "отчет", "отчёт", "уведом")):
        await tg_send(cid, status_text()); return
    # не команда и не вопрос о панели — отвечает ИИ, но видит живой статус
    await tg_send(cid, "⏳ Думаю…")
    reply = await ai([{"role": "user", "content": f"Владелец спрашивает: {text}\n\nЖивой статус панели:\n{status_text()}\n\nОтветь кратко по-русски."}], client=False)
    await tg_send(cid, reply or "Не понял. Напиши /status или /help.")

async def morning():
    n = int(gs("night_cnt") or 0)
    if n and not is_night() and gs("admin_chat"):
        ss("night_cnt", "0"); await tg_send(gs("admin_chat"), f"☀️ Доброе утро! За ночь сообщений: {n}. Загляните в «Диалоги».")

async def tg_setup():
    if not TG: return
    cmds = [{"command": "status", "description": "Сводка за сегодня"}, {"command": "menu", "description": "Открыть приложение"},
            {"command": "notify", "description": "Уведомления on/off"}, {"command": "night", "description": "Ночной режим on/off"}]
    try:
        async with httpx.AsyncClient(timeout=20) as h:
            await h.post(f"https://api.telegram.org/bot{TG}/setMyCommands", json={"commands": cmds})
            if WEBAPP_URL.startswith("https"):
                await h.post(f"https://api.telegram.org/bot{TG}/setChatMenuButton", json={"menu_button": {"type": "web_app", "text": "Открыть", "web_app": {"url": WEBAPP_URL}}})
    except Exception as e: print("tg_setup:", e)

async def deliver(dialog_id, platform, ext_id, text, role):
    live = platform == "telegram" and bool(TG)
    c = db(); c.execute("INSERT INTO dmsgs(dialog_id, role, text, sent) VALUES(?,?,?,?)", (dialog_id, role, text, 1 if live else 0)); c.commit(); c.close()
    if live: await tg_send(ext_id, text)

async def incoming(platform, ext_id, name, text):
    if platform == "system": await notify(text); return
    c = db()
    c.execute("INSERT OR IGNORE INTO dialogs(platform, ext_id, name) VALUES(?,?,?)", (platform, ext_id, name))
    d = c.execute("SELECT * FROM dialogs WHERE platform=? AND ext_id=?", (platform, ext_id)).fetchone()
    last = c.execute("SELECT text FROM dmsgs WHERE dialog_id=? AND role='in' ORDER BY id DESC LIMIT 1", (d["id"],)).fetchone()
    if last and last["text"] == text: c.close(); return          # защита от повторов после перезапуска робота
    first = c.execute("SELECT COUNT(*) n FROM dmsgs WHERE dialog_id=? AND role IN ('ai','out')", (d["id"],)).fetchone()["n"] == 0
    c.execute("UPDATE dialogs SET unread=unread+1, name=?, ts=CURRENT_TIMESTAMP WHERE id=?", (name, d["id"]))
    c.execute("INSERT INTO dmsgs(dialog_id, role, text) VALUES(?,?,?)", (d["id"], "in", text)); c.commit()
    hist = [{"role": "assistant" if r["role"] in ("out", "ai") else "user", "content": r["text"]}
            for r in c.execute("SELECT role, text FROM dmsgs WHERE dialog_id=? AND role!='draft' ORDER BY id DESC LIMIT 10", (d["id"],))][::-1]
    c.close()
    tag = "🏠 Возможная БРОНЬ" if BOOK.search(text) else "💬 Новое сообщение"
    if CANCEL_RE.search(text):
        lb = latest_booking(d["id"])
        if lb:
            cancel_booking(lb["id"])
            tag = f"❌ Отмена брони ({lb['check_in']}–{lb['check_out']}, {lb['amount']} ₽)"
    elif BOOK.search(text):
        c2 = db(); c2.execute("UPDATE dialogs SET booking=1 WHERE id=?", (d["id"],)); c2.commit(); c2.close()
        pb = parse_booking(text)
        if pb:
            add_booking(name, pb["check_in"], pb["check_out"], pb["amount"], d["id"])
            tag = f"🏠 Бронь: {pb['check_in']}–{pb['check_out']} · {pb['amount']} ₽"
    if platform in NOTIFY_ONLY:
        await notify(f"{tag} · {platform.upper()}\n{name}: {text}"); return
    if is_night():
        ss("night_cnt", str(int(gs("night_cnt") or 0) + 1))
        await notify(f"🌙 {tag} · {platform} (ночь, бот молчит)\n{name}: {text}"); return
    if d["paused"] or gs("auto_" + platform) == "0":
        await notify(f"{tag} · {platform} (ИИ не отвечает)\n{name}: {text}"); return
    await notify(f"{tag} · {platform}\n{name}: {text}")
    reply = await ai(hist)
    if reply is None: await notify("⚠️ ИИ недоступен — проверь, что Ollama запущена."); return
    if "НЕТ_ДАННЫХ" in reply:
        await notify(f"❓ ИИ не знает ответа ({platform}, {name}). Добавь факт в «Обучение».")
        reply = "Уточню информацию у владельца и вернусь к вам с ответом."
    if first and not reply.lower().startswith("здравств"): reply = "Здравствуйте! Я ассистент. " + reply
    await deliver(d["id"], platform, ext_id, reply, "ai")
    await notify(f"🤖 Ответил ({platform}): {reply}")

async def tg_loop():
    if not TG: print("TG_TOKEN пуст — Telegram-бот не запущен"); return
    offset = 0
    async with httpx.AsyncClient(timeout=40) as h:
        while True:
            try:
                await morning()
                r = (await h.get(f"https://api.telegram.org/bot{TG}/getUpdates", params={"offset": offset, "timeout": 25})).json()
                if not r.get("ok"): print("Telegram:", r); await asyncio.sleep(10); continue
                for u in r["result"]:
                    offset = u["update_id"] + 1
                    m = u.get("message")
                    if not m or "text" not in m: continue
                    cid, text = str(m["chat"]["id"]), m["text"].strip()
                    print("TG in:", cid, text[:80], flush=True)
                    # привязка владельца: только если ещё никого нет, либо явной командой /link
                    if text == f"/link {PASSWORD}" or (text == PASSWORD and not gs("admin_chat")):
                        ss("admin_chat", cid); await tg_send(cid, "✅ Готово. Уведомления будут приходить сюда.")
                    elif cid == gs("admin_chat"):
                        try:
                            if text.startswith("/"): await admin_cmd(cid, text)
                            else: await admin_text(cid, text)
                        except Exception as e:
                            print("admin handler:", e, flush=True)
                            await tg_send(cid, f"⚠️ [E-SRV-02] Ошибка обработки: {e}")
                    else:
                        await incoming("telegram", cid, m["from"].get("first_name", "Клиент"), text)
            except Exception as e:
                print("tg_loop:", e); await asyncio.sleep(5)

# ---------- API ----------
class Auth(BaseModel): login: str; password: str
class Txt(BaseModel): text: str
class Title(BaseModel): title: str; kind: str
class Setting(BaseModel):
    prompt: Optional[str] = None; keywords: Optional[str] = None; notify: Optional[str] = None; night_on: Optional[str] = None
    night_start: Optional[str] = None; night_end: Optional[str] = None; auto_whatsapp: Optional[str] = None
    auto_max: Optional[str] = None; templates: Optional[str] = None
class InMsg(BaseModel): platform: str; ext_id: str; name: str; text: str
class WorkerStart(BaseModel): platform: str
class StatusPost(BaseModel): platform: str; text: str = ""; files: list[str] = []
class Ids(BaseModel): ids: list[int]

@app.post("/api/login")
def login(d: Auth, req: Request, resp: Response):
    ip = req.client.host; n, t = fails.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 300: raise HTTPException(429, "Подожди 5 минут.")
    if hmac.compare_digest(d.login, LOGIN) and hmac.compare_digest(d.password, PASSWORD):
        fails.pop(ip, None); tok = make_token()
        resp.set_cookie("token", tok, max_age=60 * 86400, httponly=True, samesite="lax")
        return {"token": tok}
    fails[ip] = (n + 1, time.time()); raise HTTPException(401, "Неверный логин или пароль")

@app.get("/api/platforms/status")
def plat_status(_=Depends(auth)): refresh_workers(); return worker_status

@app.post("/api/worker/status_update")
def w_status_upd(d: dict, _=Depends(worker_auth)):
    for k, v in d.items():
        if k in worker_status: worker_status[k] = bool(v)
    return {"ok": 1}

@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...), _=Depends(auth)):
    name = secrets.token_hex(4) + "_" + re.sub(r"[^\w.\-]", "_", os.path.basename(file.filename or "file"))
    path = os.path.join(MEDIA_DIR, name)
    data = await file.read()
    if len(data) > 200 * 1024 * 1024: raise HTTPException(413, "Файл больше 200 МБ")
    with open(path, "wb") as f: f.write(data)
    warning = ""
    if name.lower().endswith((".mp4", ".mov", ".avi", ".mkv", ".webm")):
        out = os.path.join(MEDIA_DIR, "cut_" + os.path.splitext(name)[0] + ".mp4")
        try:
            await asyncio.to_thread(subprocess.run, ["ffmpeg", "-y", "-i", path, "-t", "29", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "26", "-c:a", "aac", "-movflags", "+faststart", out], check=True, capture_output=True)
            os.remove(path); name = os.path.basename(out)
        except FileNotFoundError: warning = "ffmpeg не установлен — видео НЕ обрезано. Установи: winget install Gyan.FFmpeg"
        except Exception as e: warning = f"Не удалось обрезать видео: {e}"
    return {"filename": name, "warning": warning}

@app.post("/api/status")
def post_status(d: StatusPost, _=Depends(auth)):
    if d.platform not in ("whatsapp", "max"): raise HTTPException(400, "platform")
    files = [os.path.basename(f) for f in d.files if os.path.exists(os.path.join(MEDIA_DIR, os.path.basename(f)))]
    if not files and not d.text.strip(): raise HTTPException(400, "Пустой статус")
    c = db(); c.execute("INSERT INTO status_queue(platform, text, files) VALUES(?,?,?)", (d.platform, d.text, json.dumps(files))); c.commit(); c.close()
    return {"ok": 1}

def kill_leftovers(platform):
    """Убивает зависшие окна Chrome этого робота и старые процессы воркера.
    Нужно после перезапуска сервера: procs пуст, а браузер с профилем остался висеть."""
    if os.name != "nt": return
    ps = ("Get-CimInstance Win32_Process | Where-Object { "
          "($_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*profile_" + platform + "*') -or "
          "($_.Name -match '^python' -and $_.CommandLine -like '*worker.py*" + platform + "*') "
          "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    try: subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=30)
    except Exception as e: print("kill leftovers:", e)

def refresh_workers():
    """Если процесс воркера умер, статус «работает» больше не показываем."""
    for k, p in list(procs.items()):
        if p.poll() is not None:
            procs.pop(k, None); worker_status[k] = False

def worker_start(platform):
    if platform not in worker_status: raise HTTPException(400)
    p = procs.get(platform)
    if p and p.poll() is None: return {"status": "Уже запущен"}
    kill_leftovers(platform)   # чистим зависший Chrome/воркер от прошлого запуска, иначе профиль занят
    # Пишем весь вывод воркера в файл: иначе при скрытом окне причину падения не видно
    log_path = os.path.abspath(f"worker_{platform}.log")
    log = open(log_path, "a", encoding="utf-8", buffering=1)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    procs[platform] = subprocess.Popen([sys.executable, "worker.py", platform],
        stdout=log, stderr=log, stdin=subprocess.DEVNULL, creationflags=flags, cwd=os.getcwd())
    log.close()   # дочерний процесс держит свою копию файла, родителю дескриптор больше не нужен
    return {"status": "Запущено", "log": log_path}

def worker_stop(platform):
    if platform not in worker_status: raise HTTPException(400)
    p = procs.pop(platform, None)
    if p and p.poll() is None:
        if os.name == "nt": subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else: p.terminate()
    kill_leftovers(platform)
    worker_status[platform] = False
    return {"status": "Остановлено"}

@app.post("/api/start_worker")
def start_worker(d: WorkerStart, _=Depends(auth)): return worker_start(d.platform)

@app.post("/api/stop_worker")
def stop_worker(d: WorkerStart, _=Depends(auth)): return worker_stop(d.platform)

@app.post("/api/worker/incoming")
async def w_in(d: InMsg, _=Depends(worker_auth)):
    await incoming(d.platform, d.ext_id, d.name, d.text); return {"ok": 1}

@app.get("/api/worker/outbox")
def w_out(platform: str, _=Depends(worker_auth)):
    if platform in NOTIFY_ONLY: return []
    c = db(); r = [dict(x) for x in c.execute("SELECT m.id, d.ext_id, m.text FROM dmsgs m JOIN dialogs d ON d.id=m.dialog_id WHERE d.platform=? AND m.sent=0 AND m.role IN ('out','ai')", (platform,))]; c.close(); return r

@app.post("/api/worker/sent")
def w_sent(d: Ids, _=Depends(worker_auth)):
    c = db()
    for i in d.ids: c.execute("UPDATE dmsgs SET sent=1 WHERE id=?", (i,))
    c.commit(); c.close(); return {"ok": 1}

@app.get("/api/worker/status_queue")
def w_get_status(platform: str, _=Depends(worker_auth)):
    c = db(); r = [dict(x) for x in c.execute("SELECT * FROM status_queue WHERE platform=? AND processed=0", (platform,))]; c.close()
    for x in r:
        try: x["files"] = json.loads(x["files"] or "[]")
        except Exception: x["files"] = []
    return r

@app.get("/api/worker/media/{name}")
def w_media(name: str, _=Depends(worker_auth)):
    """Воркер может работать на другом компьютере и скачать файл статуса с сервера."""
    path = os.path.join(MEDIA_DIR, os.path.basename(name))
    if not os.path.exists(path): raise HTTPException(404, "file")
    return FileResponse(path)

@app.post("/api/worker/status_done")
def w_status_done(d: Ids, _=Depends(worker_auth)):
    c = db()
    for i in d.ids: c.execute("UPDATE status_queue SET processed=1 WHERE id=?", (i,))
    c.commit(); c.close(); return {"ok": 1}

@app.get("/api/chats")
def chats(kind: str = "chat", _=Depends(auth)):
    c = db(); r = [dict(x) for x in c.execute("SELECT * FROM chats WHERE kind=? ORDER BY id DESC", (kind,))]; c.close(); return r

@app.post("/api/chats")
def new_chat(d: Title, _=Depends(auth)):
    c = db(); cur = c.execute("INSERT INTO chats(kind,title) VALUES(?,?)", (d.kind, d.title)); c.commit(); i = cur.lastrowid; c.close(); return {"id": i}

@app.delete("/api/chats/{i}")
def del_chat(i: int, _=Depends(auth)):
    c = db(); c.execute("DELETE FROM chat_messages WHERE chat_id=?", (i,)); c.execute("DELETE FROM chats WHERE id=?", (i,)); c.commit(); c.close(); return {"ok": 1}

@app.get("/api/chats/{i}")
def chat_msgs(i: int, _=Depends(auth)):
    c = db(); r = [dict(x) for x in c.execute("SELECT role, content FROM chat_messages WHERE chat_id=? ORDER BY id", (i,))]; c.close(); return r

@app.post("/api/chats/{i}/send")
async def chat_send(i: int, d: Txt, _=Depends(auth)):
    c = db(); row = c.execute("SELECT kind FROM chats WHERE id=?", (i,)).fetchone()
    if not row: c.close(); raise HTTPException(404)
    c.execute("INSERT INTO chat_messages(chat_id, role, content) VALUES(?,?,?)", (i, "user", d.text)); c.commit(); c.close()
    reply, need_ai = ("", True); client_mode = row["kind"] == "test"
    if row["kind"] == "train": reply, need_ai = train_handle(d.text)
    if need_ai:
        c = db(); hist = [{"role": "assistant" if r["role"] == "ai" else "user", "content": r["content"]}
            for r in c.execute("SELECT role, content FROM chat_messages WHERE chat_id=? ORDER BY id DESC LIMIT 12", (i,))][::-1]; c.close()
        reply = await ai(hist, client=client_mode) or "ИИ недоступен — проверь, что Ollama запущена."
        if client_mode and "НЕТ_ДАННЫХ" in reply: reply = "Уточню информацию у владельца и вернусь к вам с ответом.\n(тест: в базе нет ответа — добавь факт в «Обучение»)"
    c = db(); c.execute("INSERT INTO chat_messages(chat_id, role, content) VALUES(?,?,?)", (i, "ai", reply)); c.commit(); c.close()
    return {"reply": reply}

@app.get("/api/knowledge")
def knowledge(_=Depends(auth)):
    c = db(); r = [dict(x) for x in c.execute("SELECT * FROM knowledge ORDER BY id DESC")]; c.close(); return r

@app.delete("/api/knowledge/{i}")
def kn_del(i: int, _=Depends(auth)):
    c = db(); c.execute("DELETE FROM knowledge WHERE id=?", (i,)); c.commit(); c.close(); return {"ok": 1}

@app.get("/api/dialogs")
def dialogs(_=Depends(auth)):
    c = db(); r = [dict(x) for x in c.execute("SELECT d.*, (SELECT text FROM dmsgs WHERE dialog_id=d.id ORDER BY id DESC LIMIT 1) AS last, (SELECT role FROM dmsgs WHERE dialog_id=d.id ORDER BY id DESC LIMIT 1) AS last_role FROM dialogs d ORDER BY d.ts DESC LIMIT 200")]; c.close(); return r

@app.get("/api/dialogs/{i}")
def dialog(i: int, _=Depends(auth)):
    c = db(); c.execute("UPDATE dialogs SET unread=0 WHERE id=?", (i,)); c.commit()
    r = [dict(x) for x in c.execute("SELECT id, role, text, ts FROM dmsgs WHERE dialog_id=? ORDER BY id", (i,))]; c.close(); return r

@app.post("/api/dialogs/{i}/send")
async def dialog_send(i: int, d: Txt, _=Depends(auth)):
    c = db(); dd = c.execute("SELECT * FROM dialogs WHERE id=?", (i,)).fetchone(); c.close()
    if not dd: raise HTTPException(404)
    if dd["platform"] in NOTIFY_ONLY: raise HTTPException(400, "Авито и Циан — только уведомления. Ответьте в приложении площадки.")
    await deliver(i, dd["platform"], dd["ext_id"], d.text, "out")
    await notify(f"✍️ Вы ответили {dd['name']}: {d.text}"); return {"ok": 1}

@app.get("/api/settings")
def get_s(_=Depends(auth)):
    r = {k: gs(k) for k in ("prompt", "keywords", "notify", "night_on", "night_start", "night_end", "auto_whatsapp", "auto_max", "templates")}
    r["admin_linked"] = bool(gs("admin_chat")); return r

@app.post("/api/settings")
def set_s(d: Setting, _=Depends(auth)):
    for k, v in (d.model_dump() if hasattr(d, "model_dump") else d.dict()).items():
        if v is not None: ss(k, v)
    return {"ok": 1}

@app.get("/api/stats")
async def stats(_=Depends(auth)):
    refresh_workers(); n = counts(); ok = False; total, month = money_stats()
    try:
        async with httpx.AsyncClient(timeout=2) as h: ok = (await h.get(f"{OLLAMA}/api/tags")).status_code == 200
    except Exception: pass
    return {**n, "ollama": ok, "workers": worker_status, "night": is_night(), "tg_linked": bool(gs("admin_chat")),
            "revenue_total": total, "revenue_month": month}

@app.get("/api/diagnostics")
async def diagnostics(_=Depends(auth)):
    refresh_workers()
    checks = []
    def add(code, ok, title, hint="", error=None):
        checks.append({"code": code, "ok": bool(ok), "title": title,
                       "error": "" if ok else (error or ERR_CODES.get(code, code)), "hint": "" if ok else hint})
    add("E-ENV-01", os.path.exists(".env"), "Файл .env", "Скопируй .env.example в .env")
    try:
        c = db(); c.execute("SELECT 1").fetchone(); c.close(); db_ok = True
    except Exception: db_ok = False
    add("E-DB-01", db_ok, "База данных", "bot.db должна лежать рядом с server.py")
    add("E-WA-01", os.path.exists(os.path.join("webapp", "index.html")), "Файл webapp/index.html", "Без него панель не откроется")
    add("E-MD-01", bool(shutil.which("ffmpeg")), "ffmpeg (обрезка видео)", "winget install Gyan.FFmpeg")
    add("E-TG-01", bool(TG), "TG_TOKEN", "Впиши токен от BotFather в .env")
    add("E-TG-02", bool(gs("admin_chat")), "Привязка Telegram", "Напиши боту /link 5071")
    tg_ok, ai_ok, model_ok = False, False, False
    async with httpx.AsyncClient(timeout=3) as h:
        if TG:
            try: tg_ok = (await h.get(f"https://api.telegram.org/bot{TG}/getMe")).json().get("ok", False)
            except Exception: pass
        add("E-TG-03", tg_ok, "Связь с Telegram", "Проверь интернет/VPN")
        try:
            r = await h.get(f"{OLLAMA}/api/tags")
            if r.status_code == 200:
                ai_ok = True
                model = os.getenv("OLLAMA_MODEL", "")
                names = [x.get("name", "") for x in r.json().get("models", [])]
                model_ok = any(model and (model in n or n.split(":")[0] in model) for n in names)
        except Exception: pass
    add("E-AI-01", ai_ok, "Ollama", "Запусти Ollama")
    add("E-AI-02", model_ok, "Модель ИИ", f"Модель {os.getenv('OLLAMA_MODEL', '')} не загружена: ollama pull")
    for k, v in worker_status.items():
        add("E-WK-01", v, f"Робот {NAMES.get(k, k)}", "Запусти его в разделе «Каналы»", error="Робот остановлен")
    return {"checks": checks, "errors": recent_errors(15), "workers": worker_status,
            "night": is_night(), "tg_linked": bool(gs("admin_chat")), "ollama": ai_ok}

@app.post("/api/dialogs/{i}/pause")
def d_pause(i: int, _=Depends(auth)):
    c = db(); c.execute("UPDATE dialogs SET paused=1-COALESCE(paused,0) WHERE id=?", (i,)); c.commit()
    v = c.execute("SELECT paused FROM dialogs WHERE id=?", (i,)).fetchone(); c.close(); return {"paused": v["paused"] if v else 0}

@app.post("/api/dialogs/{i}/booking_done")
def d_book(i: int, _=Depends(auth)):
    c = db(); c.execute("UPDATE dialogs SET booking=0 WHERE id=?", (i,)); c.commit(); c.close(); return {"ok": 1}

@app.delete("/api/dialogs/{i}")
def d_del(i: int, _=Depends(auth)):
    c = db(); c.execute("DELETE FROM dmsgs WHERE dialog_id=?", (i,)); c.execute("DELETE FROM dialogs WHERE id=?", (i,)); c.commit(); c.close(); return {"ok": 1}

@app.post("/api/knowledge")
def kn_add(d: Txt, _=Depends(auth)):
    reply, need_ai = train_handle(d.text)
    return {"reply": "Это вопрос, а не факт — задайте его в чате обучения." if need_ai else reply}

@app.post("/api/knowledge/{i}/toggle")
def kn_toggle(i: int, _=Depends(auth)):
    c = db(); c.execute("UPDATE knowledge SET active=1-COALESCE(active,1) WHERE id=?", (i,)); c.commit(); c.close(); return {"ok": 1}

class BookingIn(BaseModel):
    name: str = "Клиент"; check_in: str; check_out: str; amount: int = 0

@app.get("/api/bookings")
def get_bookings(_=Depends(auth)):
    c = db(); r = [dict(x) for x in c.execute("SELECT * FROM bookings ORDER BY (status='cancelled'), check_in")]; c.close(); return r

@app.post("/api/bookings")
def new_booking(d: BookingIn, _=Depends(auth)):
    try:
        ci = datetime.strptime(d.check_in, "%Y-%m-%d"); co = datetime.strptime(d.check_out, "%Y-%m-%d")
    except ValueError: raise HTTPException(400, "Даты в формате ГГГГ-ММ-ДД")
    if co <= ci: raise HTTPException(400, "Дата выезда должна быть позже заезда")
    return {"id": add_booking(d.name or "Клиент", d.check_in, d.check_out, max(0, d.amount))}

@app.post("/api/bookings/{i}/cancel")
def cancel_b(i: int, _=Depends(auth)):
    cancel_booking(i); return {"ok": 1}

@app.get("/")
def index(): return FileResponse("webapp/index.html")

if __name__ == "__main__":
    init()
    host, port = os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", 8000))
    # Понятное сообщение вместо «сервер мгновенно закрылся» из-за занятого порта
    import socket
    with socket.socket() as s:
        s.settimeout(1)
        busy = s.connect_ex(("127.0.0.1" if host == "0.0.0.0" else host, port)) == 0
    if busy:
        print(f"Порт {port} уже занят. Скорее всего сервер уже запущен: http://127.0.0.1:{port}")
        print("Закрой старое окно/процесс или укажи другой PORT в .env")
        sys.exit(1)
    uvicorn.run(app, host=host, port=port)
