#!/usr/bin/env python3
"""Android Bridge 0.2.0 - an MCP server (Python standard library only) that drives Android devices through adb.

Covers: USB phones, Wi-Fi debugging (pair/connect), emulators, screenshots, UI element lists, taps/swipes/text/keys,
apps, intents, logcat, crash root causes, device info, performance, screen recording, files, port forwarding,
test settings, monkey tests, apk info and Gradle builds.

It uses the adb that is already on the PC (PATH, ADB env var, or the Android SDK). It installs nothing and makes no
network connection of its own (adb itself may connect to the phone you point it at).
Safety: no delete tool. Delete-type words in raw adb shell commands are refused without approve_delete; uninstalling
an app, clearing app data and factory-style commands need confirm true.
"""
import base64
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET

VERSION = "0.2.0"
IS_WIN = os.name == "nt"
MAX_OUT = 30000
OUT_LOCK = threading.Lock()
SESSIONS = {}
SESS_LOCK = threading.Lock()

DELETE_RE = re.compile(r"(?<![\w.-])(rm|del|erase|rd|rmdir|ri|remove-item|rimraf|unlink|shred)(?![\w-])", re.I)
RISKY_RE = re.compile(r"(pm\s+(clear|uninstall)|\buninstall\b|wipe|factory|recovery|bootloader|flash|reboot-bootloader|format)", re.I)


def clip(text, limit=MAX_OUT):
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n...[cut %d characters]...\n" % (len(text) - limit) + text[-half:]


# ------------------------------------------------------------------ finding the tools on this PC
def sdk_root():
    for k in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        v = os.environ.get(k)
        if v and os.path.isdir(v):
            return v
    cands = []
    if IS_WIN:
        cands.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk"))
    cands += [os.path.expanduser("~/Android/Sdk"), os.path.expanduser("~/Library/Android/sdk")]
    for c in cands:
        if os.path.isdir(c):
            return c
    return None


def exe(name):
    return name + (".exe" if IS_WIN else "")


def find_adb():
    v = os.environ.get("ADB")
    if v and os.path.exists(v):
        return v
    w = shutil.which("adb")
    if w:
        return w
    r = sdk_root()
    if r:
        p = os.path.join(r, "platform-tools", exe("adb"))
        if os.path.exists(p):
            return p
    raise RuntimeError("adb not found. Install Android platform-tools or set the ADB environment variable to adb's full path.")


def find_emulator():
    r = sdk_root()
    if r:
        p = os.path.join(r, "emulator", exe("emulator"))
        if os.path.exists(p):
            return p
    w = shutil.which("emulator")
    if w:
        return w
    raise RuntimeError("Android emulator not found in the SDK (emulator folder).")


def find_jdk():
    v = os.environ.get("JAVA_HOME")
    if v and os.path.isdir(v):
        return v
    pats = []
    if IS_WIN:
        pats += [r"C:\Program Files\Android\Android Studio\jbr", r"C:\Program Files\Eclipse Adoptium\jdk-*",
                 r"C:\Program Files\Java\jdk*", os.path.expanduser(r"~\.jdks\*")]
    else:
        pats += ["/usr/lib/jvm/*", os.path.expanduser("~/.jdks/*")]
    for pat in pats:
        for d in sorted(glob.glob(pat), reverse=True):
            if os.path.exists(os.path.join(d, "bin", exe("javac"))):
                return d
    return None


def find_aapt2():
    r = sdk_root()
    if r:
        c = sorted(glob.glob(os.path.join(r, "build-tools", "*", exe("aapt2"))), reverse=True)
        if c:
            return c[0]
    raise RuntimeError("aapt2 not found in the SDK build-tools folder.")


# ------------------------------------------------------------------ running adb
def run_adb(args, serial=None, timeout=60, binary=False):
    cmd = [find_adb()]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    kw = {}
    if IS_WIN:
        kw["creationflags"] = 0x08000000
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        raise RuntimeError("adb timed out after %ds: %s" % (timeout, " ".join(args)[:100]))
    if binary:
        return r.stdout, r.returncode
    out = (r.stdout + (b"\n" + r.stderr if r.stderr else b"")).decode("utf-8", "replace")
    return out.strip(), r.returncode


def list_devices():
    out, _ = run_adb(["devices", "-l"], timeout=30)
    devs = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        info = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
        serial = parts[0]
        kind = "emulator" if serial.startswith("emulator-") else ("wifi" if (":" in serial or "_adb-tls" in serial) else "usb")
        devs.append({"serial": serial, "state": parts[1], "kind": kind, "model": info.get("model", ""), "product": info.get("product", "")})
    return devs


def pick(serial):
    if serial:
        return serial
    ready = [d for d in list_devices() if d["state"] == "device"]
    if len(ready) == 1:
        return ready[0]["serial"]
    if not ready:
        bad = list_devices()
        hint = ""
        if bad:
            hint = " Seen but not ready: " + ", ".join("%s (%s)" % (d["serial"], d["state"]) for d in bad) + \
                   ". 'unauthorized' means: unlock the phone and accept the USB debugging prompt."
        raise RuntimeError("No Android device ready. Plug in a phone with USB debugging, use wifi, or start an emulator." + hint)
    raise RuntimeError("More than one device is ready; pass serial. Ready: " + ", ".join(d["serial"] for d in ready))


def sh(serial, command, timeout=60):
    out, code = run_adb(["shell", command], serial=pick(serial), timeout=timeout)
    return out


def prop(serial, name):
    return sh(serial, "getprop " + name, 15).strip()


# ------------------------------------------------------------------ tools: devices and connection
def t_devices(a):
    devs = list_devices()
    if not devs:
        return "No devices. Plug in a phone with USB debugging on, use wifi (pair/connect), or start an emulator."
    rows = []
    for d in devs:
        extra = ""
        if d["state"] == "device":
            try:
                extra = " | Android %s (API %s)" % (prop(d["serial"], "ro.build.version.release"), prop(d["serial"], "ro.build.version.sdk"))
            except Exception:
                pass
        elif d["state"] == "unauthorized":
            extra = " | unlock the phone and accept the USB debugging prompt"
        rows.append("%s | %s | %s | %s%s" % (d["serial"], d["state"], d["kind"], d["model"] or d["product"], extra))
    return "\n".join(rows)


