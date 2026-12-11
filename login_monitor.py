"""
Login + dashboard load-time monitor -> Telegram.

Every run: opens your tool in a headless browser, logs in, measures
  1) login time     (click Login -> URL leaves the login page)
  2) dashboard time (login done -> key dashboard element visible)
and sends the result to a Telegram chat.

SETUP
  pip install playwright requests
  playwright install --with-deps chromium

  Telegram:
    1. In Telegram, message @BotFather -> /newbot -> copy the bot token.
    2. Send any message to your new bot (or add it to a group).
    3. Open https://api.telegram.org/bot<TOKEN>/getUpdates and copy "chat":{"id": ...}

  Set these environment variables (e.g. in a .env file you source in cron):
    APP_URL            login page URL, e.g. https://app.example.com/login
    APP_USER           test account username / email
    APP_PASS           test account password
    USER_SELECTOR      CSS selector of the username box   (default: input[type=email], input[name=username])
    PASS_SELECTOR      CSS selector of the password box   (default: input[type=password])
    LOGIN_BTN_SELECTOR CSS selector of the login button   (default: button[type=submit])
    TASKBOARD_URL      taskboard page, full URL or path (e.g. /tasks)        (optional)
    TASKBOARD_SELECTOR element visible once the taskboard has loaded         (optional)
    DASHBOARD_SELECTOR CSS selector of something that only appears when the
                       dashboard has really loaded (a chart, table, widget)
    WA_PHONE           WhatsApp number with country code, e.g. +919876543210  (CallMeBot)
    WA_APIKEY          apikey from the CallMeBot WhatsApp bot
    TG_BOT_TOKEN       Telegram bot token   (optional if WhatsApp is set)
    TG_CHAT_ID         Telegram chat id     (optional if WhatsApp is set)
    SLOW_THRESHOLD     seconds; above this the message is marked slow (default 5)
    ALERT_ONLY         "1" = only send when slow/failed, "0" = send every run (default 0)

SCHEDULE (every 10 min, Linux cron):
  */10 * * * * python3 /path/to/folder/login_monitor.py >> /path/to/folder/monitor.log 2>&1
  (The .env file in the same folder is loaded automatically.)
"""

import csv
import os
import time
from urllib.parse import urljoin, urlparse
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# Load settings from a .env file next to this script (KEY=value per line).
_HERE = os.path.dirname(os.path.abspath(__file__))
_ENV_FILE = os.path.join(_HERE, ".env")
if os.path.exists(_ENV_FILE):
    with open(_ENV_FILE, encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
os.chdir(_HERE)  # so monitor_results.csv is saved next to the script

def env(key, default=None):
    # Treat empty values (e.g. an unset GitHub secret) as missing.
    return os.environ.get(key) or default

APP_URL = (env("APP_URL") or "").strip()
if APP_URL and "://" not in APP_URL:      # allow "atom.vider.in" without https://
    APP_URL = "https://" + APP_URL
if APP_URL and urlparse(APP_URL).path in ("", "/"):   # bare domain -> its login page
    APP_URL = APP_URL.rstrip("/") + env("LOGIN_PATH", "/login")
APP_USER = env("APP_USER")
APP_PASS = env("APP_PASS")
USER_SEL = env("USER_SELECTOR", "input[type=email], input[name=username], input[name=email]")
PASS_SEL = env("PASS_SELECTOR", "input[type=password]")
BTN_SEL = env("LOGIN_BTN_SELECTOR", "button[type=submit]")
DASH_SEL = env("DASHBOARD_SELECTOR", "main")
TASK_URL = env("TASKBOARD_URL")            # full URL or path, e.g. /tasks
TASK_SEL = env("TASKBOARD_SELECTOR")       # element visible once the taskboard has loaded
# Vider Connect: open this ATOM page, click the launch button, time the new tab
CONNECT_ON = env("CHECK_CONNECT", "1") == "1"
CONNECT_PAGE = env("CONNECT_PAGE", "/vider-connect/chats")
CONNECT_BTN = env("CONNECT_BUTTON", 'button:has-text("Launch Vider Connect")')
CONNECT_SEL = env("CONNECT_SELECTOR", '#new-message-btn, h2:has-text("Inbox")')
TG_TOKEN = env("TG_BOT_TOKEN")
TG_CHAT = env("TG_CHAT_ID")
SLOW = float(env("SLOW_THRESHOLD", "5"))
ALERT_ONLY = env("ALERT_ONLY", "0") == "1"
TIMEOUT_MS = 60_000
TZ = ZoneInfo("Asia/Kolkata")


WA_PHONE = env("WA_PHONE")      # your WhatsApp number with country code, e.g. +919876543210
WA_APIKEY = env("WA_APIKEY")    # apikey received from the CallMeBot WhatsApp bot


def send_telegram(text: str) -> None:
    # TG_CHAT_ID may hold several chats separated by commas (e.g. you + a group)
    failed = []
    chats = [c.strip() for c in (TG_CHAT or "").split(",") if c.strip()]
    print(f"INFO sending to {len(chats)} Telegram chat(s):", ", ".join(c[:5] + "…" for c in chats))
    for chat in chats:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": chat, "text": text},
                timeout=20,
            )
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            failed.append(f"{chat[:4]}…: {e}")
    if failed:
        raise RuntimeError("; ".join(failed))


