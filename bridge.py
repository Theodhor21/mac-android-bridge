#!/usr/bin/env python3
"""Mac Android Bridge — pick files on your Mac or your Android phone and copy them either way.

Runs a small web page on this Mac only (127.0.0.1, random port, secret token) and talks to the
phone with adb. Closes itself when you close the tab, and stops adb's background server again
if it wasn't running before.

https://github.com/Theodhor21/mac-android-bridge · MIT License
"""
import http.server
import json
import os
import posixpath
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

APP_NAME = "Mac Android Bridge"
STATE_FILE = os.path.expanduser("~/Library/Caches/mac-android-bridge.json")
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "bmp", "tif", "tiff", "dng", "avif"}
VIDEO_EXT = {"mp4", "mov", "m4v", "3gp", "mkv", "webm", "avi"}
IDLE_TIMEOUT = 300   # seconds without any request from the page → quit
BYE_GRACE = 10       # seconds after the tab closes → quit (unless it's reloaded)


# ---------------------------------------------------------------- adb

def find_adb():
    found = shutil.which("adb")
    if found:
        return found
    candidates = ["/opt/homebrew/bin/adb", "/usr/local/bin/adb"]
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(env):
            candidates.append(os.path.join(os.environ[env], "platform-tools", "adb"))
    candidates.append(os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"))
    for c in candidates:
        if os.access(c, os.X_OK):
            return c
    sys.exit("adb not found. Install it with: brew install --cask android-platform-tools")


ADB = find_adb()


def adb_server_running():
    port = int(os.environ.get("ANDROID_ADB_SERVER_PORT", "5037"))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def adb(serial, *args, timeout=60, binary=False):
    cmd = [ADB] + (["-s", serial] if serial else []) + list(args)
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    return r if binary else subprocess.CompletedProcess(
        r.args, r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace"))


def phone_sh(serial, script, timeout=60):
    """Run a shell command on the phone; returns stdout text."""
    return adb(serial, "shell", script, timeout=timeout).stdout.replace("\r", "")


def devices():
    """Connected devices. Right after adb starts, phones show as unauthorized for a moment
    while the USB-debugging handshake runs, so wait up to ~8 s for them to settle."""
    adb(None, "start-server", timeout=30)
    rows = []
    for _ in range(16):
        rows = []
        for line in adb(None, "devices", "-l").stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 2:
                continue
            model = next((p[6:].replace("_", " ") for p in parts[2:] if p.startswith("model:")), parts[0])
            rows.append({"serial": parts[0], "state": parts[1], "name": model})
        if all(r["state"] == "device" for r in rows):
            break
        time.sleep(0.5)
    return rows


# ---------------------------------------------------------------- listing

def ext_of(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def kind_of(name, is_dir):
    if is_dir:
        return "dir"
    e = ext_of(name)
    return "image" if e in IMAGE_EXT else "video" if e in VIDEO_EXT else "file"


def list_phone(serial, path):
    # trailing slash so find follows links like /sdcard → /storage/emulated/0
    script = ("find %s -mindepth 1 -maxdepth 1 ! -name '.*' -exec stat -c '%%F|%%Y|%%s|%%n' {} + 2>/dev/null"
              % shlex.quote(path.rstrip("/") + "/"))
    items = []
    for line in phone_sh(serial, script).splitlines():
        parts = line.split("|", 3)
        if len(parts) != 4:
            continue
        ftype, mtime, size, full = parts
        is_dir = ftype == "directory" or ftype == "symbolic link"
        name = posixpath.basename(full.rstrip("/"))
        items.append({"name": name, "path": posixpath.join(path, name), "dir": is_dir,
                      "size": 0 if is_dir else int(size), "mtime": int(mtime), "kind": kind_of(name, is_dir)})
    return items


def list_mac(path):
    items = []
    with os.scandir(path) as it:
        for e in it:
            if e.name.startswith("."):
                continue
            try:
                st = e.stat()
                is_dir = e.is_dir()
            except OSError:
                continue
            if not is_dir and not e.is_file():
                continue
            items.append({"name": e.name, "path": e.path, "dir": is_dir, "size": 0 if is_dir else st.st_size,
                          "mtime": int(st.st_mtime), "kind": kind_of(e.name, is_dir)})
    return items


# ---------------------------------------------------------------- thumbnails

THUMB_CACHE = {}
THUMB_LOCK = threading.Semaphore(4)
THUMB_DIR = None   # created in main(), removed on exit


def embedded_jpeg_thumb(head):
    """Most cameras and phones store a small JPEG preview inside the photo's EXIF data,
    right at the start of the file. Find it so we don't have to read the whole photo."""
    if not head.startswith(b"\xff\xd8"):
        return None
    i = head.find(b"\xff\xd8\xff", 2)
    if i < 0:
        return None
    j = head.find(b"\xff\xd9", i)
    if j < 0:
        return None
    t = head[i:j + 2]
    return t if len(t) > 800 else None


def sips_thumb(src):
    out = os.path.join(THUMB_DIR, secrets.token_hex(8) + ".jpg")
    r = subprocess.run(["sips", "-s", "format", "jpeg", "-Z", "320", src, "--out", out],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if r.returncode != 0 or not os.path.exists(out):
        return None
    with open(out, "rb") as f:
        data = f.read()
    os.remove(out)
    return data


def thumb(side, serial, path):
    key = (side, serial, path)
    if key in THUMB_CACHE:
        return THUMB_CACHE[key]
    data = None
    with THUMB_LOCK:
        if side == "mac":
            try:
                if ext_of(path) in ("jpg", "jpeg"):
                    with open(path, "rb") as f:
                        data = embedded_jpeg_thumb(f.read(262144))
                if data is None:
                    data = sips_thumb(path)
            except (OSError, subprocess.SubprocessError):
                data = None
        else:
            if ext_of(path) in ("jpg", "jpeg"):
                r = adb(serial, "exec-out", "head -c 262144 %s" % shlex.quote(path), binary=True, timeout=30)
                data = embedded_jpeg_thumb(r.stdout)
            if data is None and ext_of(path) in IMAGE_EXT:
                # no preview inside: copy the photo over and shrink it on the Mac
                tmp = os.path.join(THUMB_DIR, secrets.token_hex(8) + "." + ext_of(path))
                if adb(serial, "pull", path, tmp, timeout=120).returncode == 0:
                    data = sips_thumb(tmp)
                if os.path.exists(tmp):
                    os.remove(tmp)
    if len(THUMB_CACHE) > 5000:
        THUMB_CACHE.clear()
    THUMB_CACHE[key] = data
    return data


# ---------------------------------------------------------------- copying

JOB = None
JOB_LOCK = threading.Lock()


def phone_size(serial, path):
    """Exact size for a file (needed to spot files that are already there), du for a folder."""
    qp = shlex.quote(path)
    out = phone_sh(serial, "if [ -d %s ]; then echo D $(du -sk %s 2>/dev/null); else echo F $(stat -c %%s %s 2>/dev/null); fi"
                   % (qp, qp, qp)).split()
    if len(out) >= 2 and out[1].isdigit():
        return int(out[1]) * (1024 if out[0] == "D" else 1)
    return 0


def mac_size(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def unique_name(name, taken):
    """photo.jpg → photo (2).jpg, photo (3).jpg … whichever is free."""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    n = 2
    while True:
        cand = "%s (%d)%s" % (stem, n, "." + ext if ext else "")
        if not taken(cand):
            return cand
        n += 1


def phone_is_dir(serial, path):
    return phone_sh(serial, "[ -d %s ] && echo D" % shlex.quote(path)).strip() == "D"


def phone_free(serial):
    out = phone_sh(serial, "stat -f -c '%a %S' /sdcard").split()
    return int(out[0]) * int(out[1]) if len(out) == 2 else None


def run_job(job):
    serial, dest, to_mac = job["serial"], job["dest"], job["direction"] == "to_mac"
    try:
        # sizes first, so the progress bar is by bytes
        sizes = []
        for p in job["items"]:
            sizes.append(phone_size(serial, p) if to_mac else mac_size(p))
        job["total_bytes"] = sum(sizes)
        free = shutil.disk_usage(dest).free if to_mac else phone_free(serial)
        if free is not None and job["total_bytes"] > free:
            job["errors"].append("Not enough space: need %s, %s free." % (human(job["total_bytes"]), human(free)))
            return
        if not to_mac:
            phone_sh(serial, "mkdir -p %s" % shlex.quote(dest))
            existing = {i["name"]: i["size"] for i in list_phone(serial, dest) if not i["dir"]}
        for src, size in zip(job["items"], sizes):
            if job["cancel"]:
                job["cancelled"] = True
                break
            name = posixpath.basename(src.rstrip("/")) if to_mac else os.path.basename(src.rstrip("/"))
            job["current"] = name
            src_is_dir = phone_is_dir(serial, src) if to_mac else os.path.isdir(src)
            if src_is_dir:
                # folders are merged into a folder of the same name at the destination
                out_name = name
            else:
                there = (os.path.getsize(os.path.join(dest, name)) if os.path.isfile(os.path.join(dest, name)) else None) \
                    if to_mac else existing.get(name)
                if there == size:          # same name and size → it's the same file, skip it
                    job["skipped"] += 1
                    job["done_bytes"] += size
                    job["done_items"] += 1
                    continue
                # a different file with this name is already there → keep both: "name (2).ext"
                taken = (lambda n: os.path.exists(os.path.join(dest, n))) if to_mac else (lambda n: n in existing)
                out_name = unique_name(name, taken) if there is not None else name
            target = os.path.join(dest, out_name) if to_mac else posixpath.join(dest, out_name)
            job["current_target"] = target if to_mac and not src_is_dir else None
            if src_is_dir:
                cmd = ["pull", "-a", src, dest + "/"] if to_mac else ["push", src, dest + "/"]
            else:
                cmd = ["pull", "-a", src, target] if to_mac else ["push", src, target]
            proc = subprocess.Popen([ADB, "-s", serial] + cmd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            job["proc"] = proc
            out = proc.communicate()[0].decode("utf-8", "replace")
            job["proc"] = None
            if job["cancel"] or proc.returncode != 0:
                # don't leave a half-copied file behind (we only ever write new names, so this is safe)
                if src_is_dir:
                    job["errors"].append("%s: folder only partly copied" % name)
                elif to_mac:
                    if os.path.isfile(target):
                        os.remove(target)
                else:
                    phone_sh(serial, "rm -f %s" % shlex.quote(target))
            if job["cancel"]:
                job["cancelled"] = True
                break
            if proc.returncode != 0:
                job["errors"].append("%s: %s" % (name, out.strip().splitlines()[-1] if out.strip() else "failed"))
            else:
                job["copied"] += 1
                if out_name != name:
                    job["renamed"] += 1
                if not to_mac and not src_is_dir:
                    existing[out_name] = size
            job["done_bytes"] += size
            job["done_items"] += 1
            job["current_target"] = None
        if not to_mac and job["copied"]:
            # let Android index new photos/videos so they show up in Google Photos
            phone_sh(serial, "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d %s >/dev/null 2>&1"
                     % shlex.quote("file://" + dest))
    except Exception as e:  # report, don't crash the server
        job["errors"].append(str(e))
    finally:
        job["finished"] = True
        job["proc"] = None


def human(b):
    b = float(b)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            return ("%.0f %s" if unit in ("bytes", "KB", "MB") else "%.1f %s") % (b, unit)
        b /= 1024


def job_status():
    j = JOB
    if j is None:
        return {"active": False}
    done = j["done_bytes"]
    t = j.get("current_target")
    if t and os.path.isfile(t):   # partial file being pulled: count what's arrived so far
        done += os.path.getsize(t)
    return {"active": not j["finished"], "finished": j["finished"], "direction": j["direction"],
            "dest": j["dest"], "total_items": len(j["items"]), "done_items": j["done_items"],
            "total_bytes": j["total_bytes"], "done_bytes": min(done, j["total_bytes"]) if j["total_bytes"] else done,
            "current": j["current"], "copied": j["copied"], "skipped": j["skipped"], "renamed": j["renamed"],
            "errors": j["errors"], "cancelled": j["cancelled"]}


# ---------------------------------------------------------------- web server

TOKEN = secrets.token_urlsafe(24)
LAST_SEEN = time.time()
BYE_AT = None
QUIT = threading.Event()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "MacAndroidBridge"

    def log_message(self, fmt, *args):
        pass

    # --- helpers
    def send(self, code, body=b"", ctype="application/json", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if ctype != "image/jpeg" else "private, max-age=3600")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj).encode())

    def allowed(self):
        # only this Mac's page: right Host (blocks DNS rebinding) and the secret token
        if self.headers.get("Host") != "127.0.0.1:%d" % self.server.server_address[1]:
            return False
        cookie = self.headers.get("Cookie", "")
        return ("mab=" + TOKEN) in cookie.replace(" ", "").split(";")

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    # --- routes
    def do_GET(self):
        global LAST_SEEN, BYE_AT
        url = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if self.headers.get("Host") != "127.0.0.1:%d" % self.server.server_address[1]:
            self.send(403, b"Forbidden", "text/plain")
            return
        if url.path == "/" and q.get("t") == TOKEN:
            self.send(302, headers={"Location": "/app",
                                    "Set-Cookie": "mab=%s; Path=/; HttpOnly; SameSite=Strict" % TOKEN})
            return
        if not self.allowed():
            self.send(403, b"Forbidden", "text/plain")
            return
        LAST_SEEN, BYE_AT = time.time(), None
        try:
            if url.path == "/app":
                self.send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif url.path == "/api/devices":
                self.json(devices())
            elif url.path == "/api/list":
                side, path = q.get("side"), q.get("path", "")
                if side == "mac":
                    path = os.path.expanduser(path or "~")
                    self.json({"path": path, "items": list_mac(path)})
                else:
                    path = path or "/sdcard"
                    self.json({"path": path, "items": list_phone(q.get("serial"), path)})
            elif url.path == "/api/thumb":
                data = thumb(q.get("side"), q.get("serial"), q.get("path", ""))
                self.send(200, data, "image/jpeg") if data else self.send(404, b"", "text/plain")
            elif url.path == "/api/job":
                self.json(job_status())
            elif url.path == "/api/home":
                self.json({"home": os.path.expanduser("~")})
            else:
                self.send(404, b"Not found", "text/plain")
        except (OSError, subprocess.SubprocessError) as e:
            self.json({"error": str(e)}, 500)

    def do_POST(self):
        global LAST_SEEN, BYE_AT, JOB
        if not self.allowed():
            self.send(403, b"Forbidden", "text/plain")
            return
        url = urllib.parse.urlparse(self.path)
        if url.path == "/api/bye":            # tab closed (sendBeacon)
            BYE_AT = time.time() + BYE_GRACE
            self.send(204)
            return
        LAST_SEEN, BYE_AT = time.time(), None
        data = self.body()
        if url.path == "/api/ping":
            self.json({"ok": True})
        elif url.path == "/api/copy":
            with JOB_LOCK:
                if JOB and not JOB["finished"]:
                    self.json({"error": "A copy is already running."}, 409)
                    return
                items = [p for p in data.get("items", []) if isinstance(p, str) and p]
                if not items or not data.get("dest") or data.get("direction") not in ("to_mac", "to_phone"):
                    self.json({"error": "Nothing to copy."}, 400)
                    return
                JOB = {"direction": data["direction"], "serial": data.get("serial"), "dest": data["dest"],
                       "items": items, "total_bytes": 0, "done_bytes": 0, "done_items": 0, "current": "",
                       "current_target": None, "copied": 0, "skipped": 0, "renamed": 0, "errors": [], "cancel": False,
                       "cancelled": False, "finished": False, "proc": None}
                threading.Thread(target=run_job, args=(JOB,), daemon=True).start()
            self.json({"ok": True})
        elif url.path == "/api/cancel":
            if JOB and not JOB["finished"]:
                JOB["cancel"] = True
                if JOB.get("proc"):
                    JOB["proc"].terminate()
            self.json({"ok": True})
        elif url.path == "/api/reveal":
            path = data.get("path", "")
            subprocess.run(["open", path] if os.path.isdir(path) else ["open", "-R", path], stdin=subprocess.DEVNULL)
            self.json({"ok": True})
        elif url.path == "/api/mkdir":
            side, path = data.get("side"), data.get("path", "")
            if side == "mac":
                os.makedirs(path, exist_ok=True)
            else:
                phone_sh(data.get("serial"), "mkdir -p %s" % shlex.quote(path))
            self.json({"ok": True})
        elif url.path == "/api/quit":
            self.json({"ok": True})
            QUIT.set()
        else:
            self.send(404, b"Not found", "text/plain")


def watchdog():
    while not QUIT.wait(2):
        busy = JOB is not None and not JOB["finished"]
        if busy:
            continue
        if (BYE_AT and time.time() > BYE_AT) or time.time() - LAST_SEEN > IDLE_TIMEOUT:
            QUIT.set()


def already_running():
    """If another copy is running, just reopen its page."""
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        os.kill(st["pid"], 0)
        with socket.create_connection(("127.0.0.1", st["port"]), timeout=0.5):
            pass
        return "http://127.0.0.1:%d/?t=%s" % (st["port"], st["token"])
    except (OSError, ValueError, KeyError):
        return None


def main():
    url = already_running()
    if url:
        if not os.environ.get("BRIDGE_NO_OPEN"):
            subprocess.run(["open", url])
        print(url, flush=True)
        return
    global THUMB_DIR
    THUMB_DIR = tempfile.mkdtemp(prefix="mab-thumbs-")
    adb_was_running = adb_server_running()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump({"pid": os.getpid(), "port": port, "token": TOKEN}, f)
    os.chmod(STATE_FILE, 0o600)
    url = "http://127.0.0.1:%d/?t=%s" % (port, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    print(url, flush=True)
    if not os.environ.get("BRIDGE_NO_OPEN"):
        subprocess.run(["open", url])
    try:
        QUIT.wait()
    except KeyboardInterrupt:
        pass
    srv.shutdown()
    try:
        os.remove(STATE_FILE)
    except OSError:
        pass
    shutil.rmtree(THUMB_DIR, ignore_errors=True)
    if not adb_was_running:   # leave nothing running in the background
        subprocess.run([ADB, "kill-server"], stdin=subprocess.DEVNULL, capture_output=True)


# ---------------------------------------------------------------- the page

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mac Android Bridge</title>
<style>
:root { --bg:#f5f5f7; --pane:#fff; --line:#e3e3e8; --text:#1d1d1f; --muted:#6e6e73; --accent:#0a66d8; --sel:#dbe9ff; --selline:#0a66d8; }
@media (prefers-color-scheme: dark) { :root { --bg:#1c1c1e; --pane:#262628; --line:#3a3a3c; --text:#f2f2f7; --muted:#a1a1a6; --accent:#3b8cff; --sel:#1f3a5f; --selline:#3b8cff; } }
* { box-sizing:border-box; }
body { margin:0; font:14px -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif; background:var(--bg); color:var(--text); height:100vh; display:flex; flex-direction:column; }
header { display:flex; align-items:center; gap:12px; padding:10px 16px; border-bottom:1px solid var(--line); background:var(--pane); }
header h1 { font-size:15px; margin:0; font-weight:600; }
header .grow { flex:1; }
select, button { font:inherit; color:inherit; }
button { border:1px solid var(--line); background:var(--pane); border-radius:7px; padding:5px 11px; cursor:pointer; }
button:hover:not(:disabled) { border-color:var(--muted); }
button:disabled { opacity:.45; cursor:default; }
button.primary { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }
select { border:1px solid var(--line); background:var(--pane); border-radius:7px; padding:4px 8px; }
main { flex:1; display:grid; grid-template-columns:1fr 1fr; gap:12px; padding:12px; min-height:0; }
.pane { background:var(--pane); border:1px solid var(--line); border-radius:12px; display:flex; flex-direction:column; min-height:0; }
.pane.drop { outline:3px dashed var(--accent); outline-offset:-6px; }
.ptitle { display:flex; align-items:center; gap:8px; padding:10px 12px 6px; }
.ptitle b { font-size:15px; }
.places { display:flex; gap:6px; flex-wrap:wrap; padding:0 12px 6px; }
.places button { padding:2px 9px; font-size:12px; border-radius:20px; }
.crumbs { padding:4px 12px 8px; color:var(--muted); font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; border-bottom:1px solid var(--line); display:flex; gap:6px; align-items:center; }
.crumbs span { cursor:pointer; } .crumbs span:hover { color:var(--accent); }
.tools { display:flex; gap:6px; align-items:center; padding:6px 12px; border-bottom:1px solid var(--line); font-size:12px; color:var(--muted); }
.tools .grow { flex:1; }
.tools button, .tools select { font-size:12px; padding:2px 8px; }
.grid { flex:1; overflow:auto; padding:10px; display:grid; grid-template-columns:repeat(auto-fill, minmax(118px, 1fr)); gap:8px; align-content:start; }
.tile { border:2px solid transparent; border-radius:10px; padding:6px; cursor:default; user-select:none; text-align:center; }
.tile:hover { background:var(--bg); }
.tile.sel { background:var(--sel); border-color:var(--selline); }
.thumb { width:100%; aspect-ratio:1; border-radius:6px; background:var(--bg); display:flex; align-items:center; justify-content:center; font-size:40px; overflow:hidden; }
.thumb img { width:100%; height:100%; object-fit:cover; }
.name { font-size:12px; margin-top:5px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.meta { font-size:11px; color:var(--muted); }
.empty, .msg { color:var(--muted); padding:30px; text-align:center; grid-column:1/-1; }
footer { display:grid; grid-template-columns:1fr 1fr; gap:12px; padding:0 12px 12px; }
footer div { display:flex; gap:8px; align-items:center; font-size:12px; color:var(--muted); }
footer .r { justify-content:flex-end; }
#overlay { position:fixed; inset:0; background:rgba(0,0,0,.35); display:none; align-items:center; justify-content:center; }
#overlay .box { background:var(--pane); border-radius:14px; padding:22px; width:min(460px, 90vw); box-shadow:0 10px 40px rgba(0,0,0,.3); }
.bar { height:8px; background:var(--bg); border-radius:4px; overflow:hidden; margin:14px 0 8px; }
.bar div { height:100%; width:0; background:var(--accent); transition:width .3s; }
#ovText { font-size:13px; color:var(--muted); min-height:36px; white-space:pre-wrap; }
#ovBtns { display:flex; gap:8px; justify-content:flex-end; margin-top:14px; }
</style></head>
<body>
<header>
  <h1>Mac ⇄ Android</h1>
  <span class="grow"></span>
  <label>Phone: <select id="dev"></select></label>
  <button id="refresh" title="Look for phones again">↻</button>
  <button id="quit">Quit</button>
</header>
<main>
  <section class="pane" id="mac"></section>
  <section class="pane" id="phone"></section>
</main>
<footer>
  <div><button class="primary" id="toPhone" disabled>Copy to Phone →</button><span id="toPhoneInfo"></span></div>
  <div class="r"><span id="toMacInfo"></span><button class="primary" id="toMac" disabled>← Copy to Mac</button></div>
</footer>
<div id="overlay"><div class="box">
  <b id="ovTitle">Copying…</b>
  <div class="bar"><div id="ovBar"></div></div>
  <div id="ovText"></div>
  <div id="ovBtns"></div>
</div></div>
<script>
"use strict";
const $ = (id) => document.getElementById(id);
const api = async (path, body) => {
  const r = await fetch(path, body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).error || m; } catch (e) {} throw new Error(m); }
  return r.status === 204 ? null : r.json();
};
const human = (b) => b >= 1073741824 ? (b / 1073741824).toFixed(1) + " GB" : b >= 1048576 ? Math.round(b / 1048576) + " MB" : b >= 1024 ? Math.round(b / 1024) + " KB" : b + " bytes";
const day = (t) => new Date(t * 1000).toLocaleDateString(undefined, {year: "numeric", month: "short", day: "numeric"});
const icon = {dir: "📁", image: "🖼️", video: "🎬", file: "📄"};
let serial = "", home = "";

function makePane(side) {
  const el = $(side);
  const S = {side, el, path: "", items: [], sel: new Set(), last: -1, sort: side === "phone" ? "date" : "name"};
  const title = side === "mac" ? "This Mac" : "Phone";
  el.innerHTML = '<div class="ptitle"><b></b></div><div class="places"></div><div class="crumbs"></div>' +
    '<div class="tools"><button data-a="up" title="Up one folder">↑</button><button data-a="all">Select all</button>' +
    '<button data-a="none">Select none</button><span class="grow"></span><span class="count"></span>' +
    '<select data-a="sort"><option value="name">Name</option><option value="date">Newest</option><option value="size">Largest</option></select></div>' +
    '<div class="grid"></div>';
  el.querySelector(".ptitle b").textContent = title;
  const grid = el.querySelector(".grid");
  const sortSel = el.querySelector("select");
  sortSel.value = S.sort;
  const places = side === "mac"
    ? [["Home", "~"], ["Desktop", "~/Desktop"], ["Downloads", "~/Downloads"], ["Pictures", "~/Pictures"], ["Documents", "~/Documents"]]
    : [["Camera", "/sdcard/DCIM/Camera"], ["Download", "/sdcard/Download"], ["Pictures", "/sdcard/Pictures"], ["Screenshots", "/sdcard/Pictures/Screenshots"], ["Phone storage", "/sdcard"]];
  const pl = el.querySelector(".places");
  for (const [label, p] of places) {
    const b = document.createElement("button"); b.textContent = label; b.onclick = () => S.open(p.replace(/^~/, home)); pl.appendChild(b);
  }
  el.querySelector('[data-a="up"]').onclick = () => {
    const up = S.path.replace(/\/[^\/]+\/?$/, "") || "/";
    if (side === "phone" && !up.startsWith("/sdcard")) return;
    S.open(up);
  };
  el.querySelector('[data-a="all"]').onclick = () => { S.items.forEach((it) => S.sel.add(it.path)); S.render(); };
  el.querySelector('[data-a="none"]').onclick = () => { S.sel.clear(); S.render(); };
  sortSel.onchange = () => { S.sort = sortSel.value; S.render(); };

  S.open = async (path) => {
    if (side === "phone" && !serial) { grid.innerHTML = '<div class="msg">Connect a phone with USB debugging on, then press ↻.</div>'; S.items = []; S.path = ""; S.sel.clear(); S.crumbs(); updateFooter(); return; }
    grid.innerHTML = '<div class="msg">Loading…</div>';
    try {
      const r = await api("/api/list?side=" + side + "&serial=" + encodeURIComponent(serial) + "&path=" + encodeURIComponent(path));
      S.path = r.path; S.items = r.items; S.sel.clear(); S.last = -1; S.render(); S.crumbs();
    } catch (e) { grid.innerHTML = ""; const m = document.createElement("div"); m.className = "msg"; m.textContent = e.message === "Failed to fetch" || e.message === "Load failed" ? "Mac Android Bridge has been closed. Open it again to continue." : "Can't open this folder: " + e.message; grid.appendChild(m); }
  };
  S.crumbs = () => {
    const c = el.querySelector(".crumbs"); c.innerHTML = "";
    // on the Mac, show "Home › …" instead of /Users/<name>/…
    let acc = "", rest = S.path;
    if (side === "mac" && home && (S.path === home || S.path.startsWith(home + "/"))) {
      const h = document.createElement("span"); h.textContent = "Home"; h.onclick = () => S.open(home); c.appendChild(h);
      acc = home; rest = S.path.slice(home.length);
    }
    const parts = rest.split("/").filter(Boolean);
    const offset = c.childNodes.length;
    parts.forEach((p, i) => {
      acc += "/" + p;
      const target = acc;
      if (i || offset) c.appendChild(document.createTextNode("›"));
      const s = document.createElement("span"); s.textContent = p; s.onclick = () => S.open(target);
      if (side === "phone" && !target.startsWith("/sdcard")) s.onclick = null;
      c.appendChild(s);
    });
  };
  S.sorted = () => {
    const by = {name: (a, b) => a.name.localeCompare(b.name, undefined, {numeric: true, sensitivity: "base"}),
                date: (a, b) => b.mtime - a.mtime, size: (a, b) => b.size - a.size};
    return S.items.slice().sort((a, b) => (b.dir - a.dir) || (a.dir && b.dir ? by.name(a, b) : by[S.sort](a, b)));
  };
  S.render = () => {
    const list = S.sorted();
    S.view = list;
    grid.innerHTML = "";
    if (!list.length) { grid.innerHTML = '<div class="empty">This folder is empty.</div>'; }
    list.forEach((it, idx) => {
      const t = document.createElement("div"); t.className = "tile" + (S.sel.has(it.path) ? " sel" : ""); t.draggable = true;
      const th = document.createElement("div"); th.className = "thumb";
      if (it.kind === "image") {
        const img = document.createElement("img"); img.loading = "lazy"; img.alt = "";
        img.src = "/api/thumb?side=" + side + "&serial=" + encodeURIComponent(serial) + "&path=" + encodeURIComponent(it.path);
        img.onerror = () => { th.textContent = icon.image; };
        th.appendChild(img);
      } else th.textContent = icon[it.kind];
      const n = document.createElement("div"); n.className = "name"; n.textContent = it.name; n.title = it.name;
      const m = document.createElement("div"); m.className = "meta"; m.textContent = it.dir ? "Folder" : human(it.size) + " · " + day(it.mtime);
      t.append(th, n, m);
      t.onclick = (ev) => S.click(idx, ev);
      t.ondblclick = () => { if (it.dir) S.open(it.path); };
      t.ondragstart = (ev) => { if (!S.sel.has(it.path)) { S.sel.clear(); S.sel.add(it.path); S.render(); } ev.dataTransfer.setData("text/x-bridge", side); ev.dataTransfer.effectAllowed = "copy"; };
      grid.appendChild(t);
    });
    let bytes = 0; S.items.forEach((it) => { if (S.sel.has(it.path)) bytes += it.size; });
    el.querySelector(".count").textContent = S.sel.size ? S.sel.size + " selected" + (bytes ? " · " + human(bytes) : "") : S.items.length + " items";
    updateFooter();
  };
  S.click = (idx, ev) => {
    const it = S.view[idx];
    if (ev.shiftKey && S.last >= 0) {
      const [a, b] = [Math.min(S.last, idx), Math.max(S.last, idx)];
      for (let i = a; i <= b; i++) S.sel.add(S.view[i].path);
    } else if (S.sel.has(it.path)) S.sel.delete(it.path);
    else S.sel.add(it.path);
    S.last = idx; S.render();
  };
  // dropping tiles from the other pane copies them here
  el.ondragover = (ev) => { if (ev.dataTransfer.types.includes("text/x-bridge")) { ev.preventDefault(); el.classList.add("drop"); } };
  el.ondragleave = (ev) => { if (!el.contains(ev.relatedTarget)) el.classList.remove("drop"); };
  el.ondrop = (ev) => { el.classList.remove("drop"); const from = ev.dataTransfer.getData("text/x-bridge"); if (from && from !== side) { ev.preventDefault(); copy(from === "mac" ? "to_phone" : "to_mac"); } };
  return S;
}

const mac = makePane("mac"), phone = makePane("phone");

function updateFooter() {
  const dn = $("dev").selectedOptions[0];
  const pname = dn ? dn.textContent : "phone";
  $("toPhone").disabled = !mac.sel.size || !serial || !phone.path;
  $("toMac").disabled = !phone.sel.size || !mac.path;
  $("toPhoneInfo").textContent = mac.sel.size && phone.path ? mac.sel.size + " item(s) into " + pname + ": " + phone.path.replace(/^\/sdcard/, "") : "Select files on the Mac, open a folder on the phone";
  $("toMacInfo").textContent = phone.sel.size && mac.path ? phone.sel.size + " item(s) into " + mac.path.replace(home, "~") : "Select files on the phone, open a folder on the Mac";
}

async function copy(direction) {
  const src = direction === "to_mac" ? phone : mac, dst = direction === "to_mac" ? mac : phone;
  if (!src.sel.size || !dst.path || !serial) return;
  try { await api("/api/copy", {direction, serial, items: [...src.sel], dest: dst.path}); }
  catch (e) { alert(e.message); return; }
  const ov = $("overlay"); ov.style.display = "flex";
  $("ovTitle").textContent = direction === "to_mac" ? "Copying to your Mac…" : "Copying to your phone…";
  $("ovBtns").innerHTML = ""; const cancel = document.createElement("button"); cancel.textContent = "Stop"; cancel.onclick = () => api("/api/cancel", {}); $("ovBtns").appendChild(cancel);
  const t0 = Date.now();
  for (;;) {
    const j = await api("/api/job");
    const pct = j.total_bytes ? Math.round(100 * j.done_bytes / j.total_bytes) : 0;
    $("ovBar").style.width = pct + "%";
    let left = "";
    const secs = (Date.now() - t0) / 1000;
    if (j.done_bytes > 0 && secs > 3) { const rest = (j.total_bytes - j.done_bytes) * secs / j.done_bytes; left = rest < 60 ? " · less than a minute left" : " · about " + Math.ceil(rest / 60) + " min left"; }
    $("ovText").textContent = j.finished ? "" : "(" + Math.min(j.done_items + 1, j.total_items) + " of " + j.total_items + ") " + (j.current || "Preparing…") + "\n" + human(j.done_bytes) + " of " + human(j.total_bytes) + left;
    if (j.finished) {
      let msg = (j.cancelled ? "Stopped. " : "") + j.copied + " copied";
      if (j.skipped) msg += ", " + j.skipped + " already there (skipped)";
      if (j.renamed) msg += "\n" + j.renamed + " saved with a new name, e.g. \"photo (2).jpg\", because a different file had the same name";
      if (j.errors.length) msg += "\n\nProblems:\n" + j.errors.slice(0, 8).join("\n");
      $("ovTitle").textContent = j.errors.length ? "Finished with problems" : j.cancelled ? "Stopped" : "Done";
      $("ovBar").style.width = j.cancelled ? pct + "%" : "100%";
      $("ovText").textContent = msg;
      $("ovBtns").innerHTML = "";
      if (direction === "to_mac" && j.copied) { const f = document.createElement("button"); f.textContent = "Show in Finder"; f.onclick = () => api("/api/reveal", {path: dst.path}); $("ovBtns").appendChild(f); }
      const ok = document.createElement("button"); ok.className = "primary"; ok.textContent = "OK"; ok.onclick = () => { ov.style.display = "none"; }; $("ovBtns").appendChild(ok);
      src.sel.clear(); src.render(); dst.open(dst.path);
      return;
    }
    await new Promise((r) => setTimeout(r, 500));
  }
}

async function loadDevices() {
  const sel = $("dev"); sel.innerHTML = "<option>Looking…</option>";
  let devs = [];
  try { devs = await api("/api/devices"); } catch (e) {}
  sel.innerHTML = "";
  const ready = devs.filter((d) => d.state === "device");
  for (const d of devs) {
    const o = document.createElement("option"); o.value = d.state === "device" ? d.serial : "";
    o.textContent = d.state === "device" ? d.name : d.name + " (" + (d.state === "unauthorized" ? "tap Allow on the phone" : d.state) + ")";
    o.disabled = d.state !== "device"; sel.appendChild(o);
  }
  if (!devs.length) { const o = document.createElement("option"); o.value = ""; o.textContent = "No phone connected"; sel.appendChild(o); }
  const keep = ready.find((d) => d.serial === serial);
  serial = keep ? keep.serial : ready.length ? ready[0].serial : "";
  sel.value = serial;
  phone.open(phone.path || "/sdcard/DCIM/Camera");
}

$("dev").onchange = () => { serial = $("dev").value; phone.open("/sdcard/DCIM/Camera"); };
$("refresh").onclick = loadDevices;
$("toPhone").onclick = () => copy("to_phone");
$("toMac").onclick = () => copy("to_mac");
$("quit").onclick = async () => { await api("/api/quit", {}); document.body.innerHTML = '<p style="padding:40px;text-align:center">Closed. You can close this tab.</p>'; };
setInterval(() => api("/api/ping", {}).catch(() => {}), 15000);
addEventListener("pagehide", () => navigator.sendBeacon("/api/bye"));

(async () => {
  home = (await api("/api/home")).home;
  mac.open(home + "/Downloads");
  loadDevices();
})();
</script>
</body></html>
"""

if __name__ == "__main__":
    main()
