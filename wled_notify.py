"""Local WLED notifications. Uses application IDs, window geometry and unread counters."""

import asyncio
import json
import logging
import logging.handlers
import os
import queue
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import psutil
import win32api
import win32event
import win32evtlog as evt
import win32gui
import win32process
from websockets.asyncio.client import connect

COLORS = {"telegram": (0, 125, 255), "discord": (145, 25, 255), "grafana": (255, 60, 0)}

LOG = "Microsoft-Windows-PushNotification-Platform/Operational"
q = queue.Queue(10)
folder = Path(os.environ["LOCALAPPDATA"]) / "WledNotify"
folder.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[
        logging.handlers.RotatingFileHandler(
            folder / "status.log", maxBytes=64000, backupCount=1, encoding="utf8"
        )
    ],
)
logging.getLogger("websockets").setLevel(logging.WARNING)

import ctypes
import urllib.request

import pystray
from PIL import Image

settings = folder / "settings.json"
paused = threading.Event()
closing = threading.Event()
finished = threading.Event()
HOST = ""
SEGMENT = ""
PIXELS = range(2)


def load_config():
    global HOST, SEGMENT, PIXELS
    if not settings.exists():
        settings.write_text(
            json.dumps(dict(host="wled.local", segment="", first_led=0), indent=2)
        )
        import subprocess

        subprocess.Popen(["notepad.exe", str(settings)])
        return False
    cfg = json.loads(settings.read_text(encoding="utf-8-sig"))
    HOST = cfg["host"].strip()
    SEGMENT = cfg.get("segment", "")
    start = cfg["first_led"]
    if not re.fullmatch(r"[A-Za-z0-9.-]+", HOST) or type(start) != int or start < 0:
        raise ValueError("Check host and first_led")
    PIXELS = range(start, start + 2)
    return True


HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def command(payload):
    req = urllib.request.Request(
        "http://" + HOST + "/json/state",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with HTTP.open(req, timeout=1.5) as response:
        if not json.load(response).get("success"):
            raise RuntimeError("WLED rejected command")


def tint(base, app):
    # Match the configured 2.2 gamma power budget of each pixel.
    energy = sum((v / 255) ** 2.2 for v in base)
    if energy < 0.15:
        return COLORS[app]
    if energy > 2.65:
        energy = 2.65
    blue = min(1.0, energy / 1.48)
    green = min(1.0, energy - blue)
    red = max(0.0, energy - blue - green)
    channels = {
        "telegram": (red, green, blue),
        "discord": (green, red, blue),
        "grafana": (blue, green, red),
    }[app]
    return [round(255 * v ** (1 / 2.2)) for v in channels]


hold = threading.Event()
marker = folder / "telegram-hold"


def set_count(count):
    if (count > 1) == hold.is_set():
        return
    if count > 1:
        hold.set()
    else:
        hold.clear()
    enqueue("sync")


async def signal(app):
    owned = marker.exists()
    if app == "sync" and not owned and not hold.is_set():
        return "idle"
    async with connect(f"ws://{HOST}/ws", open_timeout=2, close_timeout=0.5) as w:
        data = json.loads(await asyncio.wait_for(w.recv(), 2))
        info = data["info"]
        state = data["state"]
        if (
            info.get("live")
            or not state["on"]
            or state["lor"]
            or info["leds"]["count"] < PIXELS.stop
        ):
            return "skipped (off, busy or layout changed)"
        zone = next(
            (
                s
                for s in state["seg"]
                if (not SEGMENT or s.get("n") == SEGMENT)
                and s["on"]
                and s["start"] <= PIXELS.start
                and s["stop"] >= PIXELS.stop
            ),
            None,
        )
        if zone and owned and marker.read_text() != str(zone["id"]):
            return "skipped (zone changed)"
        if (
            not zone
            or (zone["frz"] and not owned)
            or zone["rev"]
            or zone["mi"]
            or zone["grp"] != 1
            or zone["spc"]
            or zone["of"]
        ):
            return "skipped (zone unavailable)"
        if owned and not zone["frz"]:
            marker.unlink(missing_ok=True)
            owned = False
        if app == "sync" and not hold.is_set():
            if owned:
                await asyncio.to_thread(
                    command, {"tt": 0, "seg": [{"id": zone["id"], "frz": False}]}
                )
                marker.unlink(missing_ok=True)
            return "released"
        if owned and hold.is_set() and app in ("sync", "telegram"):
            return "holding"
        base = [zone["col"][0][:3]] * 2
        if zone["fx"] and not owned:
            await w.send('{"lv":true}')
            for _ in range(6):
                packet = await asyncio.wait_for(w.recv(), 1.5)
                if isinstance(packet, bytes):
                    break
            if (
                not isinstance(packet, bytes)
                or packet[:2] != bytes([76, 1])
                or len(packet) != 2 + 3 * info["leds"]["count"]
            ):
                raise ValueError("unexpected frame")
            base = [list(packet[2 + i * 3 : 5 + i * 3]) for i in PIXELS]
    idx = PIXELS.start - zone["start"]

    def write(colors):
        command(
            {
                "tt": 0,
                "seg": [
                    {
                        "id": zone["id"],
                        "frz": True,
                        "i": [idx, colors[0], idx + 1, colors[1]],
                    }
                ],
            }
        )

    blue = [tint(c, "telegram") for c in base]
    if not owned:
        marker.write_text(str(zone["id"]))
    if hold.is_set() and app in ("sync", "telegram"):
        await asyncio.to_thread(write, blue)
        return "latched"
    if app == "sync":
        marker.unlink(missing_ok=True)
        return "idle"
    active = [tint(c, app.removeprefix("test-")) for c in base]
    pause = blue if hold.is_set() else base
    try:
        for cols, seconds in [(active, 0.38), (pause, 0.23), (active, 0.48)]:
            await asyncio.to_thread(write, cols)
            await asyncio.sleep(seconds)
    finally:
        for attempt in range(4):
            try:
                if hold.is_set():
                    await asyncio.to_thread(write, blue)
                else:
                    await asyncio.to_thread(
                        command, {"tt": 0, "seg": [{"id": zone["id"], "frz": False}]}
                    )
                    marker.unlink(missing_ok=True)
                break
            except Exception:
                if attempt == 3:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))
    return "sent"


