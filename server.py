#!/usr/bin/env python3
"""DownBoss ONLINE engine - Replit / Render / Fly / VPS"""
import html
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urljoin, urlparse

PORT = int(os.environ.get("PORT") or os.environ.get("DOWNBOSS_PORT") or "8765")
APP_DIR = Path(__file__).resolve().parent
OUT_DIR = Path(os.environ.get("DOWNBOSS_DIR") or APP_DIR / "downloads" / "DownBoss")
DATA_DIR = Path(os.environ.get("DOWNBOSS_DATA") or APP_DIR / "data")
THUMB_DIR = DATA_DIR / "thumbs"
PART_DIR = OUT_DIR / ".partial"
STATE_FILE = DATA_DIR / "state.json"
MAX_ACTIVE = 2
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/130 Mobile Safari/537.36"

for d in (OUT_DIR, DATA_DIR, THUMB_DIR, PART_DIR):
    d.mkdir(parents=True, exist_ok=True)

LOCK = threading.RLock()
PROCS = {}
ALLOWED_IMAGES = set()
STATE = {"jobs": [], "library": [], "playlists": []}

MIME = {".mp4": "video/mp4", ".mkv": "video/x-matroska", ".webm": "video/webm", ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg", ".opus": "audio/ogg", ".ogg": "audio/ogg", ".aac": "audio/aac",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}

def load_state():
    try:
        STATE.update(json.loads(STATE_FILE.read_text("utf-8")))
    except (OSError, ValueError):
        pass
    for job in STATE["jobs"]:
        if job["status"] in ("downloading", "queued"):
            job["status"] = "paused"

def save_state():
    with LOCK:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE), "utf-8")
        tmp.replace(STATE_FILE)

def ytdlp_base():
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings",
           "--extractor-args", "youtube:player_client=android,web",
           "--extractor-args", "youtube:player_skip=webpage",
           "--no-check-certificates"]
    # Cookies খুঁজো - Render Secret File / Local file
    for p in [Path("/etc/secrets/cookies.txt"), APP_DIR / "cookies.txt", Path(os.environ.get("COOKIES_FILE", "")) if os.environ.get("COOKIES_FILE") else None]:
        if p and p.exists() and p.stat().st_size > 100:
            cmd += ["--cookies", str(p)]
            break
    if not shutil.which("deno") and shutil.which("node"):
        cmd += ["--js-runtimes", "node"]
    return cmd

def is_url(text):
    return bool(re.match(r"^https?://\S+$", text, re.I))

def allow_image(url):
    if url and is_url(url):
        ALLOWED_IMAGES.add(url)
        return url
    return None

def last_thumb(item):
    thumbs = item.get("thumbnails") or []
    return item.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None)

def friendly_error(text):
    lines = [l for l in (text or "").splitlines() if l.startswith("ERROR")]
    msg = lines[-1] if lines else (text or "Unknown error").strip().splitlines()[-1]
    msg = re.sub(r"^ERROR:\s*", "", msg)
    if "Unsupported URL" in msg:
        return "This link is not supported."
    if re.search(r"log.?in|sign in|cookies|private", msg, re.I):
        return "The site asks for a login, or the content is private."
    if "DRM" in msg:
        return "This content is DRM protected and cannot be downloaded."
    return msg[:220]

def video_options(info):
    formats = info.get("formats") or [info]
    audio = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    size_of = lambda f: f.get("filesize") or f.get("filesize_approx") or 0
    audio_size = max((size_of(f) for f in audio), default=0)
    best = {}
    for f in formats:
        if f.get("vcodec") == "none" or f.get("protocol") == "mhtml" or f.get("ext") == "mhtml":
            continue
        if f.get("vcodec") is None and f.get("acodec") not in (None, "none"):
            continue
        w, h = f.get("width") or 0, f.get("height") or 0
        res = min(w, h) if w and h else h
        score = ((f.get("fps") or 0), f.get("tbr") or 0, size_of(f))
        if res not in best or score > best[res][0]:
            best[res] = (score, f)
    options = []
    for res in sorted(best, reverse=True):
        f = best[res][1]
        fid = f.get("format_id") or "b"
        merge = f.get("acodec") == "none"
        fps = round(f.get("fps") or 0)
        label = "Original" if not res else "%dp%s" % (res, str(fps) if fps > 30 else "")
        tag = "4K" if res >= 2160 and res < 4320 else "8K" if res >= 4320 else "2K" if res >= 1440 else "HD" if res >= 720 else ""
        size = size_of(f)
        options.append({"label": label, "tag": tag, "format": "%s+ba/%s" % (fid, fid) if merge else fid,
                        "size": size + audio_size if size and merge else size})
    return options, audio_size