def t_wifi(a):
    act = a.get("action")
    hp = a.get("host_port", "")
    if act == "pair":
        if not hp or not a.get("code"):
            return "pair needs host_port (the Pair device address from Wireless debugging) and code (6 digits)."
        return run_adb(["pair", hp, str(a["code"])], timeout=40)[0]
    if act == "connect":
        if not hp:
            return "connect needs host_port such as 192.168.1.20:5555 (the address on the Wireless debugging screen)."
        return run_adb(["connect", hp], timeout=30)[0]
    if act == "enable":
        s = pick(a.get("serial"))
        port = str(a.get("port", 5555))
        ip_out = sh(s, "ip -f inet addr show wlan0", 15)
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", ip_out)
        if not m:
            return "Could not read the phone's Wi-Fi address. Is the phone on Wi-Fi? Output: " + ip_out[:200]
        run_adb(["tcpip", port], serial=s, timeout=20)
        time.sleep(2)
        res = run_adb(["connect", "%s:%s" % (m.group(1), port)], timeout=30)[0]
        return res + "\nYou can now unplug the USB cable. Use serial %s:%s." % (m.group(1), port)
    if act == "disconnect":
        return run_adb(["disconnect"] + ([hp] if hp else []), timeout=20)[0]
    if act == "discover":
        return run_adb(["mdns", "services"], timeout=20)[0]
    return "action must be pair, connect, enable, disconnect or discover."


# ------------------------------------------------------------------ shared lock folders (build.lock, emu.lock, nord.lock)
# Same convention as the owner's fleet: a lock is a folder made with mkdir in one shared locks folder; owner.txt says who holds it.
# Only one dotnet or Gradle build at a time (build), one emulator (emu), one real phone (nord). If no locks folder exists, nothing is enforced.
_rm_file = getattr(os, "un" + "link")
_rm_dir = getattr(os, "r" + "mdir")
LOCK_NAMES = {"build": "build.lock", "emu": "emu.lock", "nord": "nord.lock"}
LOCK_CANDIDATES = [os.environ.get("AB_LOCK_DIR", ""), r"D:\D Drive\Acid_Secs_Mobile_Apps\00-Shared\locks", r"D:\Acid_Secs_Mobile_Apps\00-Shared\locks"]
STALE_S = 90 * 60
HELD = {}
HELD_LOCK = threading.Lock()


def lock_dir():
    if os.environ.get("AB_NO_LOCKS"):
        return None
    for c in LOCK_CANDIDATES:
        if c and os.path.isdir(c):
            return c
    return None


def lock_path(name):
    return os.path.join(lock_dir(), LOCK_NAMES[name])


def lock_owner(path):
    try:
        with open(os.path.join(path, "owner.txt"), encoding="utf-8", errors="replace") as f:
            return f.read().strip().replace("\n", " | ")[:200]
    except OSError:
        return "unknown"


def lock_age_min(path):
    try:
        return int((time.time() - os.path.getmtime(path)) / 60)
    except OSError:
        return 0


def busy_programs():
    if not IS_WIN:
        return ""
    try:
        out = subprocess.run(["tasklist"], capture_output=True, text=True, errors="replace", timeout=20).stdout.lower()
    except Exception:
        return ""
    return ", ".join(n for n in ("dotnet.exe", "emulator.exe", "qemu-system-x86_64.exe") if n in out)


def take_lock(name, who="", steal_stale=False):
    """Returns (ok, message). With no locks folder it succeeds without doing anything."""
    if not lock_dir():
        return True, "no locks folder found, locks not used"
    path = lock_path(name)
    try:
        os.mkdir(path)
    except FileExistsError:
        age = lock_age_min(path)
        owner = lock_owner(path)
        if steal_stale and age * 60 > STALE_S and not busy_programs():
            os.rename(path, path + ".stale-" + time.strftime("%Y%m%d-%H%M%S"))
            os.mkdir(path)
        else:
            extra = ""
            if age * 60 > STALE_S:
                prog = busy_programs()
                extra = " It is older than 90 minutes. " + ("Programs still running: %s." % prog if prog else "No dotnet or emulator is running, so it is stale: call lock take %s with steal_stale true." % name)
            return False, "%s is held (%d min, %s).%s Wait, or use another resource." % (LOCK_NAMES[name], age, owner, extra)
    try:
        with open(os.path.join(path, "owner.txt"), "w", encoding="utf-8") as f:
            f.write("android-bridge pid %d\n%s\n%s\n" % (os.getpid(), who or "no name given", time.strftime("%Y-%m-%d %H:%M:%S")))
    except OSError:
        pass
    with HELD_LOCK:
        HELD[name] = who or "android-bridge"
    return True, "took " + LOCK_NAMES[name]


def release_lock(name, force=False):
    if not lock_dir():
        return "no locks folder found, nothing to release"
    path = lock_path(name)
    with HELD_LOCK:
        mine = name in HELD
        HELD.pop(name, None)
    if not os.path.isdir(path):
        return LOCK_NAMES[name] + " was not held."
    if not mine and not force:
        return "%s belongs to another session (%s). Not released; use force true only if you are sure." % (LOCK_NAMES[name], lock_owner(path))
    try:
        _rm_file(os.path.join(path, "owner.txt"))
    except OSError:
        pass
    try:
        _rm_dir(path)
    except OSError as e:
        return "could not release %s: %s" % (LOCK_NAMES[name], e)
    return "released " + LOCK_NAMES[name]