def send_whatsapp(text: str) -> None:
    r = requests.get(
        "https://api.callmebot.com/whatsapp.php",
        params={"phone": WA_PHONE, "text": text, "apikey": WA_APIKEY},
        timeout=30,
    )
    r.raise_for_status()


def notify(text: str) -> None:
    sent = False
    if WA_PHONE and WA_APIKEY:
        try:
            send_whatsapp(text)
            sent = True
        except Exception as e:  # noqa: BLE001
            print("WhatsApp send failed:", e)
    if TG_TOKEN and TG_CHAT:
        try:
            send_telegram(text)
            sent = True
        except Exception as e:  # noqa: BLE001
            print("Telegram send failed:", e)
    if not sent:
        raise SystemExit("No message sent: set WA_PHONE + WA_APIKEY and/or TG_BOT_TOKEN + TG_CHAT_ID")


def _err(e: Exception) -> str:
    if isinstance(e, PWTimeout):
        return "Timeout: " + str(e).splitlines()[0][:120]
    return f"{type(e).__name__}: {(str(e).splitlines() or [''])[0][:120]}"


def _debug(page, label: str) -> None:
    try:
        print(f"DEBUG {label} url:", page.url.split("?")[0])
        print(f"DEBUG {label} text:", page.inner_text("body")[:600].replace("\n", " | "))
    except Exception:  # noqa: BLE001
        pass


def _dismiss_popups_until(page, target, timeout_s: float = 60) -> None:
    """Close promo pop-ups (Escape / close buttons, never 'Request') until target is visible."""
    close = page.locator(
        '[aria-label*="close" i], [aria-label*="dismiss" i], button:has-text("×"), '
        'button:has-text("✕"), button:has-text("Close"), button:has-text("Maybe later"), '
        'button:has-text("Skip"), button:has-text("Not now"), button:has-text("Later"), '
        '.MuiDialog-root button:has(svg[data-testid="CloseIcon"]), [data-testid="CloseIcon"]'
    )
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            if target.is_visible():
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            page.keyboard.press("Escape")
            for i in range(min(close.count(), 5)):
                el = close.nth(i)
                txt = (el.inner_text(timeout=500) or "").lower()
                if el.is_visible() and "request" not in txt:
                    el.click(timeout=1000)
                    print("closed a pop-up")
                    break
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(1000)
    target.wait_for(state="visible", timeout=1000)  # raises a clear timeout