def flatten(info, source, out):
    for position, e in enumerate(info.get("entries") or [], 1):
        if not e:
            continue
        if e.get("entries") is not None:
            flatten(e, e.get("webpage_url") or source, out)
            continue
        url = e.get("url") if e.get("_type") in ("url", "url_transparent") else None
        item = {"title": e.get("title") or "Item %d" % (len(out) + 1), "duration": e.get("duration"),
                "thumb": allow_image(last_thumb(e)), "url": url or source}
        if not url:
            item["index"] = e.get("playlist_index") or position
        out.append(item)

def profile_images(info):
    images = []
    for t in info.get("thumbnails") or []:
        tid = str(t.get("id") or "")
        if tid == "avatar_uncropped":
            images.append({"kind": "Profile photo", "url": allow_image(t.get("url"))})
        elif tid == "banner_uncropped":
            images.append({"kind": "Banner", "url": allow_image(t.get("url"))})
    return [i for i in images if i["url"]]

def page_preview(url):
    req = urllib.request.Request(url, headers={"User-Agent": "facebookexternalhit/1.1"})
    with urllib.request.urlopen(req, timeout=20) as res:
        page = res.read(2_000_000).decode("utf-8", "ignore")
    metas = {}
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        attrs = {k.lower(): v for k, _, v in re.findall(r"([\w:-]+)\s*=\s*([\"'])(.*?)\2", tag, re.S)}
        key = attrs.get("property") or attrs.get("name")
        if key and "content" in attrs:
            metas.setdefault(key.lower(), html.unescape(attrs["content"]))
    image = metas.get("og:image") or metas.get("twitter:image")
    if not image:
        return None
    return {"type": "album", "title": metas.get("og:title") or url, "entries": [], "source": url,
            "images": [{"kind": "Profile or preview photo", "url": allow_image(urljoin(url, image))}]}

def analyse(query, album=False):
    query = query.strip()
    search = not is_url(query)
    target = "ytsearch15:" + query if search else query
    cmd = ytdlp_base() + ["-J", "--flat-playlist", "--playlist-end", "500",
                          "--yes-playlist" if album else "--no-playlist", "--", target]
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=180)
    except subprocess.TimeoutExpired:
        raise ValueError("The site took too long to answer.")
    if run.returncode != 0:
        if not search:
            try:
                preview = page_preview(query)
                if preview:
                    return preview
            except Exception:
                pass
        raise ValueError(friendly_error(run.stderr))
    info = json.loads(run.stdout)
    if info.get("_type") == "playlist":
        entries = []
        flatten(info, query, entries)
        return {"type": "album", "title": "Search results" if search else info.get("title") or "Album",
                "entries": entries, "images": profile_images(info), "source": query}
    options, audio_size = video_options(info)
    return {"type": "video", "title": info.get("title") or "Video", "duration": info.get("duration"),
            "thumb": allow_image(last_thumb(info)), "url": query, "videos": options, "audio_size": audio_size,
            "channel": info.get("channel_url") or info.get("uploader_url"),
            "album": query if re.search(r"[?&]list=", query) else None}

def add_job(item):
    url = str(item.get("url", ""))
    if not is_url(url):
        raise ValueError("Invalid link.")
    job = {"id": uuid.uuid4().hex[:12], "url": url, "title": str(item.get("title") or url)[:300],
           "thumb": item.get("thumb"), "duration": item.get("duration"), "index": item.get("index"),
           "mode": item.get("mode", "video"), "format": str(item.get("format") or "bv*+ba/b"),
           "res": item.get("res"), "label": re.sub(r"[^\w-]", "", str(item.get("label") or "best")),
           "status": "queued", "percent": 0, "speed": "", "eta": "", "part": 1, "error": ""}
    with LOCK:
        STATE["jobs"].append(job)

def job_command(job):
    cmd = ytdlp_base() + [
        "--newline", "--progress", "--no-simulate", "--no-mtime", "--windows-filenames", "--continue",
        "-P", "home:%s" % OUT_DIR, "-P", "temp:%s" % (PART_DIR / job["id"]),
        "-o", "%%(title).70B [%%(id).40B] %s.%%(ext)s" % job["label"],
        "--print", "before_dl:DBMETA %(.{title,duration,thumbnail})j",
        "--print", "after_move:DBFILE %(filepath)j",
        "--progress-template", "download:DBPROG %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s"]
    if job["mode"] in ("audio", "mp3"):
        cmd += ["-f", "ba/b", "-x"]
        if job["mode"] == "mp3":
            cmd += ["--audio-format", "mp3", "--audio-quality", "0"]
    else:
        cmd += ["-f", job["format"], "--merge-output-format", "mp4/mkv"]
        if job.get("res"):
            cmd += ["-S", "res:%d" % int(job["res"])]
    if job.get("index"):
        cmd += ["--playlist-items", str(int(job["index"]))]
    else:
        cmd += ["--no-playlist"]
    return cmd + ["--", job["url"]]