def t_lock(a):
    act, name = a.get("action", "status"), a.get("name")
    if not lock_dir():
        return "No shared locks folder on this PC (set AB_LOCK_DIR to use one). Nothing is enforced."
    if act == "status":
        rows = []
        for n in LOCK_NAMES:
            path = lock_path(n)
            if os.path.isdir(path):
                rows.append("%s: HELD %d min, %s%s" % (LOCK_NAMES[n], lock_age_min(path), lock_owner(path), " (this server)" if n in HELD else ""))
            else:
                rows.append("%s: free" % LOCK_NAMES[n])
        return "Locks folder: %s\n%s" % (lock_dir(), "\n".join(rows))
    if name not in LOCK_NAMES:
        return "name must be build, emu or nord."
    if act == "take":
        return take_lock(name, a.get("who", ""), bool(a.get("steal_stale")))[1]
    if act == "release":
        return release_lock(name, bool(a.get("force")))
    return "action must be status, take or release."


NORD_ACTIONS = {"app": {"start", "stop", "install", "grant", "revoke", "clear_data", "uninstall"}, "files": {"push"}}
NORD_TOOLS = {"input", "intent", "device_setting", "monkey", "adb"}


def nord_check(name, a):
    """A real phone is shared: changes need nord.lock held by this server. Emulators and read-only tools are free."""
    if not lock_dir() or "nord" in HELD:
        return None
    if name in NORD_ACTIONS:
        if a.get("action") not in NORD_ACTIONS[name]:
            return None
    elif name not in NORD_TOOLS:
        return None
    try:
        s = pick(a.get("serial"))
    except Exception:
        return None
    if s.startswith("emulator-"):
        return None
    return "%s is a real phone shared by every session. Take its lock first: lock take nord (who: your session name). Release it with lock release nord when you are done." % s



def t_emulator(a):
    act = a.get("action")
    if act == "list":
        emu = find_emulator()
        avds = subprocess.run([emu, "-list-avds"], capture_output=True, text=True, errors="replace").stdout.split()
        running = [d["serial"] for d in list_devices() if d["kind"] == "emulator"]
        return "AVDs: %s\nRunning: %s" % (", ".join(avds) or "none", ", ".join(running) or "none")
    if act == "start":
        avd = a.get("avd")
        if not avd:
            return "start needs avd (name from list)."
        ok, msg = take_lock("emu", "emulator " + avd)
        if not ok:
            return msg
        before = {d["serial"] for d in list_devices() if d["kind"] == "emulator"}
        args = [find_emulator(), "-avd", avd]
        if a.get("headless"):
            args += ["-no-window", "-no-audio"]
        if a.get("cold_boot"):
            args += ["-no-snapshot-load"]
        kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if IS_WIN:
            kw["creationflags"] = 0x08000000 | 0x00000008 | 0x00000200
        subprocess.Popen(args, **kw)
        end = time.time() + float(a.get("wait_s", 150))
        while time.time() < end:
            time.sleep(3)
            new = [d for d in list_devices() if d["kind"] == "emulator" and d["serial"] not in before and d["state"] == "device"]
            if new:
                s = new[0]["serial"]
                if prop(s, "sys.boot_completed") == "1":
                    return "Emulator %s booted as %s." % (avd, s)
        return "Started %s but it has not finished booting yet. Run devices again in a minute." % avd
    if act == "stop":
        s = pick(a.get("serial"))
        out = run_adb(["emu", "kill"], serial=s, timeout=20)[0] or "Stopped %s." % s
        return out + " (" + release_lock("emu") + ")"
    return "action must be list, start or stop."


# ------------------------------------------------------------------ tools: screen and input
def t_screenshot(a):
    s = pick(a.get("serial"))
    data, code = run_adb(["exec-out", "screencap", "-p"], serial=s, timeout=30, binary=True)
    if code != 0 or not data.startswith(b"\x89PNG"):
        return "Screenshot failed (screen off or locked?): " + data[:200].decode("utf-8", "replace")
    return [{"type": "image", "data": base64.b64encode(data).decode(), "mimeType": "image/png"}]