def measure() -> dict:
    r = {"login": None, "dashboard": None, "taskboard": None, "connect": None, "errors": []}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()
        try:
            # 1) Login + dashboard (everything else depends on this)
            try:
                page.goto(APP_URL, timeout=TIMEOUT_MS, wait_until="domcontentloaded")
                page.fill(USER_SEL, APP_USER)
                page.fill(PASS_SEL, APP_PASS)
                login_url = page.url
                t0 = time.perf_counter()
                page.click(BTN_SEL)
                page.wait_for_url(lambda u: u != login_url, timeout=TIMEOUT_MS)
                t1 = time.perf_counter()
                r["login"] = t1 - t0
                page.wait_for_selector(DASH_SEL, state="visible", timeout=TIMEOUT_MS)
                r["dashboard"] = time.perf_counter() - t1
                try:  # show which account is being used (partly hidden)
                    u = APP_USER or ""
                    print(f"INFO login email: {u[:7]}...{u[-10:]} | greeting:",
                          page.locator(DASH_SEL).first.inner_text(timeout=2000)[:60])
                except Exception:  # noqa: BLE001
                    pass
            except Exception as e:  # noqa: BLE001
                r["errors"].append("Login/Dashboard " + _err(e))
                _debug(page, "login")
                return r

            # 2) Taskboard
            if TASK_URL and TASK_SEL:
                try:
                    t2 = time.perf_counter()
                    page.goto(urljoin(APP_URL, TASK_URL), timeout=TIMEOUT_MS, wait_until="commit")
                    page.wait_for_selector(TASK_SEL, state="visible", timeout=TIMEOUT_MS)
                    r["taskboard"] = time.perf_counter() - t2
                except Exception as e:  # noqa: BLE001
                    r["errors"].append("Taskboard " + _err(e))
                    _debug(page, "taskboard")

            # 3) Vider Connect: click "Launch Vider Connect", time the new tab
            if CONNECT_ON:
                try:
                    # Go back to ATOM home, then click "Vider Connect" in the menu (like a user)
                    page.goto(urljoin(APP_URL, env("HOME_PAGE", "/home")), timeout=TIMEOUT_MS, wait_until="domcontentloaded")
                    page.wait_for_selector(DASH_SEL, state="visible", timeout=TIMEOUT_MS)
                    menu = page.locator(f'a[href="{CONNECT_PAGE}"], a:has-text("Vider Connect")').first
                    menu.wait_for(state="visible", timeout=TIMEOUT_MS)
                    menu.click()
                    page.wait_for_url(f"**{CONNECT_PAGE}*", timeout=TIMEOUT_MS)
                    btn = page.locator(CONNECT_BTN).first
                    _dismiss_popups_until(page, btn)
                    t3 = time.perf_counter()
                    with context.expect_page(timeout=TIMEOUT_MS) as new_tab:
                        btn.click()
                    connect = new_tab.value
                    connect.wait_for_selector(CONNECT_SEL, state="visible", timeout=TIMEOUT_MS)
                    r["connect"] = time.perf_counter() - t3
                except Exception as e:  # noqa: BLE001
                    r["errors"].append("Vider Connect " + _err(e))
                    for pg in context.pages[1:] or [page]:
                        _debug(pg, "connect")
                    try:
                        print("DEBUG connect buttons:", page.evaluate(
                            "[...document.querySelectorAll('button,[role=button],a')]"
                            ".filter(e=>e.offsetParent).map(e=>(e.innerText||e.getAttribute('aria-label')||'').trim().slice(0,40))"
                            ".filter(Boolean).slice(-25)"))
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            browser.close()
    return r


def log_csv(now: str, r: dict) -> None:
    new = not os.path.exists("monitor_results.csv")
    rnd = lambda v: "" if v is None else round(v, 2)
    with open("monitor_results.csv", "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "login_s", "dashboard_s", "taskboard_s", "connect_s", "errors"])
        w.writerow([now, rnd(r["login"]), rnd(r["dashboard"]), rnd(r["taskboard"]),
                    rnd(r["connect"]), " ; ".join(r["errors"])])


def main() -> None:
    now = datetime.now(TZ).strftime("%d-%b %H:%M")
    r = measure()
    log_csv(now, r)

    fmt = lambda s: "-" if s is None else f"{s:.1f}s"
    parts = [("Login", r["login"]), ("Dashboard", r["dashboard"])]
    if TASK_URL and TASK_SEL:
        parts.append(("Taskboard", r["taskboard"]))
    if CONNECT_ON:
        parts.append(("Vider Connect", r["connect"]))

    if r["errors"]:
        icon, problem = "🔴", True
    elif any((v or 0) > SLOW for _, v in parts):
        icon, problem = "🟠", True
    else:
        icon, problem = "✅", False

    lines = [f"{icon} ATOM check | {now}"]
    lines += [f"{name}: {fmt(v)}" + (" ⚠️" if v is not None and v > SLOW else "") for name, v in parts]
    lines += r["errors"]
    msg = "\n".join(lines)

    print(msg)
    if problem or not ALERT_ONLY:
        notify(msg)


if __name__ == "__main__":
    main()