def pump():
    with LOCK:
        active = sum(1 for j in STATE["jobs"] if j["status"] == "downloading")
        for job in STATE["jobs"]:
            if active >= MAX_ACTIVE:
                break
            if job["status"] == "queued" and job["id"] not in PROCS:
                job.update(status="downloading", error="", part=1, percent=0)
                proc = subprocess.Popen(job_command(job), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, encoding="utf-8", errors="replace",
                                        start_new_session=os.name != "nt")
                PROCS[job["id"]] = proc
                threading.Thread(target=watch, args=(job, proc), daemon=True).start()
                active += 1
        save_state()

def watch(job, proc):
    meta, files, tail, last = {}, [], [], 0.0
    for line in proc.stdout:
        line = line.rstrip("\n")
        if line.startswith("DBPROG "):
            pct, speed, eta = (line[7:].split("|") + ["", ""])[:3]
            try:
                value = float(pct.strip().rstrip("%"))
            except ValueError:
                continue
            if value + 20 < last:
                job["part"] += 1
            last = value
            job.update(percent=value, speed=speed.strip(), eta=eta.strip())
        elif line.startswith("DBMETA "):
            meta = json.loads(line[7:])
            job["title"] = meta.get("title") or job["title"]
        elif line.startswith("DBFILE "):
            files.append((json.loads(line[7:]), meta))
        else:
            tail = (tail + [line])[-30:]
    code = proc.wait()
    for path, info in files:
        register(Path(path), info.get("title") or job["title"], info.get("duration") or job["duration"],
                 info.get("thumbnail") or job["thumb"])
    with LOCK:
        PROCS.pop(job["id"], None)
        if job["status"] == "downloading":
            if code == 0 and files:
                STATE["jobs"] = [j for j in STATE["jobs"] if j["id"] != job["id"]]
                shutil.rmtree(PART_DIR / job["id"], ignore_errors=True)
            else:
                job.update(status="error", error=friendly_error("\n".join(tail)))
        elif job["status"] == "stopped":
            shutil.rmtree(PART_DIR / job["id"], ignore_errors=True)
    pump()

def kill(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass

def job_action(job_id, action):
    with LOCK:
        if action == "clear-failed":
            for j in list(STATE["jobs"]):
                if j.get("status") == "error":
                    p = PROCS.get(j["id"])
                    if p:
                        kill(p)
                    STATE["jobs"].remove(j)
            save_state()
            pump()
            return
        if action == "clear-all":
            for j in list(STATE["jobs"]):
                p = PROCS.get(j["id"])
                if p:
                    kill(p)
            STATE["jobs"].clear()
            save_state()
            pump()
            return
        job = next((j for j in STATE["jobs"] if j["id"] == job_id), None)
        if not job:
            return
        proc = PROCS.get(job_id)
        if action == "pause" and job["status"] in ("downloading", "queued"):
            job.update(status="paused", speed="", eta="")
            if proc:
                kill(proc)
        elif action == "resume" and job["status"] in ("paused", "error"):
            job["status"] = "queued"
        elif action == "stop":
            job["status"] = "stopped"
            if proc:
                kill(proc)
            else:
                shutil.rmtree(PART_DIR / job_id, ignore_errors=True)
            STATE["jobs"].remove(job)
    pump()

def fetch_to(url, dest_stem):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as res:
        kind = res.headers.get_content_type()
        ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(kind, ".jpg")
        if not kind.startswith("image/"):
            raise ValueError("That link is not an image.")
        data = res.read(30_000_000)
    dest = Path(str(dest_stem) + ext)
    dest.write_bytes(data)
    return dest

def probe_duration(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                              "csv=p=0", str(path)], capture_output=True, text=True, timeout=30).stdout
        return float(out)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None

def register(path, title, duration=None, thumb_url=None, kind=None):
    if not path.exists():
        return
    item_id = uuid.uuid4().hex[:12]
    ext = path.suffix.lower()
    kind = kind or ("audio" if MIME.get(ext, "").startswith("audio") else "video")
    thumb = None
    if kind != "image":
        duration = duration or probe_duration(path)
        try:
            if thumb_url:
                thumb = fetch_to(thumb_url, THUMB_DIR / item_id).name
        except Exception:
            thumb = None
        if not thumb and kind == "video":
            target = THUMB_DIR / (item_id + ".jpg")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=360:-2", str(target)], capture_output=True)
            thumb = target.name if target.exists() else None
    with LOCK:
        STATE["library"] = [i for i in STATE["library"] if i["path"] != str(path)]
        STATE["library"].insert(0, {"id": item_id, "kind": kind, "title": title, "duration": duration,
                                    "size": path.stat().st_size, "path": str(path), "thumb": thumb,
                                    "added": time.time()})
        save_state()