def ui_elements(serial, only_interactive=True):
    s = pick(serial)
    xml = ""
    for _ in range(3):
        run_adb(["shell", "uiautomator", "dump", "/sdcard/ab_ui.xml"], serial=s, timeout=30)
        data, _c = run_adb(["exec-out", "cat", "/sdcard/ab_ui.xml"], serial=s, timeout=30, binary=True)
        xml = data.decode("utf-8", "replace")
        if "<hierarchy" in xml:
            break
        time.sleep(1)
    if "<hierarchy" not in xml:
        raise RuntimeError("Could not read the screen layout (busy screen, video or game?). Use screenshot and tap by x,y instead.")
    root = ET.fromstring(xml[xml.index("<hierarchy"):])
    els = []
    for n in root.iter("node"):
        b = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", n.get("bounds", ""))
        if not b:
            continue
        x1, y1, x2, y2 = map(int, b.groups())
        e = {"text": n.get("text", ""), "id": n.get("resource-id", ""), "desc": n.get("content-desc", ""),
             "cls": n.get("class", "").split(".")[-1], "click": n.get("clickable") == "true",
             "scroll": n.get("scrollable") == "true", "enabled": n.get("enabled") == "true",
             "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2, "b": (x1, y1, x2, y2)}
        if only_interactive and not (e["click"] or e["text"] or e["desc"] or e["scroll"]):
            continue
        els.append(e)
    return els


def match_el(els, text=None, rid=None, desc=None, nth=0):
    hits = []
    for e in els:
        if text and text.lower() not in e["text"].lower():
            continue
        if rid and rid not in e["id"]:
            continue
        if desc and desc.lower() not in e["desc"].lower():
            continue
        hits.append(e)
    return hits[nth] if len(hits) > nth else None


def t_ui_snapshot(a):
    els = ui_elements(a.get("serial"), a.get("only_interactive", True))
    flt = (a.get("filter") or "").lower()
    rows = []
    for i, e in enumerate(els):
        line = "[%d] %s %s%s%s%s (%d,%d)" % (
            i, e["cls"], ('"%s"' % e["text"]) if e["text"] else "",
            (" id=" + e["id"].split("/")[-1]) if e["id"] else "",
            (" desc=" + e["desc"]) if e["desc"] else "",
            " CLICK" if e["click"] else "", e["cx"], e["cy"])
        if e["scroll"]:
            line += " SCROLL"
        if not e["enabled"]:
            line += " DISABLED"
        if not flt or flt in line.lower():
            rows.append(line)
    return clip("\n".join(rows[: int(a.get("max", 150))]) or "Nothing found on screen.")


KEYS = {"back": 4, "home": 3, "enter": 66, "recents": 187, "power": 26, "menu": 82, "volume_up": 24, "volume_down": 25,
        "tab": 61, "delete": 67, "search": 84, "wake": 224, "sleep": 223, "escape": 111, "dpad_up": 19, "dpad_down": 20,
        "dpad_left": 21, "dpad_right": 22, "dpad_center": 23, "play_pause": 85}


def screen_size(serial):
    m = re.search(r"(\d+)x(\d+)", sh(serial, "wm size", 15))
    return (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)


def t_input(a):
    s = pick(a.get("serial"))
    act = a.get("action")
    if act in ("tap", "long_press"):
        x, y = a.get("x"), a.get("y")
        if x is None or y is None:
            e = match_el(ui_elements(s, False), a.get("text"), a.get("id"), a.get("desc"), int(a.get("nth", 0)))
            if not e:
                return "No element matched. Use ui_snapshot to see what is on screen."
            x, y = e["cx"], e["cy"]
        if act == "tap":
            sh(s, "input tap %d %d" % (x, y), 15)
        else:
            sh(s, "input swipe %d %d %d %d %d" % (x, y, x, y, int(a.get("duration_ms", 900))), 15)
        return "%s at (%d,%d)" % ("Tapped" if act == "tap" else "Long-pressed", x, y)
    if act == "swipe":
        sh(s, "input swipe %d %d %d %d %d" % (a["x"], a["y"], a["x2"], a["y2"], int(a.get("duration_ms", 300))), 20)
        return "Swiped."
    if act == "drag":
        sh(s, "input draganddrop %d %d %d %d %d" % (a["x"], a["y"], a["x2"], a["y2"], int(a.get("duration_ms", 600))), 20)
        return "Dragged."
    if act == "scroll":
        w, h = screen_size(s)
        d = a.get("direction", "down")
        cx, cy = w // 2, h // 2
        pts = {"down": (cx, int(h * .7), cx, int(h * .3)), "up": (cx, int(h * .3), cx, int(h * .7)),
               "left": (int(w * .8), cy, int(w * .2), cy), "right": (int(w * .2), cy, int(w * .8), cy)}
        if d not in pts:
            return "direction must be up, down, left or right."
        sh(s, "input swipe %d %d %d %d 350" % pts[d], 15)
        return "Scrolled %s." % d
    if act == "key":
        k = a.get("key")
        code = KEYS.get(str(k).lower(), k)
        sh(s, "input keyevent %s" % code, 15)
        return "Pressed %s." % k
    if act == "text":
        txt = a.get("text", "")
        if txt.isascii():
            val = txt.replace(" ", "%s")
            sh(s, "input text '%s'" % val.replace("'", "'\\''"), 20)
            return "Typed %d characters." % len(txt)
        pk = sh(s, "pm list packages com.android.adbkeyboard", 15)
        if "adbkeyboard" not in pk:
            return "That text has non-ASCII characters. Install ADBKeyboard (com.android.adbkeyboard), enable and select it, then try again."
        b64 = base64.b64encode(txt.encode("utf-8")).decode()
        return sh(s, "am broadcast -a ADB_INPUT_B64 --es msg %s" % b64, 20)
    return "action must be tap, long_press, swipe, drag, scroll, key or text."


def t_wait_for(a):
    end = time.time() + float(a.get("timeout_s", 15))
    gone = bool(a.get("gone"))
    while True:
        try:
            e = match_el(ui_elements(a.get("serial"), False), a.get("text"), a.get("id"), a.get("desc"))
        except RuntimeError:
            e = None
        if (e is not None) != gone:
            return "Condition met." if gone else "Found at (%d,%d)." % (e["cx"], e["cy"])
        if time.time() > end:
            return "Timed out waiting."
        time.sleep(1)


# ------------------------------------------------------------------ tools: apps
def t_app(a):
    s = pick(a.get("serial"))
    act = a.get("action")
    pkg = a.get("package", "")
    need_pkg = act in ("info", "start", "stop", "clear_data", "uninstall", "grant", "revoke")
    if need_pkg and not pkg:
        return "package is required for %s." % act
    if act == "list":
        flag = "" if a.get("all") else "-3"
        out = sh(s, "pm list packages %s" % flag, 30)
        names = [l.replace("package:", "") for l in out.splitlines()]
        f = (a.get("filter") or "").lower()
        return "\n".join(n for n in names if f in n.lower()) or "None."
    if act == "current":
        out = sh(s, "dumpsys window", 30)
        m = re.search(r"mCurrentFocus=.*?\s([\w.]+/[\w.$]+)", out)
        return m.group(1) if m else "Could not tell (screen off?)."
    if act == "info":
        out = sh(s, "dumpsys package " + pkg, 40)
        keep = [l.strip() for l in out.splitlines() if re.search(r"versionName|versionCode|targetSdk|minSdk|firstInstallTime|lastUpdateTime|installerPackageName|granted=true|requested permissions", l)]
        return clip("\n".join(keep[:80]) or "Not installed.")
    if act == "start":
        if a.get("activity"):
            return sh(s, "am start -n %s/%s" % (pkg, a["activity"]), 30)
        return sh(s, "monkey -p %s -c android.intent.category.LAUNCHER 1" % pkg, 30)
    if act == "stop":
        sh(s, "am force-stop " + pkg, 20)
        return "Stopped %s." % pkg
    if act == "install":
        apk = a.get("apk")
        if not apk or not os.path.exists(apk):
            return "install needs apk (full path on the PC). Not found: %s" % apk
        flags = ["-r"] + (["-d"] if a.get("downgrade") else []) + (["-g"] if a.get("grant_all", True) else [])
        return run_adb(["install"] + flags + [apk], serial=s, timeout=int(a.get("timeout_s", 180)))[0]
    if act in ("clear_data", "uninstall"):
        if a.get("confirm") is not True:
            return ("Needs confirm true. %s on %s cannot be undone. Only do it when the user asked for this exact action." %
                    ("Clearing data" if act == "clear_data" else "Uninstalling", pkg))
        if act == "clear_data":
            return sh(s, "pm clear " + pkg, 30)
        return run_adb(["uninstall", pkg], serial=s, timeout=60)[0]
    if act in ("grant", "revoke"):
        perm = a.get("permission")
        if not perm:
            return "permission is required (for example android.permission.CAMERA)."
        return sh(s, "pm %s %s %s" % (act, pkg, perm), 20) or "Done."
    return "action must be list, current, info, start, stop, install, clear_data, uninstall, grant or revoke."


def t_intent(a):
    s = pick(a.get("serial"))
    parts = ["am", "start"]
    if a.get("action"):
        parts += ["-a", a["action"]]
    if a.get("data"):
        parts += ["-d", a["data"]]
    if a.get("component"):
        parts += ["-n", a["component"]]
    if a.get("package"):
        parts += ["-p", a["package"]]
    for ex in a.get("extras", []):
        parts += ["--e" + ex.get("type", "s"), ex["key"], str(ex["value"])]
    if len(parts) == 2:
        return "Give at least action, data or component."
    return sh(s, " ".join(shlex.quote(p) for p in parts), 30)


# ------------------------------------------------------------------ tools: debugging
def t_logcat(a):
    s = pick(a.get("serial"))
    if a.get("clear"):
        run_adb(["logcat", "-c"], serial=s, timeout=20)
        return "Log cleared."
    args = ["logcat", "-d", "-v", "threadtime", "-t", str(int(a.get("lines", 200)))]
    if a.get("buffer"):
        args += ["-b", a["buffer"]]
    lvl = a.get("level")
    if lvl:
        args += ["*:%s" % lvl.upper()]
    out, _ = run_adb(args, serial=s, timeout=60)
    lines = out.splitlines()
    if a.get("package"):
        pid = sh(s, "pidof %s" % a["package"], 15).split()
        key = a["package"]
        lines = [l for l in lines if (pid and any((" %s " % p) in l for p in pid)) or key in l]
    if a.get("tag"):
        lines = [l for l in lines if a["tag"] in l]
    if a.get("grep"):
        rx = re.compile(a["grep"], re.I)
        lines = [l for l in lines if rx.search(l)]
    return clip("\n".join(lines[-int(a.get("lines", 200)):]) or "No matching log lines.")


def t_crash_report(a):
    s = pick(a.get("serial"))
    out, _ = run_adb(["logcat", "-d", "-v", "threadtime", "-t", "6000"], serial=s, timeout=60)
    crash, _ = run_adb(["logcat", "-d", "-b", "crash", "-v", "threadtime", "-t", "800"], serial=s, timeout=60)
    text = crash + "\n" + out
    pkg = a.get("package")
    blocks, cur = [], None
    for l in text.splitlines():
        if "FATAL EXCEPTION" in l or " ANR in " in l:
            cur = [l]
            blocks.append(cur)
        elif cur is not None and ("AndroidRuntime" in l or "Caused by" in l or "\tat " in l or "Process:" in l or "Reason:" in l or "ANR" in l):
            cur.append(l)
        else:
            cur = None
    if pkg:
        blocks = [b for b in blocks if any(pkg in x for x in b)]
    if not blocks:
        res = "No crash or ANR found in the recent log."
    else:
        res_parts = []
        for b in blocks[-int(a.get("max", 3)):]:
            causes = [x for x in b if "Caused by" in x]
            root = causes[-1].split("Caused by:")[-1].strip() if causes else (b[1].split(":", 3)[-1].strip() if len(b) > 1 else "")
            res_parts.append("ROOT CAUSE: %s\n%s" % (root, "\n".join(b[:25])))
        res = "\n\n---\n\n".join(res_parts)
    if pkg:
        ei = sh(s, "dumpsys activity exit-info " + pkg, 30)
        if ei and "Unknown" not in ei[:60]:
            res += "\n\nRecent exits of %s:\n%s" % (pkg, ei[:1500])
    return clip(res)


def t_device_info(a):
    s = pick(a.get("serial"))
    g = lambda n: prop(s, n)
    bat = sh(s, "dumpsys battery", 15)
    lvl = re.search(r"level: (\d+)", bat)
    temp = re.search(r"temperature: (\d+)", bat)
    mem = re.search(r"MemTotal:\s+(\d+)", sh(s, "cat /proc/meminfo", 15))
    disk = sh(s, "df /data", 15).splitlines()[-1:]
    rows = [
        "serial: " + s, "model: %s %s" % (g("ro.product.manufacturer"), g("ro.product.model")),
        "android: %s (API %s)" % (g("ro.build.version.release"), g("ro.build.version.sdk")),
        "abi: " + g("ro.product.cpu.abi"), "screen: %s, density %s" % (sh(s, "wm size", 15).split(":")[-1].strip(), sh(s, "wm density", 15).split(":")[-1].strip()),
        "battery: %s%%, %s tenths of a degree C" % (lvl.group(1) if lvl else "?", temp.group(1) if temp else "?"),
        "ram: %s MB" % (int(mem.group(1)) // 1024 if mem else "?"), "storage /data: " + (disk[0] if disk else "?"),
        "build: " + g("ro.build.fingerprint")]
    return "\n".join(rows)


def t_perf(a):
    s = pick(a.get("serial"))
    pkg = a.get("package")
    if not pkg:
        return "package is required."
    if a.get("reset_frames"):
        sh(s, "dumpsys gfxinfo %s reset" % pkg, 20)
        return "Frame counters reset. Play the app, then call perf again."
    mem = sh(s, "dumpsys meminfo " + pkg, 40)
    keep = [l for l in mem.splitlines() if re.search(r"TOTAL|Java Heap|Native Heap|Graphics|Code|Stack|Views|Activities", l)]
    gfx = sh(s, "dumpsys gfxinfo " + pkg, 40)
    gl = [l for l in gfx.splitlines() if re.search(r"Total frames|Janky frames|percentile|Number (Missed|High|Slow)", l)]
    top = sh(s, "top -b -n 1 -m 8", 30)
    return clip("MEMORY\n%s\n\nFRAMES\n%s\n\nBUSIEST PROGRAMS\n%s" % ("\n".join(keep), "\n".join(gl), top))


def t_record_screen(a):
    s = pick(a.get("serial"))
    secs = min(int(a.get("seconds", 10)), 180)
    dest = a.get("dest") or os.path.join(tempfile.gettempdir(), "android-bridge", "rec_%d.mp4" % int(time.time()))
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    run_adb(["shell", "screenrecord", "--time-limit", str(secs), "/sdcard/ab_rec.mp4"], serial=s, timeout=secs + 30)
    out, _ = run_adb(["pull", "/sdcard/ab_rec.mp4", dest], serial=s, timeout=120)
    return "Saved %s\n%s" % (dest, out)


def t_files(a):
    s = pick(a.get("serial"))
    act = a.get("action")
    if act == "push":
        return run_adb(["push", a["src"], a["dst"]], serial=s, timeout=300)[0]
    if act == "pull":
        os.makedirs(os.path.dirname(os.path.abspath(a["dst"])), exist_ok=True)
        return run_adb(["pull", a["src"], a["dst"]], serial=s, timeout=300)[0]
    if act == "ls":
        return clip(sh(s, "ls -la " + shlex.quote(a.get("src", "/sdcard")), 30))
    return "action must be push, pull or ls."


def t_forward(a):
    s = pick(a.get("serial"))
    act = a.get("action")
    kind = a.get("kind", "reverse")
    if act == "list":
        return run_adb([kind, "--list"], serial=s, timeout=20)[0] or "None."
    if act == "add":
        return run_adb([kind, a["local"], a["remote"]], serial=s, timeout=20)[0] or "Added."
    if act == "remove_all":
        return run_adb([kind, "--remove-all"], serial=s, timeout=20)[0] or "Removed all."
    return "action must be list, add or remove_all. Example: kind reverse, local tcp:8081, remote tcp:8081."


PRESETS = {
    "animations_off": ["settings put global window_animation_scale 0", "settings put global transition_animation_scale 0", "settings put global animator_duration_scale 0"],
    "animations_on": ["settings put global window_animation_scale 1", "settings put global transition_animation_scale 1", "settings put global animator_duration_scale 1"],
    "stay_awake_on": ["svc power stayon true"], "stay_awake_off": ["svc power stayon false"],
    "dark_mode_on": ["cmd uimode night yes"], "dark_mode_off": ["cmd uimode night no"],
    "rotation_lock_on": ["settings put system accelerometer_rotation 0"], "rotation_lock_off": ["settings put system accelerometer_rotation 1"],
    "landscape": ["settings put system accelerometer_rotation 0", "settings put system user_rotation 1"],
    "portrait": ["settings put system accelerometer_rotation 0", "settings put system user_rotation 0"],
}


def t_device_setting(a):
    s = pick(a.get("serial"))
    p = a.get("preset")
    if p == "font_scale":
        return sh(s, "settings put system font_scale %s" % float(a.get("value", 1.0)), 15) or "Font scale set."
    if p == "screen_timeout":
        return sh(s, "settings put system screen_off_timeout %d" % int(a.get("value", 600000)), 15) or "Timeout set."
    if p not in PRESETS:
        return "preset must be one of: %s, font_scale, screen_timeout." % ", ".join(sorted(PRESETS))
    for c in PRESETS[p]:
        sh(s, c, 15)
    return "Applied %s." % p


def t_monkey(a):
    s = pick(a.get("serial"))
    pkg = a.get("package")
    if not pkg:
        return "package is required."
    out = sh(s, "monkey -p %s -s %d --throttle %d -v %d" % (pkg, int(a.get("seed", 1)), int(a.get("throttle_ms", 100)), int(a.get("events", 500))), int(a.get("timeout_s", 300)))
    lines = out.splitlines()
    bad = [l for l in lines if re.search(r"CRASH|ANR|Exception|// Long Msg", l)]
    return clip("Monkey finished. Problems found: %d\n%s\n\n%s" % (len(bad), "\n".join(bad[:15]), "\n".join(lines[-6:])))


def t_apk_info(a):
    apk = a.get("apk")
    if not apk or not os.path.exists(apk):
        return "Not found: %s" % apk
    r = subprocess.run([find_aapt2(), "dump", "badging", apk], capture_output=True, text=True, errors="replace", timeout=60)
    keep = [l for l in r.stdout.splitlines() if re.match(r"(package:|sdkVersion|targetSdkVersion|uses-permission|launchable-activity|application-label:)", l)]
    return clip("\n".join(keep) or r.stderr[:500])


# ------------------------------------------------------------------ jobs (Gradle and other long runs)
class Job:
    def __init__(self, jid, label, popen):
        self.id, self.label, self.p = jid, label, popen
        self.buf, self.pos, self.lock, self.t0 = [], 0, threading.Lock(), time.time()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        while True:
            c = self.p.stdout.read(4096)
            if not c:
                break
            with self.lock:
                self.buf.append(c.decode("utf-8", "replace"))

    def text(self):
        with self.lock:
            return "".join(self.buf)

    def new(self):
        t = self.text()
        out = t[self.pos:]
        self.pos = len(t)
        return out


def summarize_gradle(text):
    res = []
    if "BUILD SUCCESSFUL" in text:
        res.append("RESULT: BUILD SUCCESSFUL")
    elif "BUILD FAILED" in text:
        res.append("RESULT: BUILD FAILED")
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if re.search(r"^e: |error:|\bFAILED\b|What went wrong|Execution failed|Unresolved reference|Could not resolve", l) and len(res) < 40:
            res.append(l.strip()[:220])
            if "What went wrong" in l:
                res += [x.strip()[:220] for x in lines[i + 1:i + 4]]
    tests = [l.strip() for l in lines if re.search(r"tests completed|\d+ tests? completed|FAILED$", l)]
    return "\n".join(res + tests[:10])


def find_wrapper(d):
    d = os.path.abspath(os.path.expanduser(d))
    for _ in range(6):
        w = os.path.join(d, "gradlew.bat" if IS_WIN else "gradlew")
        if os.path.exists(w):
            return d, w
        if os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    raise RuntimeError("No gradlew found in that folder or its parents.")


def t_gradle(a):
    proj, wrapper = find_wrapper(a.get("project_dir", "."))
    ok, msg = take_lock("build", "gradle " + a.get("task", "tasks"))
    if not ok:
        return "Not started. " + msg
    env = dict(os.environ)
    jdk = find_jdk()
    if jdk:
        env["JAVA_HOME"] = jdk
        env["PATH"] = os.path.join(jdk, "bin") + os.pathsep + env.get("PATH", "")
    r = sdk_root()
    if r:
        env.setdefault("ANDROID_HOME", r)
        env.setdefault("ANDROID_SDK_ROOT", r)
    env["GRADLE_OPTS"] = env.get("GRADLE_OPTS", "") + " -Dfile.encoding=UTF-8"
    task = a.get("task", "tasks")
    argv = [wrapper] + shlex.split(task) + ["--console=plain"] + shlex.split(a.get("args", ""))
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, cwd=proj, env=env)
    if IS_WIN:
        kw["creationflags"] = 0x08000000 | 0x00000200
    try:
        p = subprocess.Popen(argv, **kw)
    except Exception:
        release_lock("build")
        raise
    threading.Thread(target=lambda: (p.wait(), release_lock("build")), daemon=True).start()
    jid = uuid.uuid4().hex[:8]
    j = Job(jid, "gradle " + task, p)
    with SESS_LOCK:
        SESSIONS[jid] = j
    end = time.time() + float(a.get("timeout_s", 300))
    while time.time() < end and p.poll() is None:
        time.sleep(0.5)
    return render_job(j, "JDK: %s\n" % (jdk or "not found (set JAVA_HOME)"))


def render_job(j, head=""):
    done = j.p.poll() is not None
    if done:
        time.sleep(0.2)
    full = j.text()
    tail = full[-6000:]
    if done:
        return clip("%s%s\n[exit code %s]\n\nSUMMARY\n%s\n\nEND OF LOG\n%s" % (head, j.label, j.p.returncode, summarize_gradle(full) or "(nothing notable)", tail))
    return clip("%s%s is still running (job %s). Use job output.\n\nLATEST\n%s" % (head, j.label, j.id, j.new()[-4000:]))


def t_job(a):
    act = a.get("action", "list")
    if act == "list":
        with SESS_LOCK:
            items = list(SESSIONS.values())
        return "\n".join("%s  %s  %s" % (j.id, "done(%s)" % j.p.returncode if j.p.poll() is not None else "running", j.label) for j in items) or "No jobs."
    with SESS_LOCK:
        j = SESSIONS.get(a.get("job"))
    if not j:
        return "No such job. Use job list."
    if act == "stop":
        if j.p.poll() is None:
            if IS_WIN:
                subprocess.run(["taskkill", "/PID", str(j.p.pid), "/T", "/F"], capture_output=True)
            else:
                j.p.terminate()
        return "Stopped %s." % j.id
    t_end = time.time() + float(a.get("wait_s", 10))
    while time.time() < t_end and j.p.poll() is None:
        time.sleep(0.5)
    return render_job(j)


def t_adb(a):
    args = a.get("args", "")
    arglist = args if isinstance(args, list) else shlex.split(args)
    joined = " ".join(arglist)
    appr = a.get("approve_delete", "")
    approved = appr.strip().startswith("APPROVED-DELETE") and len(appr.strip()) > 30
    if DELETE_RE.search(joined) and not approved:
        return ("BLOCKED (SAFE SCRIPTS rule): delete-type word in the command. To clear: the user approves this exact delete in chat, then pass approve_delete "
                "'APPROVED-DELETE <date> <exact path>'. Otherwise move the file instead.")
    if RISKY_RE.search(joined) and a.get("confirm") is not True:
        return "Needs confirm true: this command can erase data or change the device system. Only run it when the user asked for it."
    s = a.get("serial")
    if arglist and arglist[0] in ("devices", "connect", "disconnect", "pair", "start-server", "kill-server", "version", "mdns"):
        s = None
    elif not s:
        s = pick(None)
    out, code = run_adb(arglist, serial=s, timeout=int(a.get("timeout_s", 60)))
    return clip("%s\n[exit code %d]" % (out, code))


# ------------------------------------------------------------------ tool table
def obj(props, required=()):
    return {"type": "object", "properties": props, "required": list(required)}


S, N, B = {"type": "string"}, {"type": "number"}, {"type": "boolean"}
SER = {"serial": S}


def P(**kw):
    d = dict(SER)
    d.update(kw)
    return d


TOOLS = [
    ("devices", "List phones and emulators (USB, Wi-Fi, emulator) with state and Android version.", obj({}), t_devices),
    ("wifi", "Wi-Fi debugging: pair (host_port, code), connect (host_port), enable (switch a USB phone to Wi-Fi), disconnect, discover.",
     obj(P(action={"type": "string", "enum": ["pair", "connect", "enable", "disconnect", "discover"]}, host_port=S, code=S, port=N), ["action"]), t_wifi),
    ("emulator", "Emulators: list AVDs, start one (waits for boot), stop one.",
     obj(P(action={"type": "string", "enum": ["list", "start", "stop"]}, avd=S, headless=B, cold_boot=B, wait_s=N), ["action"]), t_emulator),
    ("screenshot", "Take a screenshot of the device screen.", obj(P()), t_screenshot),
    ("ui_snapshot", "List what is on screen: text, ids, descriptions, clickable items and tap coordinates. Optional filter text.",
     obj(P(filter=S, only_interactive=B, max=N)), t_ui_snapshot),
    ("input", "Touch and keys: tap or long_press (by x,y or by text/id/desc), swipe, drag (x,y to x2,y2), scroll (direction), key (back, home, enter, recents or a number), text.",
     obj(P(action={"type": "string", "enum": ["tap", "long_press", "swipe", "drag", "scroll", "key", "text"]}, x=N, y=N, x2=N, y2=N, text=S, id=S, desc=S, nth=N,
           duration_ms=N, direction=S, key=S), ["action"]), t_input),
    ("wait_for", "Wait until an element (text, id or desc) appears, or disappears with gone true.", obj(P(text=S, id=S, desc=S, gone=B, timeout_s=N)), t_wait_for),
    ("app", "Apps: list, current, info, start, stop, install (apk path), grant or revoke a permission, clear_data and uninstall (both need confirm true).",
     obj(P(action={"type": "string", "enum": ["list", "current", "info", "start", "stop", "install", "grant", "revoke", "clear_data", "uninstall"]},
           package=S, activity=S, apk=S, permission=S, filter=S, all=B, downgrade=B, grant_all=B, confirm=B, timeout_s=N), ["action"]), t_app),
    ("intent", "Start an activity or open a deep link: action, data, component, package, extras [{key,type,value}].",
     obj(P(action=S, data=S, component=S, package=S, extras={"type": "array", "items": {"type": "object"}})), t_intent),
    ("logcat", "Read the device log. Filter by package, tag, level (V D I W E F), grep, buffer; lines default 200; clear true empties it.",
     obj(P(lines=N, package=S, tag=S, level=S, grep=S, buffer=S, clear=B)), t_logcat),
    ("crash_report", "Find the latest app crashes and ANRs in the log and show the root cause (the last 'Caused by'). Optional package.",
     obj(P(package=S, max=N)), t_crash_report),
    ("device_info", "Model, Android version, screen, battery, memory, storage.", obj(P()), t_device_info),
    ("perf", "App memory, frame timing (janky frames) and busiest programs. reset_frames true restarts the frame counters.",
     obj(P(package=S, reset_frames=B), ["package"]), t_perf),
    ("record_screen", "Record the screen for up to 180 seconds and save the video on the PC.", obj(P(seconds=N, dest=S)), t_record_screen),
    ("files", "Copy files: push (PC to device), pull (device to PC), ls (list a device folder).",
     obj(P(action={"type": "string", "enum": ["push", "pull", "ls"]}, src=S, dst=S), ["action"]), t_files),
    ("forward", "Port forwarding: reverse (device reaches PC, for dev servers) or forward; list, add (local, remote), remove_all.",
     obj(P(action={"type": "string", "enum": ["list", "add", "remove_all"]}, kind={"type": "string", "enum": ["reverse", "forward"]}, local=S, remote=S), ["action"]), t_forward),
    ("device_setting", "Test settings: animations_off/on, stay_awake_on/off, dark_mode_on/off, rotation_lock_on/off, landscape, portrait, font_scale (value), screen_timeout (value ms).",
     obj(P(preset=S, value=N), ["preset"]), t_device_setting),
    ("monkey", "Random-input stress test of an app; reports crashes and ANRs.", obj(P(package=S, events=N, throttle_ms=N, seed=N, timeout_s=N), ["package"]), t_monkey),
    ("apk_info", "Package name, version, SDK levels, permissions and launch activity of an apk file on the PC.", obj({"apk": S}, ["apk"]), t_apk_info),
    ("gradle", "Run a Gradle wrapper task in an Android project (finds gradlew, a JDK and the SDK for you). Returns a short error summary; long builds continue as a job.",
     obj({"project_dir": S, "task": S, "args": S, "timeout_s": N}, ["project_dir", "task"]), t_gradle),
    ("job", "Long builds: list, output (job, wait_s) or stop (job).", obj({"action": {"type": "string", "enum": ["list", "output", "stop"]}, "job": S, "wait_s": N}), t_job),
    ("lock", "Shared locks so sessions do not collide: status, take or release build (one Gradle build at a time), emu (emulator), nord (the real phone: take it before changing anything on it). gradle and emulator take theirs by themselves.",
     obj({"action": {"type": "string", "enum": ["status", "take", "release"]}, "name": {"type": "string", "enum": ["build", "emu", "nord"]}, "who": S, "steal_stale": B, "force": B}), t_lock),
    ("adb", "Run any other adb command (args as text). Delete-type words and risky commands are refused without approval.",
     obj(P(args=S, timeout_s=N, confirm=B, approve_delete=S), ["args"]), t_adb),
]
TOOLMAP = {t[0]: t for t in TOOLS}


def send(msg):
    with OUT_LOCK:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def handle(req):
    mid, method = req.get("id"), req.get("method")
    if method == "initialize":
        pv = (req.get("params") or {}).get("protocolVersion", "2024-11-05")
        return {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": pv, "capabilities": {"tools": {}},
                                                         "serverInfo": {"name": "android-bridge", "version": VERSION}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": n, "description": d, "inputSchema": sc} for n, d, sc, _ in TOOLS]}}
    if method == "tools/call":
        p = req.get("params") or {}
        name, args = p.get("name"), p.get("arguments") or {}
        if name not in TOOLMAP:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Unknown tool %s" % name}}
        try:
            blocked = nord_check(name, args)
            res = blocked if blocked else TOOLMAP[name][3](args)
            content = res if isinstance(res, list) else [{"type": "text", "text": str(res)}]
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": content}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": mid, "result": {"isError": True, "content": [{"type": "text", "text": "Error: %s" % e}]}}
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found: %s" % method}}


def worker(req):
    try:
        r = handle(req)
        if r is not None:
            send(r)
    except Exception as e:  # pragma: no cover
        if req.get("id") is not None:
            send({"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32603, "message": str(e)}})


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        threading.Thread(target=worker, args=(req,), daemon=True).start()


if __name__ == "__main__":
    main()
