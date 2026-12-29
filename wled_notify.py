"""Local WLED notifications. Uses application IDs, window geometry and unread counters."""

import asyncio
import colorsys
import json
import logging
import logging.handlers
import os
import queue
import re
import socket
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


DEFAULTS = {
    "led_count": 3,
    "brightness": 100,
    "dark_brightness": 100,
    "fade_ms": 1200,
    "dwell_ms": 850,
}
options = DEFAULTS.copy()
LIMITS = {
    "led_count": (1, 20),
    "brightness": (1, 100),
    "dark_brightness": (1, 100),
    "fade_ms": (250, 3000),
    "dwell_ms": (100, 3000),
}


def read_options(cfg):
    values = DEFAULTS.copy()
    for key, (low, high) in LIMITS.items():
        val = cfg.get(key, values[key])
        if type(val) is not int or not low <= val <= high:
            raise ValueError(f"{key}: {low}–{high}")
        values[key] = val
    return values


def save_options(changes):
    cfg = json.loads(settings.read_text(encoding="utf-8-sig"))
    cfg.update(changes)
    values = read_options(cfg)
    tmp = settings.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf8")
    tmp.replace(settings)
    options.update(values)
    enqueue("sync")


def tuning_menu():
    def apply(changes):
        def choose(icon, item):
            try:
                if "led_count" in changes:
                    available = capacity(read_state()["state"]["seg"])
                    if changes["led_count"] > available:
                        icon.notify(
                            f"В сегменте доступно диодов: {available}", "WLED Notify"
                        )
                        return
                save_options(changes)
            except Exception:
                logging.exception("Cannot save settings")
                icon.notify("Не удалось сохранить настройки", "WLED Notify")
            icon.update_menu()

        return choose

    def group(key, label, values):
        def fmt(v):
            if key == "led_count":
                return str(v)
            if key.endswith("_ms"):
                return (f"{v / 1000:g} с").replace(".", ",")
            return f"{v} %"

        def item(value):
            return pystray.MenuItem(
                fmt(value),
                apply({key: value}),
                checked=lambda _: options[key] == value,
                radio=True,
            )

        return pystray.MenuItem(
            lambda _: f"{label}   ·   {fmt(options[key])}",
            pystray.Menu(*(item(v) for v in values)),
        )

    levels = (1, 5, 10, 15, 20, 25, 30, 40, 50, 60, 70, 80, 90, 100)
    return pystray.Menu(
        group("brightness", "Яркость на фоне", levels),
        group("dark_brightness", "Яркость в темноте", levels),
        group("led_count", "Количество диодов", range(1, 21)),
        pystray.Menu.SEPARATOR,
        group(
            "fade_ms",
            "Плавный переход",
            (300, 500, 650, 800, 1000, 1200, 1500, 2000, 2500, 3000),
        ),
        group("dwell_ms", "Пауза на пике", (250, 500, 850, 1000, 1500, 2000, 3000)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Сбросить эти настройки", apply(DEFAULTS)),
    )


async def animate(start, target, write):
    if start == target:
        return
    duration = options["fade_ms"] / 1000
    began = time.monotonic()
    previous = start
    while True:
        elapsed = time.monotonic() - began
        t = min(1.0, elapsed / duration)
        frame = target if t >= 1 else blend(start, target, t)
        if frame != previous:
            write(frame)
            previous = frame
        if t >= 1:
            return
        deadline = began + min(duration, (int(elapsed * 40) + 1) / 40)
        await asyncio.sleep(max(0, deadline - time.monotonic()))


async def release_zone(zone_id):
    # Allow queued UDP frames to drain before the final HTTP unfreeze.
    await asyncio.sleep(0.15)
    for _ in range(3):
        await asyncio.to_thread(
            command, {"tt": 0, "seg": [{"id": zone_id, "frz": False}]}
        )
        await asyncio.sleep(0.2)
        state = (await asyncio.to_thread(read_state))["state"]
        if not any(z["id"] == zone_id and z["frz"] for z in state["seg"]):
            return
    raise RuntimeError("Segment still frozen")


def load_config():
    global HOST, SEGMENT, PIXELS, discord_all
    if not settings.exists():
        settings.write_text(
            json.dumps(dict(host="wled.local", segment="", first_led=0), indent=2)
        )
        import subprocess

        subprocess.Popen(["notepad.exe", str(settings)])
        return False
    cfg = json.loads(settings.read_text(encoding="utf-8-sig"))
    options.update(read_options(cfg))
    HOST = cfg["host"].strip()
    SEGMENT = cfg.get("segment", "")
    discord_all = cfg.get("discord_include_channels", False) is True
    start = cfg["first_led"]
    if not re.fullmatch(r"[A-Za-z0-9.-]+", HOST) or type(start) != int or start < 0:
        raise ValueError("Check host and first_led")
    PIXELS = range(start, start + options["led_count"])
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


def tint(base, app, dark=False):
    """Rotate each pixel independently, at the selected HSV value."""
    hue, saturation, value = colorsys.rgb_to_hsv(*(c / 255 for c in base))
    if saturation < 0.1 or value == 0:
        hue, saturation, _ = colorsys.rgb_to_hsv(*(c / 255 for c in COLORS[app]))
    else:
        degrees = {"telegram": 180, "discord": 255, "grafana": 105}[app]
        hue = (hue + degrees / 360) % 1
        saturation = max(saturation, 0.60)
    return [
        round(255 * c)
        for c in colorsys.hsv_to_rgb(
            hue, saturation, options["dark_brightness" if dark else "brightness"] / 100
        )
    ]


def blend(start, end, t):
    """Smoothstep in linear light to avoid a dip between complementary colors."""
    a = t**3 * (10 + t * (-15 + 6 * t))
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


import subprocess

discord_hold = threading.Event()
discord_all = False
held_pattern = None

# Discord supplies this accessible description on its Windows taskbar button.
# Keep one UI Automation client alive. stdin closes when the tray app exits.
_BADGE_SCRIPT = r"""
$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName UIAutomationClient
$a=[Windows.Automation.AutomationElement]
$scope=[Windows.Automation.TreeScope]
$task=[Windows.Automation.PropertyCondition]::new($a::ClassNameProperty,'Shell_TrayWnd')
$discord=[Windows.Automation.PropertyCondition]::new($a::AutomationIdProperty,'Appid: com.squirrel.Discord.Discord')
while ($null -ne [Console]::ReadLine()) {
    $result='missing'
    try {
        $bar=$a::RootElement.FindFirst($scope::Children,$task)
        $button=$bar.FindFirst($scope::Descendants,$discord)
        if ($null -ne $button) {
            $text=$button.Current.HelpText
            if ($text -match '^(No Notifications|Unread messages|[0-9]+ notifications?)$') {
                $result=$text
            }
        }
    } catch {}
    [Console]::WriteLine($result)
}
"""


def read_badge(text, include_channels):
    # The number is the icon index. "0 notifications" denotes badge 1.
    text = text.strip().lower()
    if text == "no notifications":
        return False
    if text == "unread messages":
        return include_channels
    if re.fullmatch(r"[0-9]+ notifications?", text):
        return True
    return None


def set_discord(active):
    if active == discord_hold.is_set():
        return
    if active:
        discord_hold.set()
    else:
        discord_hold.clear()
    enqueue("sync")


def watch_discord():
    exe = (
        Path(os.environ["SystemRoot"])
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    while not closing.is_set():
        child = None
        try:
            child = subprocess.Popen(
                [str(exe), "-NoProfile", "-NonInteractive", "-Command", _BADGE_SCRIPT],
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            attached = False
            while not closing.is_set():
                child.stdin.write("poll\n")
                child.stdin.flush()
                line = child.stdout.readline()
                if not line:
                    break
                active = read_badge(line, discord_all)
                if active is not None and not attached:
                    attached = True
                    logging.info("Discord badge attached")
                if not paused.is_set() and not closing.is_set():
                    if active is not None:
                        set_discord(active)
                    elif discord_hold.is_set() and not any(
                        p.info["name"] == "Discord.exe"
                        for p in psutil.process_iter(["name"])
                    ):
                        set_discord(False)
                closing.wait(2)
        except Exception:
            logging.warning("Discord badge unavailable")
        finally:
            if child is not None and child.poll() is None:
                child.terminate()
        closing.wait(30)


def pattern():
    return hold.is_set(), discord_hold.is_set()


def capacity(zones):
    for z in zones:
        if (not SEGMENT or z.get("n") == SEGMENT) and z["start"] <= PIXELS.start < z[
            "stop"
        ]:
            return min(20, z["stop"] - PIXELS.start)
    return 0


def resize_colors(previous, background):
    return previous[: len(background)] + background[len(previous) :]


def persistent_colors(base, flags, dark=False):
    telegram, discord = flags
    if not telegram and not discord:
        return base
    return [
        tint(
            c,
            "discord"
            if discord and (not telegram or i >= (len(base) + 1) // 2)
            else "telegram",
            dark=dark,
        )
        for i, c in enumerate(base)
    ]


dark_frame = None


def make_packet(count, colors, timeout=3):
    if not PIXELS.stop <= count <= 490:
        raise ValueError("Unsupported UDP pixel count")
    frame = bytearray(2 + 3 * count)
    frame[:2] = bytes([2, timeout])
    for i, c in zip(PIXELS, colors):
        frame[2 + 3 * i : 5 + 3 * i] = bytes(c)
    return frame


def read_state():
    with HTTP.open("http://" + HOST + "/json", timeout=2) as response:
        return json.load(response)


async def dark_signal(app, data, owned):
    global dark_frame, held_base
    state, info = data["state"], data["info"]
    count = info["leds"]["count"]
    zone = next(
        (
            z
            for z in state["seg"]
            if (not SEGMENT or z.get("n") == SEGMENT)
            and z["start"] <= PIXELS.start
            and z["stop"] >= PIXELS.stop
        ),
        None,
    )
    if not zone:
        return "skipped (zone unavailable)"
    if state["lor"]:
        return "skipped (realtime override)"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((HOST, 21324))
        if info.get("live") and (
            dark_frame is None
            or info.get("lm") != "UDP"
            or info.get("lip") != sock.getsockname()[0]
        ):
            dark_frame = None
            return "skipped (external stream)"
        if state["on"]:
            if info.get("live"):
                sock.send(make_packet(count, dark_frame, 1))
                await asyncio.sleep(1.1)
            dark_frame = None
            return None
        if owned:
            if zone["frz"] and marker.read_text() == str(zone["id"]):
                await asyncio.to_thread(
                    command, {"tt": 0, "seg": [{"id": zone["id"], "frz": False}]}
                )
            marker.unlink(missing_ok=True)
            held_base = None
        black = [[0, 0, 0] for _ in PIXELS]

        async def fade(target):
            global dark_frame
            start = resize_colors(dark_frame or [], black)

            def send_dark(frame):
                global dark_frame
                sock.send(make_packet(count, frame))
                dark_frame = frame

            await animate(start, target, send_dark)
            sock.send(make_packet(count, target))
            dark_frame = target

        if app != "sync":
            await fade([tint(c, app.removeprefix("test-"), dark=True) for c in black])
            remaining = options["dwell_ms"] / 1000
            while remaining > 0:
                await asyncio.sleep(min(1, remaining))
                remaining -= 1
                if remaining > 0:
                    sock.send(make_packet(count, dark_frame))
        flags = pattern()
        if any(flags):
            was_holding = dark_frame is not None
            await fade(persistent_colors(black, flags, dark=True))
            return "holding" if was_holding and app == "sync" else "dark indicator"
        if dark_frame is not None:
            await fade(black)
            sock.send(make_packet(count, black, 1))
            await asyncio.sleep(1.1)
            dark_frame = None
        return "dark released"


last_pixels = None


async def signal(app):
    global held_base, held_pattern, last_pixels, PIXELS
    PIXELS = range(PIXELS.start, PIXELS.start + options["led_count"])
    owned = marker.exists()
    if app == "sync" and not owned and not any(pattern()) and dark_frame is None:
        return "idle"
    data = await asyncio.to_thread(read_state)
    if dark_frame is not None or not data["state"]["on"]:
        result = await dark_signal(app, data, owned)
        if result is not None:
            return result
        data = await asyncio.to_thread(read_state)
    if not data["state"]["on"]:
        return "skipped (power changed)"
    info = data["info"]
    state = data["state"]
    if info.get("live") or state["lor"]:
        return "skipped (external stream or override)"
    if info["leds"]["count"] < PIXELS.stop:
        return "skipped (strip too short)"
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
        last_pixels = None
    elif zone["fx"] and held_base is not None:
        base = resize_colors(held_base, base)
    if (
        owned
        and any(pattern())
        and held_pattern == pattern()
        and app == "sync"
        and last_pixels == persistent_colors(base, pattern())
        and base == held_base
    ):
        return "holding"
    if owned and last_pixels is not None:
        current = resize_colors(last_pixels, base)
    elif zone["fx"] and not owned:
        async with connect(f"ws://{HOST}/ws", open_timeout=3, close_timeout=0.5) as w:
            await asyncio.wait_for(w.recv(), 2)
            await w.send('{"lv":true}')
            for _ in range(6):
                packet = await asyncio.wait_for(w.recv(), 1.5)
                if isinstance(packet, bytes):
                    break
            if (
                isinstance(packet, bytes)
                and len(packet) == 2 + 3 * info["leds"]["count"]
            ):
                current = base = [list(packet[2 + i * 3 : 5 + i * 3]) for i in PIXELS]
    idx = PIXELS.start - zone["start"]
    # Fade surplus pixels back to their own background on a live size change.
    surplus = []
    if owned and last_pixels and len(last_pixels) > len(base):
        extra = min(len(last_pixels) - len(base), zone["stop"] - PIXELS.stop)
        surplus = (held_base or [])[len(base) : len(base) + extra]
        surplus += [zone["col"][0][:3]] * (extra - len(surplus))
        current = current + last_pixels[len(base) : len(base) + extra]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((HOST, 21324))

        def write(colors):
            global last_pixels
            payload = {
                "tt": 0,
                "seg": [{"id": zone["id"], "frz": True, "i": [idx, *colors]}],
            }
            sock.send(json.dumps(payload, separators=(",", ":")).encode())
            last_pixels = colors

        async def fade(target):
            nonlocal current
            target = target + surplus
            if current == target:
                return
            await animate(current, target, write)
            current = target

        if not owned:
            marker.write_text(str(zone["id"]))
        try:
            if (
                app != "sync"
                and not (app == "telegram" and hold.is_set())
                and not (app == "discord" and discord_hold.is_set())
            ):
                active = [tint(c, app.removeprefix("test-")) for c in base]
                await fade(active)
                await asyncio.sleep(options["dwell_ms"] / 1000)
        finally:
            for attempt in range(2):
                try:
                    flags = pattern()
                    if any(flags):
                        await fade(persistent_colors(base, flags))
                        await asyncio.to_thread(
                            command,
                            {
                                "tt": 0,
                                "seg": [
                                    {
                                        "id": zone["id"],
                                        "frz": True,
                                        "i": [idx, *current],
                                    }
                                ],
                            },
                        )
                        last_pixels = current[: len(base)]
                        held_pattern = flags
                        held_base = base
                    else:
                        await fade(base)
                        await release_zone(zone["id"])
                        last_pixels = None
                        held_base = None
                        marker.unlink(missing_ok=True)
                    break
                except Exception:
                    if attempt == 1:
                        raise
                    await asyncio.sleep(0.5 * (attempt + 1))
        if app == "sync":
            return "latched" if any(pattern()) else "released"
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
                app = identify(evt.EvtRender(event, evt.EvtRenderEventXml))
                if app == "telegram":
                    enqueue(app)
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
        finished.wait(12)
        icon.stop()

    def toggle(icon, item):
        if paused.is_set():
            paused.clear()
        else:
            paused.set()
            hold.clear()
            discord_hold.clear()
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
            "Тест Discord",
            test("test-discord"),
            enabled=lambda item: not paused.is_set(),
        ),
        pystray.MenuItem("Настройки уведомлений", tuning_menu()),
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
                stamp, app = q.get(timeout=1 if dark_frame is not None else 5)
            except queue.Empty:
                app = "sync"
            if closing.is_set():
                hold.clear()
                discord_hold.clear()
                try:
                    asyncio.run(signal("sync"))
                finally:
                    finished.set()
                return
            if paused.is_set() and app != "sync":
                continue
            if app != "sync" and (
                time.monotonic() - stamp > 10
                or stamp - last.get(app, -10) < (0.8 if app.startswith("test-") else 3)
            ):
                continue
            last[app] = time.monotonic()
            try:
                try:
                    result = asyncio.run(signal(app))
                except (TimeoutError, OSError, ConnectionError):
                    time.sleep(0.45)
                    result = asyncio.run(signal(app))
                if result.startswith("skipped") and app.startswith("test-"):
                    icon.notify(result, "WLED Notify")
                if result not in ("idle", "holding"):
                    logging.info("%s %s", app, result)
            except Exception:
                logging.exception("WLED")
                if app.startswith("test-"):
                    icon.notify("Нет подтверждения от WLED", "WLED Notify")

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=watch_discord, daemon=True).start()
    # Telegram's native Qt notification windows. Reject menus, shadows and tooltips.
    previous = None
    counters = {}
    missing = 0
    while True:
        if closing.is_set():
            finished.wait(13)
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
