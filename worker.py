import sys, os, time, random, traceback, logging, hashlib, subprocess, requests
os.chdir(os.path.dirname(os.path.abspath(__file__)))
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright
try:
    from playwright_stealth import Stealth
    def stealth(page): Stealth().apply_stealth_sync(page)
except ImportError:
    try:
        from playwright_stealth import stealth_sync as stealth
    except ImportError:
        def stealth(page): pass
load_dotenv()
SERVER = os.getenv("SERVER_URL") or f"http://127.0.0.1:{os.getenv('PORT', '8000')}"
_key = os.getenv("WORKER_KEY", "")
H = {"X-Worker-Key": hashlib.sha256(_key.encode("utf-8")).hexdigest() if _key else ""}
MEDIA = os.path.abspath("bot_media")
SITE = "worker"

# msg — последнее входящее сообщение внутри открытого чата. Селекторы Авито/Циан/MAX менялись и не проверены — подстрой при необходимости.
SITES = {
  "avito":    {"url": "https://www.avito.ru/profile/messenger", "unread": "[data-marker='channels/channel']", "name": "[data-marker='channels/user-title']", "msg": "[data-marker='messageText']"},
  "cian":     {"url": "https://ufa.cian.ru/chats/", "unread": "[class*='unread']", "name": "[class*='name']", "msg": "[class*='message'] [class*='text']"},
  "whatsapp": {"url": "https://web.whatsapp.com/", "unread": "div[role='listitem']:has(span[aria-label*='непрочитан' i]), div[role='listitem']:has(span[aria-label*='unread' i])", "name": "span[title]", "msg": "div.message-in span.selectable-text"},
  "max":      {"url": "https://web.max.ru/", "unread": "[class*='unread']", "name": "[class*='name']", "msg": "[class*='message']"},
}
CAPTCHA = ("я не робот", "не робот", "подтвердите, что вы человек", "проверка безопасности",
           "доступ ограничен", "access denied", "verify you are human", "введите капчу",
           "подозрительный трафик", "suspicious traffic", "запрос заблокирован", "request blocked")