def identify(xml):
    values = {
        n.get("Name"): n.text or ""
        for n in ET.fromstring(xml).findall(".//{*}EventData/{*}Data")
    }
    app = values.get("AppUserModelId", "").lower()
    if app == "com.squirrel.discord.discord":
        return "discord"
    if app.startswith(
        (
            "telegram.telegramdesktop",
            "ayugram.",
            "telegramdesktop_",
            "telegrammessengerllp.telegramdesktop",
        )
    ):
        return "telegram"


def enqueue(app):
    if app and not q.full():
        q.put_nowait((time.monotonic(), app))


def toasts():
    def callback(reason, ctx, event):
        try:
            if reason == evt.EvtSubscribeActionDeliver:
                enqueue(identify(evt.EvtRender(event, evt.EvtRenderEventXml)))
            else:
                logging.warning("event subscription interrupted")
        except Exception:
            logging.exception("event")
        return 0

    sub = evt.EvtSubscribe(
        LOG,
        evt.EvtSubscribeToFutureEvents,
        Callback=callback,
        Query="*[System[EventID=3153]]",
    )
    return sub, callback


def unread(title):
    # AyuGram appends the unread count after the account label.
    match = re.search(r"\s\((\d+)\)$", title.rstrip(" \u200e\u200f"))
    return int(match[1]) if match else 0


def increased(previous, current):
    return any(
        key in previous and value > previous[key] for key, value in current.items()
    )