def save_image(url, title):
    if url not in ALLOWED_IMAGES:
        raise ValueError("Analyse the link again, then save the image.")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title).strip(" .")[:60] or "image"
    path = fetch_to(url, OUT_DIR / ("%s %s" % (name, uuid.uuid4().hex[:4])))
    register(path, name, kind="image")

def clear_list(item_id=None):
    with LOCK:
        gone = [i for i in STATE["library"] if item_id in (None, i["id"])]
        ids = {i["id"] for i in gone}
        STATE["library"] = [i for i in STATE["library"] if i["id"] not in ids]
        for p in STATE["playlists"]:
            p["items"] = [x for x in p["items"] if x not in ids]
        for i in gone:
            if i.get("thumb"):
                (THUMB_DIR / i["thumb"]).unlink(missing_ok=True)
        save_state()

def playlist_action(body):
    action = body.get("action")
    with LOCK:
        if action == "create" and str(body.get("name", "")).strip():
            STATE["playlists"].append({"id": uuid.uuid4().hex[:8], "name": str(body["name"]).strip()[:60], "items": []})
        target = next((p for p in STATE["playlists"] if p["id"] == body.get("id")), None)
        if target:
            item = body.get("item")
            if action == "add" and item not in target["items"]:
                target["items"].append(item)
            elif action == "drop" and item in target["items"]:
                target["items"].remove(item)
            elif action == "delete":
                STATE["playlists"].remove(target)
        save_state()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def allowed_host(self):
        return True
    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
    def send_file(self, path, mime=None):
        if not path.is_file():
            return self.send_error(404)
        size = path.stat().st_size
        start, end, code = 0, size - 1, 200
        match = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
        if match and (match[1] or match[2]):
            if match[1]:
                start = int(match[1])
                end = min(int(match[2]), end) if match[2] else end
            else:
                start = max(size - int(match[2]), 0)
            if start > end:
                return self.send_error(416)
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mime or MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
    def do_GET(self):
        route = urlparse(self.path).path
        if route == "/":
            return self.send_file(APP_DIR / "DownBoss.html", "text/html; charset=utf-8")
        if route == "/api/state":
            with LOCK:
                library = [dict(i, path=None, missing=not os.path.exists(i["path"])) for i in STATE["library"]]
                return self.send_json({"jobs": STATE["jobs"], "library": library,
                                       "playlists": STATE["playlists"], "folder": str(OUT_DIR)})
        kind, _, item_id = route.lstrip("/").partition("/")
        item = next((i for i in STATE["library"] if i["id"] == item_id), None)
        if item and kind == "media":
            return self.send_file(Path(item["path"]))
        if item and kind == "thumb":
            name = item["path"] if item["kind"] == "image" else THUMB_DIR / (item.get("thumb") or "-")
            return self.send_file(Path(name))
        self.send_error(404)
    def do_POST(self):
        if self.headers.get("X-DownBoss") != "1":
            return self.send_error(403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(length, 2_000_000)) or b"{}")
            route = urlparse(self.path).path
            if route == "/api/info":
                return self.send_json(analyse(str(body.get("query", "")), bool(body.get("album"))))
            if route == "/api/download":
                for item in body.get("items", [])[:500]:
                    add_job(item)
                pump()
            elif route == "/api/job":
                job_action(body.get("id"), body.get("action"))
            elif route == "/api/image":
                save_image(body.get("url"), str(body.get("title") or "image"))
            elif route == "/api/clear":
                clear_list(body.get("id"))
            elif route == "/api/playlist":
                playlist_action(body)
            else:
                return self.send_error(404)
            self.send_json({"ok": True})
        except Exception as error:
            self.send_json({"error": str(error)[:300]}, 400)

if __name__ == "__main__":
    try:
        import yt_dlp
    except ImportError:
        sys.exit('yt-dlp is missing. Run: pip install -U "yt-dlp[default]"')
    if not shutil.which("ffmpeg"):
        print("Warning: ffmpeg not found. HD/4K merging and MP3 will fail.")
    load_state()
    print("DownBoss ONLINE running on port %d" % PORT)
    print("Files are saved in: %s" % OUT_DIR)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()