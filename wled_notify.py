"""Local WLED notifications. Uses application IDs, window geometry and unread counters."""

import asyncio
import colorsys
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
PIXELS = range(3)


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
    PIXELS = range(start, start + 3)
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
    """Rotate each pixel independently, at full HSV value."""
    hue, saturation, value = colorsys.rgb_to_hsv(*(c / 255 for c in base))
    if saturation < 0.1 or value == 0:
        hue, saturation, _ = colorsys.rgb_to_hsv(*(c / 255 for c in COLORS[app]))
    else:
        degrees = {"telegram": 180, "discord": 255, "grafana": 105}[app]
        hue = (hue + degrees / 360) % 1
        saturation = max(saturation, 0.60)
    return [round(255 * c) for c in colorsys.hsv_to_rgb(hue, saturation, 1.0)]


def blend(start, end, t):
    """Smoothstep in linear light to avoid a dip between complementary colors."""
    a = t * t * (3 - 2 * t)
    return [
        [
            round(((1 - a) * u**2.2 + a * v**2.2) ** (1 / 2.2))
            for u, v in zip(left, right)
        ]
        for left, right in zip(start, end)
    ]


held_base = None
hold = threading.Event()
marker = folder / "telegram-hold"


def set_count(count):
    if (count > 0) == hold.is_set():
        return
    if count > 0:
        hold.set()
    else:
        hold.clear()
    enqueue("sync")


async def signal(app):
    global held_base
    owned = marker.exists()
    if app == "sync" and not owned and not hold.is_set():
        return "idle"
    async with connect(f"ws://{HOST}/ws", open_timeout=4, close_timeout=0.5) as w:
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
        base = [zone["col"][0][:3]] * len(PIXELS)
        current = base
        if not owned:
            held_base = None
        elif zone["fx"] and held_base is not None:
            base = held_base
        if (
            owned
            and hold.is_set()
            and app in ("sync", "telegram")
            and base == held_base
        ):
            return "holding"
        if owned or zone["fx"]:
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
            current = [list(packet[2 + i * 3 : 5 + i * 3]) for i in PIXELS]
            if not owned:
                base = current
    idx = PIXELS.start - zone["start"]

    def write(colors):
        command(
            {
                "tt": 0,
                "seg": [
                    {
                        "id": zone["id"],
                        "frz": True,
                        "i": [idx, *colors],
                    }
                ],
            }
        )

    async def fade(target):
        nonlocal current
        if current == target:
            return
        start = current
        began = time.monotonic()
        for step in range(1, 17):
            t = min(1.0, max(step / 16, (time.monotonic() - began) / 0.65))
            frame = blend(start, target, t)
            if frame != current:
                await asyncio.to_thread(write, frame)
                current = frame
            if t >= 1:
                break
            await asyncio.sleep(max(0, began + step * 0.65 / 16 - time.monotonic()))

    telegram_colors = [tint(c, "telegram") for c in base]
    if not owned:
        marker.write_text(str(zone["id"]))
    try:
        if app != "sync" and not (app == "telegram" and hold.is_set()):
            active = [tint(c, app.removeprefix("test-")) for c in base]
            await fade(active)
            await asyncio.sleep(0.85)
    finally:
        for attempt in range(4):
            try:
                if hold.is_set():
                    await fade(telegram_colors)
                    held_base = base
                else:
                    await fade(base)
                    await asyncio.to_thread(
                        command, {"tt": 0, "seg": [{"id": zone["id"], "frz": False}]}
                    )
                    held_base = None
                    marker.unlink(missing_ok=True)
                break
            except Exception:
                if attempt == 3:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))
    if app == "sync":
        return "latched" if hold.is_set() else "released"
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