def listen():
    mutex = win32event.CreateMutex(None, False, "Local\\WledNotify")
    if win32api.GetLastError() == 183:
        return
    try:
        subscription = toasts()
    except Exception:
        logging.warning("Windows toast subscription unavailable")

    def stop(icon):
        closing.set()
        enqueue("quit")
        finished.wait(4)
        icon.stop()

    def toggle(icon, item):
        if paused.is_set():
            paused.clear()
        else:
            paused.set()
            hold.clear()
            enqueue("sync")
        icon.update_menu()

    def test(app):
        def run(icon, item):
            if not paused.is_set():
                enqueue(app)

        return run

    def open_settings():
        import subprocess

        subprocess.Popen(["notepad.exe", str(settings)])

    menu = pystray.Menu(
        pystray.MenuItem(
            "Открыть WLED", lambda: os.startfile("http://" + HOST + "/"), default=True
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Тест Telegram",
            test("test-telegram"),
            enabled=lambda item: not paused.is_set(),
        ),
        pystray.MenuItem(
            "Тест Discord", test("discord"), enabled=lambda item: not paused.is_set()
        ),
        pystray.MenuItem("Пауза", toggle, checked=lambda item: paused.is_set()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Настройки · JSON", open_settings),
        pystray.MenuItem("Журнал", lambda: os.startfile(str(folder / "status.log"))),
        pystray.MenuItem("Выход", stop),
    )
    icon = pystray.Icon(
        "WLED Notify",
        Image.open(Path(__file__).parent / "assets/icon.png"),
        "WLED Notify",
        menu,
    )
    threading.Thread(target=icon.run, daemon=True).start()
    logging.info("Ready")
    last = {}

    def worker():
        while True:
            try:
                stamp, app = q.get(timeout=15)
            except queue.Empty:
                app = "sync"
            if closing.is_set():
                hold.clear()
                try:
                    asyncio.run(signal("sync"))
                finally:
                    finished.set()
                return
            if paused.is_set() and app != "sync":
                continue
            if app != "sync" and (
                time.monotonic() - stamp > 4 or stamp - last.get(app, -10) < 3
            ):
                continue
            last[app] = time.monotonic()
            try:
                result = asyncio.run(signal(app))
                if result not in ("idle", "holding"):
                    logging.info("%s %s", app, result)
            except Exception:
                logging.exception("WLED")

    threading.Thread(target=worker, daemon=True).start()
    # Telegram's native Qt notification windows. Reject menus, shadows and tooltips.
    previous = None
    counters = {}
    missing = 0
    while True:
        if closing.is_set():
            finished.wait(5)
            return
        visible = set()
        current = {}

        def visit(h, _):
            try:
                ex = win32gui.GetWindowLong(h, -20)
                if not win32gui.IsWindowVisible(h) and not ex & 0x100:
                    return
                cls = win32gui.GetClassName(h)
                if (
                    not cls.startswith("Qt")
                    or "QWindow" not in cls
                    or "Popup" in cls
                    or "ToolTip" in cls
                ):
                    return
                pid = win32process.GetWindowThreadProcessId(h)[1]
                if psutil.Process(pid).name().lower() not in (
                    "ayugram.exe",
                    "telegram.exe",
                ):
                    return
                if ex & 0x100 and not ex & 0x80:
                    current[(pid, h)] = unread(win32gui.GetWindowText(h))
                    return
                if not ex & 8:
                    return
                l, t, r, b = win32gui.GetWindowRect(h)
                if not (
                    220 <= r - l <= 850
                    and 54 <= b - t <= 320
                    and r - l >= 1.8 * (b - t)
                ):
                    return
                visible.add(h)
            except Exception:
                pass

        win32gui.EnumWindows(visit, None)
        if current and not counters:
            logging.info("Telegram counter attached")
        missing = 0 if current else missing + 1
        if not paused.is_set() and (current or missing == 6):
            set_count(max(current.values(), default=0))
            if previous is None and marker.exists() and not hold.is_set():
                enqueue("sync")
        if increased(counters, current) and not hold.is_set():
            logging.info("AyuGram unread increase")
            enqueue("telegram")
        elif previous is not None and visible - previous:
            enqueue("telegram")
        counters.update(current)
        if len(counters) > 40:
            counters = current
        previous = visible
        time.sleep(0.5)


if __name__ == "__main__":
    try:
        if load_config():
            listen()
    except Exception as exc:
        logging.exception("Startup failed")
        ctypes.windll.user32.MessageBoxW(0, str(exc), "WLED Notify", 16)