def log(site, msg):
    """Пишем и в консоль, и в worker_<site>.log — чтобы причина падения не терялась."""
    try:
        logger = logging.getLogger("worker_" + site)
        if not logger.handlers:
            logger.setLevel(logging.INFO)
            fh = logging.FileHandler(f"worker_{site}.log", encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            logger.addHandler(fh)
        logger.info(msg)
    except Exception:
        pass
    print(f"[{site}] {msg}", flush=True)

def api(method, path, **kw):
    try: return requests.request(method, SERVER + path, headers=H, timeout=30, **kw)
    except Exception as e: print("api:", e, flush=True); return None

def tell(text):
    log(SITE, text)
    api("POST", "/api/worker/incoming", json={"platform": "system", "ext_id": "sys", "name": "Система", "text": text})

def set_ok(site, ok): api("POST", "/api/worker/status_update", json={site: ok})

def kill_stale_chrome(site):
    """Закрывает зависшие окна Chrome этого робота: иначе профиль занят и браузер не стартует."""
    if os.name != "nt": return
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          "Where-Object { $_.CommandLine -like '*profile_" + site + "*' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=30)
        time.sleep(1)
    except Exception as e:
        log(site, f"не удалось закрыть старые окна Chrome: {e}")

def fetch_media(files):
    """Файлы статусов лежат на сервере. Если воркер на другом ПК — скачиваем их сюда."""
    os.makedirs(MEDIA, exist_ok=True)
    for f in files or []:
        name = os.path.basename(f); dest = os.path.join(MEDIA, name)
        if os.path.exists(dest): continue
        try:
            r = requests.get(f"{SERVER}/api/worker/media/{name}", headers=H, timeout=60)
            if r.status_code == 200:
                with open(dest, "wb") as fh: fh.write(r.content)
            else:
                log(SITE, f"файл {name} не скачался: HTTP {r.status_code}")
        except Exception as e:
            log(SITE, f"файл {name}: {e}")

def blocked(page):
    try:
        if page.locator("input[name*='captcha' i]:visible, iframe[src*='captcha' i]:visible, [class*='captcha' i]:visible").count() > 0:
            return True
        txt = (page.inner_text("body", timeout=2000) or "").lower()
        return any(w in txt for w in CAPTCHA)
    except Exception:
        return False

def is_ready(site, page):
    try:
        if site == "whatsapp": return page.locator("#pane-side").count() > 0
        if site == "avito":
            return page.locator("input[type='password']:visible").count() == 0 and \
                   ("messenger" in page.url or page.locator("[data-marker='channels/item']").count() > 0)
        if site == "cian":
            return "cian.ru" in page.url and "authenticate" not in page.url and "login" not in page.url
        return page.locator("canvas, input[type='tel'], img[alt*='QR' i]").count() == 0
    except Exception:
        return False

def click_first(page, selectors, timeout=3000):
    for s in selectors:
        try: page.locator(s).first.click(timeout=timeout); return True
        except Exception: pass
    return False

def item_key(item, name):
    """Стабильный id чата для Авито/Циан, чтобы клиенты с одинаковым именем не склеивались."""
    for attr in ("data-id", "data-message-id", "href", "id"):
        try:
            v = item.get_attribute(attr)
            if v: return v
        except Exception: pass
    try:
        link = item.locator("a[href]").first.get_attribute("href")
        if link: return link
    except Exception: pass
    return name

SEND = ['[aria-label="Send"]', '[aria-label="Отправить"]', '[data-icon="send"]', '[data-icon="wds-ic-send-filled"]']

def wa_post_status(page, files, text):
    """Публикация статуса в WhatsApp Web. Если файлы есть — текст идёт подписью к первому. Если файлов нет — текстовый статус."""
    if not click_first(page, ['[aria-label="Status"]', '[aria-label="Статус"]', '[aria-label="Статусы"]', '[data-icon="status-outline"]', '[data-icon="status-refreshed"]']):
        raise RuntimeError("не нашёл вкладку «Статус»")
    time.sleep(1.5)
    if not click_first(page, ['[aria-label="Add Status"]', '[aria-label="Add status"]', '[aria-label="Добавить статус"]', '[data-icon="plus-rounded"]', '[data-icon="plus"]']):
        raise RuntimeError("не нашёл кнопку «Добавить статус»")
    time.sleep(1)
    if files:
        paths = [os.path.join(MEDIA, f) for f in files]
        with page.expect_file_chooser(timeout=10000) as fc:
            if not click_first(page, ['text=Photos & videos', 'text=Фото и видео', 'text=Фото и видеозаписи', '[aria-label*="Photos"]', '[aria-label*="Фото"]']):
                raise RuntimeError("нет пункта «Фото и видео»")
        fc.value.set_files(paths); time.sleep(4)
        if text:
            page.locator('div[contenteditable="true"]').last.fill(text); time.sleep(0.5)
    else:
        if not click_first(page, ['text=Text', 'text=Текст', '[aria-label="Text"]', '[aria-label="Текст"]']):
            raise RuntimeError("нет пункта «Текст»")
        time.sleep(1.5)
        box = page.locator('div[contenteditable="true"]').last
        box.click(); page.keyboard.type(text, delay=15); time.sleep(0.5)
    if not click_first(page, SEND, timeout=5000): raise RuntimeError("не нашёл кнопку отправки статуса")
    time.sleep(5)
    click_first(page, ['[aria-label="Chats"]', '[aria-label="Чаты"]', '[data-icon="chats-outline"]'])

def process_statuses(site, page):
    r = api("GET", "/api/worker/status_queue", params={"platform": site})
    if not r or r.status_code != 200: return
    done = []
    for st in r.json():
        try:
            if site == "whatsapp":
                fetch_media(st["files"])
                wa_post_status(page, st["files"], st["text"]); tell(f"✅ Статус опубликован в WhatsApp ({len(st['files'])} файл.)")
            else:
                tell("⚠️ Автопубликация статусов в MAX не реализована (нет проверенной веб-версии с этой функцией). Выложи вручную.")
        except Exception as e:
            try: page.screenshot(path=f"debug_{site}_status.png")
            except Exception: pass
            tell(f"❌ [E-WK-07] Статус в {site} не опубликован: {e}\nСкриншот: debug_{site}_status.png в папке проекта.")
        done.append(st["id"])
    if done: api("POST", "/api/worker/status_done", json={"ids": done})

def scan_avito(page, own_sent, seen):
    """Непрочитанные чаты Авито по реальной разметке (проверено на живом аккаунте)."""
    for item in page.locator("[data-marker='channels/channel']").all()[:6]:
        try:
            if item.locator("[class*='message_unread'], [class*='dot_red']").count() == 0: continue
            name = item.locator("[data-marker='channels/user-title']").first.inner_text(timeout=2000).strip() or "Клиент"
            try: ext_id = (item.evaluate("el => el.closest('a')?.href || el.getAttribute('href')") or name)
            except Exception: ext_id = name
            item.click(timeout=3000); time.sleep(2)
            text = ""
            for b in reversed(page.locator("[data-marker='message']").all()):
                if b.locator("[data-marker^='icon/messenger-status']").count(): continue   # исходящее
                t = b.locator("[data-marker='messageText']")
                if t.count(): text = t.last.inner_text().strip(); break
            if not text or text in own_sent:
                own_sent.discard(text); continue
            key = (ext_id, text)
            if key in seen: continue
            seen.add(key)
            log("avito", f"входящее от {name}: {text[:100]}")
            api("POST", "/api/worker/incoming", json={"platform": "avito", "ext_id": ext_id, "name": name, "text": text})
        except Exception as e:
            log("avito", f"чтение чата: {e}")

def run(site):
    global SITE
    SITE = site
    cfg = SITES[site]; set_ok(site, False)
    log(site, "Старт")
    kill_stale_chrome(site)   # после падения/перезапуска сервера в профиле мог остаться висеть Chrome
    own_sent, seen, dumped = set(), set(), False
    with sync_playwright() as p:
        ctx, last_err = None, None
        for attempt in range(3):
            try:
                ctx = p.chromium.launch_persistent_context(f"profile_{site}", headless=False,
                    args=["--disable-blink-features=AutomationControlled"], viewport={"width": 1280, "height": 860})
                break
            except Exception as e:
                last_err = e
                log(site, f"браузер не открылся (попытка {attempt+1}/3): {e}")
                time.sleep(4)
        if ctx is None:
            msg = str(last_err)
            log(site, "браузер так и не открылся: " + msg)
            if "in use" in msg.lower() or "user data directory" in msg.lower() or "already" in msg.lower() or "closed" in msg.lower():
                tell(f"🛑 [E-WK-02] {site.upper()}: браузер закрылся при запуске. Подожди 10 секунд и запусти снова; если не поможет — закрой все окна Chrome этого робота.")
            else:
                tell(f"🛑 [E-WK-01] {site.upper()}: браузер не запустился. {msg[:300]}")
            return
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            stealth(page)
            try: page.goto(cfg["url"], wait_until="domcontentloaded")
            except Exception: pass
            told, start = False, time.time()
            while not is_ready(site, page):                      # ждём, пока ты войдёшь вручную (QR / код из СМС)
                if page.is_closed(): log(site, "окно закрыто до входа"); return
                if blocked(page): tell(f"🛑 [E-WK-04] {site.upper()}: капча/блокировка. Робот остановлен."); return
                if not told: tell(f"🔐 {site.upper()}: открой окно браузера и войди в аккаунт. Жду 10 минут."); told = True
                if time.time() - start > 600: tell(f"⏱ [E-WK-03] {site.upper()}: вход не выполнен, робот остановлен."); return
                time.sleep(3)
            set_ok(site, True); tell(f"✅ {site.upper()}: робот работает.")
            while True:
                try:
                    if page.is_closed():
                        tell(f"🛑 [E-WK-05] {site.upper()}: окно браузера закрыто, робот остановлен."); return
                    if blocked(page):
                        set_ok(site, False); tell(f"🛑 [E-WK-04] {site.upper()}: капча/блокировка. Робот остановлен, реши капчу вручную и запусти снова."); return
                    set_ok(site, True)
                    if site == "avito":
                        scan_avito(page, own_sent, seen)
                    else:
                        items = page.locator(cfg["unread"]).all()[:3]
                        if not items and not dumped:
                            try:
                                page.screenshot(path=f"debug_{site}.png")
                                open(f"debug_{site}.html", "w", encoding="utf-8").write(page.content())
                                log(site, f"селекторы ничего не нашли — сохранил debug_{site}.html/.png")
                            except Exception: pass
                            dumped = True
                        for item in items:
                            try:
                                name = item.locator(cfg["name"]).first.inner_text(timeout=2000).strip() or "Клиент"
                                ext_id = name
                                item.click(timeout=3000); time.sleep(2)
                                msgs = page.locator(cfg["msg"]).all()
                                text = msgs[-1].inner_text().strip() if msgs else ""
                                if not text: continue
                                if text in own_sent: own_sent.discard(text); continue
                                log(site, f"входящее от {name}: {text[:100]}")
                                api("POST", "/api/worker/incoming", json={"platform": site, "ext_id": ext_id, "name": name, "text": text})
                            except Exception as e:
                                log(site, f"чтение чата: {e}"); continue
                    if site in ("whatsapp", "max"):
                        r = api("GET", "/api/worker/outbox", params={"platform": site}); done = []
                        for m in (r.json() if r and r.status_code == 200 else []):
                            try:
                                page.locator(f"text={m['ext_id']}").first.click(timeout=5000); time.sleep(2)
                                box = page.locator("footer div[contenteditable='true'], textarea, div[contenteditable='true']").last
                                box.click(); box.fill(m["text"]); time.sleep(0.5); box.press("Enter")
                                own_sent.add(m["text"]); done.append(m["id"]); time.sleep(3)
                            except Exception as e: log(site, f"отправка: {e}")
                        if done: api("POST", "/api/worker/sent", json={"ids": done})
                        process_statuses(site, page)
                except Exception as e:
                    log(site, f"ошибка цикла: {e}\n{traceback.format_exc()}")
                time.sleep(random.uniform(10, 15))
        finally:
            try: ctx.close()
            except Exception: pass

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in SITES: sys.exit("py worker.py avito|cian|whatsapp|max")
    site = sys.argv[1]
    try:
        run(site)
    except Exception:
        tb = traceback.format_exc()
        log(site, tb)
        tell(f"🛑 [E-WK-08] {site.upper()}: робот упал.\n{tb[-500:]}")
        sys.exit(1)
