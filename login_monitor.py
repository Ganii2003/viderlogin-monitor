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
from urllib.parse import urljoin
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

APP_URL = env("APP_URL")
APP_USER = env("APP_USER")
APP_PASS = env("APP_PASS")
USER_SEL = env("USER_SELECTOR", "input[type=email], input[name=username], input[name=email]")
PASS_SEL = env("PASS_SELECTOR", "input[type=password]")
BTN_SEL = env("LOGIN_BTN_SELECTOR", "button[type=submit]")
DASH_SEL = env("DASHBOARD_SELECTOR", "main")
TASK_URL = env("TASKBOARD_URL")            # full URL or path, e.g. /tasks
TASK_SEL = env("TASKBOARD_SELECTOR")       # element visible once the taskboard has loaded
TG_TOKEN = env("TG_BOT_TOKEN")
TG_CHAT = env("TG_CHAT_ID")
SLOW = float(env("SLOW_THRESHOLD", "5"))
ALERT_ONLY = env("ALERT_ONLY", "0") == "1"
TIMEOUT_MS = 60_000
TZ = ZoneInfo("Asia/Kolkata")


WA_PHONE = env("WA_PHONE")      # your WhatsApp number with country code, e.g. +919876543210
WA_APIKEY = env("WA_APIKEY")    # apikey received from the CallMeBot WhatsApp bot


def send_telegram(text: str) -> None:
    r = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT, "text": text},
        timeout=20,
    )
    r.raise_for_status()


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


def measure() -> dict:
    result = {"login": None, "dashboard": None, "taskboard": None, "error": None}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context().new_page()
        try:
            page.goto(APP_URL, timeout=TIMEOUT_MS, wait_until="domcontentloaded")
            page.fill(USER_SEL, APP_USER)
            page.fill(PASS_SEL, APP_PASS)
            login_url = page.url

            t0 = time.perf_counter()
            page.click(BTN_SEL)
            # Login is "done" when we navigate away from the login page.
            page.wait_for_url(lambda u: u != login_url, timeout=TIMEOUT_MS)
            t1 = time.perf_counter()
            result["login"] = t1 - t0

            # Dashboard is "loaded" when the key element is visible.
            page.wait_for_selector(DASH_SEL, state="visible", timeout=TIMEOUT_MS)
            result["dashboard"] = time.perf_counter() - t1

            # Taskboard: open it and wait for its key element.
            if TASK_URL and TASK_SEL:
                url = urljoin(APP_URL, TASK_URL)
                t2 = time.perf_counter()
                page.goto(url, timeout=TIMEOUT_MS, wait_until="commit")
                page.wait_for_selector(TASK_SEL, state="visible", timeout=TIMEOUT_MS)
                result["taskboard"] = time.perf_counter() - t2
        except PWTimeout as e:
            result["error"] = "Timeout: " + str(e).splitlines()[0][:150]
            try:  # debug info for the GitHub log
                print("DEBUG url:", page.url)
                print("DEBUG text:", page.inner_text("body")[:600].replace("\n", " | "))
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            result["error"] = f"{type(e).__name__}: {str(e)[:150]}"
        finally:
            browser.close()
    return result


def log_csv(now: str, r: dict) -> None:
    new = not os.path.exists("monitor_results.csv")
    rnd = lambda v: "" if v is None else round(v, 2)
    with open("monitor_results.csv", "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "login_s", "dashboard_s", "taskboard_s", "error"])
        w.writerow([now, rnd(r["login"]), rnd(r["dashboard"]), rnd(r["taskboard"]), r["error"] or ""])


def main() -> None:
    now = datetime.now(TZ).strftime("%d-%b %H:%M")
    r = measure()
    log_csv(now, r)

    fmt = lambda s: "-" if s is None else f"{s:.1f}s"
    parts = [("Login", r["login"]), ("Dashboard", r["dashboard"])]
    if TASK_URL and TASK_SEL:
        parts.append(("Taskboard", r["taskboard"]))

    if r["error"]:
        icon, problem = "🔴", True
    elif any((v or 0) > SLOW for _, v in parts):
        icon, problem = "🟠", True
    else:
        icon, problem = "✅", False

    lines = [f"{icon} ATOM check | {now}"]
    lines += [f"{name}: {fmt(v)}" + (" ⚠️" if v is not None and v > SLOW else "") for name, v in parts]
    if r["error"]:
        lines.append(r["error"])
    msg = "\n".join(lines)

    print(msg)
    if problem or not ALERT_ONLY:
        notify(msg)


if __name__ == "__main__":
    main()
