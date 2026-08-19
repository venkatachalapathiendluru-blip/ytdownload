import ipaddress
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from urllib.parse import quote

import requests
import yt_dlp
from flask import Flask, jsonify, render_template, request, send_from_directory

app = Flask(__name__)
DOWNLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "static", "downloads")
os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)

OUTPUT_TEMPLATE = os.path.join(DOWNLOAD_FOLDER, "%(title)s.%(ext)s")
DB_PATH = os.path.join(os.path.dirname(__file__), "downloads.db")

# job_id -> {status, percent, speed, eta, filename, size, error, created}
JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_TTL = 60 * 30  # forget finished jobs after 30 min


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT,
                url TEXT,
                title TEXT,
                channel TEXT,
                kind TEXT,
                quality TEXT,
                bitrate TEXT,
                filename TEXT,
                size_bytes INTEGER,
                ip TEXT,
                location TEXT,
                user_agent TEXT,
                status TEXT,
                error TEXT,
                started_at REAL,
                finished_at REAL
            )
        """)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(downloads)")}
        if "location" not in cols:
            conn.execute("ALTER TABLE downloads ADD COLUMN location TEXT")


init_db()


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


GEO_CACHE = {}
GEO_LOCK = threading.Lock()


def geolocate_ip(ip):
    with GEO_LOCK:
        if ip in GEO_CACHE:
            return GEO_CACHE[ip]

    location = None
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_global:
            r = requests.get(f"https://freeipapi.com/api/json/{ip}", timeout=4)
            data = r.json()
            parts = [p for p in (data.get("cityName"), data.get("regionName"), data.get("countryName")) if p]
            location = ", ".join(parts) or None
    except (ValueError, requests.RequestException):
        pass

    with GEO_LOCK:
        GEO_CACHE[ip] = location
    return location


def get_ydl_opts(extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,  # a URL with &list=... still downloads just that one video
        "js_runtimes": {"node": {}},
        # web/tv clients currently return 403 URLs; android_vr gives the
        # full quality ladder with working URLs, android is the fallback
        "extractor_args": {"youtube": {"player_client": ["android_vr", "android"]}},
    }
    if extra:
        opts.update(extra)
    return opts


YOUTUBE_URL_RE = re.compile(
    r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/", re.IGNORECASE
)


def is_youtube_url(url):
    return bool(YOUTUBE_URL_RE.match(url))


def prune_jobs():
    now = time.time()
    with JOBS_LOCK:
        for jid in [j for j, v in JOBS.items()
                    if v["status"] in ("done", "error") and now - v["created"] > JOB_TTL]:
            del JOBS[jid]


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/video-info", methods=["POST"])
def video_info():
    url = (request.json.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Please paste a YouTube URL"}), 400
    if not is_youtube_url(url):
        return jsonify({"error": "Only YouTube URLs are supported"}), 400
    try:
        with yt_dlp.YoutubeDL(get_ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        return jsonify({
            "title": info.get("title"),
            "channel": info.get("uploader"),
            "duration": format_duration(info.get("duration", 0)),
            "views": f"{info.get('view_count', 0):,}" if info.get("view_count") else None,
            "thumbnail": info.get("thumbnail"),
            "qualities": quality_list(info.get("formats", [])),
        })
    except Exception as e:
        return jsonify({"error": clean_error(e)}), 500


@app.route("/api/search", methods=["POST"])
def search():
    query = (request.json.get("query") or "").strip()
    if not query:
        return jsonify({"error": "Type something to search"}), 400
    try:
        opts = get_ydl_opts({"extract_flat": True})
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch10:{query}", download=False)
        results = []
        for e in info.get("entries") or []:
            thumbs = e.get("thumbnails") or []
            results.append({
                "url": e.get("url") or f"https://www.youtube.com/watch?v={e.get('id')}",
                "title": e.get("title"),
                "channel": e.get("channel") or e.get("uploader"),
                "duration": format_duration(e.get("duration") or 0),
                "views": f"{e.get('view_count', 0):,}" if e.get("view_count") else None,
                "thumbnail": thumbs[-1]["url"] if thumbs else None,
            })
        return jsonify({"results": results})
    except Exception as e:
        return jsonify({"error": clean_error(e)}), 500


@app.route("/api/download", methods=["POST"])
def download():
    url = (request.json.get("url") or "").strip()
    kind = request.json.get("kind", "video")            # "video" | "audio"
    quality = str(request.json.get("quality", "best"))  # height like "720", or "best"
    bitrate = str(request.json.get("bitrate", "192"))   # mp3 kbps: 128 / 192 / 320

    if not url:
        return jsonify({"error": "Please paste a YouTube URL"}), 400
    if not is_youtube_url(url):
        return jsonify({"error": "Only YouTube URLs are supported"}), 400
    if kind not in ("video", "audio"):
        return jsonify({"error": "Invalid kind"}), 400
    if quality != "best" and not quality.isdigit():
        return jsonify({"error": "Invalid quality"}), 400

    prune_jobs()
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "starting", "percent": 0, "speed": None,
                        "eta": None, "filename": None, "size": None,
                        "error": None, "created": time.time()}

    ip = client_ip()
    user_agent = request.headers.get("User-Agent", "")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO downloads (job_id, url, kind, quality, bitrate, ip, user_agent, status, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?)",
            (job_id, url, kind, quality, bitrate, ip, user_agent, time.time()),
        )

    t = threading.Thread(target=run_download, args=(job_id, url, kind, quality, bitrate, ip), daemon=True)
    t.start()
    return jsonify({"job_id": job_id})


@app.route("/api/progress/<job_id>")
def progress(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Unknown job"}), 404
        out = dict(job)
    out.pop("created", None)
    if out["filename"]:
        # quote() so #, ?, % etc. in video titles survive as a URL
        out["download_url"] = "/files/" + quote(out["filename"])
    return jsonify(out)


def run_download(job_id, url, kind, quality, bitrate, ip):
    location = geolocate_ip(ip)

    def hook(d):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                return
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                job["status"] = "downloading"
                job["percent"] = round(done * 100 / total, 1) if total else 0
                job["speed"] = format_size(d["speed"]) + "/s" if d.get("speed") else None
                job["eta"] = format_duration(d["eta"]) if d.get("eta") else None
            elif d["status"] == "finished":
                job["status"] = "processing"
                job["percent"] = 100

    try:
        if kind == "audio":
            if bitrate not in ("128", "192", "320"):
                bitrate = "192"
            ydl_opts = get_ydl_opts({
                "format": "bestaudio/best",
                "outtmpl": OUTPUT_TEMPLATE,
                "progress_hooks": [hook],
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": bitrate,
                }],
            })
        else:
            if quality == "best":
                fmt = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
            else:
                fmt = (f"bestvideo[height<={quality}][ext=mp4]+bestaudio[ext=m4a]"
                       f"/best[height<={quality}][ext=mp4]/best[height<={quality}]/best")
            ydl_opts = get_ydl_opts({
                "format": fmt,
                "merge_output_format": "mp4",
                "outtmpl": OUTPUT_TEMPLATE,
                "progress_hooks": [hook],
            })

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)
            if kind == "audio":
                filename = os.path.splitext(filename)[0] + ".mp3"

        basename = os.path.basename(filename)
        clean_name = sanitize_filename(basename)
        if clean_name != basename:
            clean_name = unique_path(DOWNLOAD_FOLDER, clean_name)
            os.rename(os.path.join(DOWNLOAD_FOLDER, basename), os.path.join(DOWNLOAD_FOLDER, clean_name))
            basename = clean_name
        size = os.path.getsize(os.path.join(DOWNLOAD_FOLDER, basename))
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job:
                job.update(status="done", percent=100,
                           filename=basename, size=format_size(size))
        with get_db() as conn:
            conn.execute(
                "UPDATE downloads SET status='done', title=?, channel=?, filename=?, "
                "size_bytes=?, location=?, finished_at=? WHERE job_id=?",
                (info.get("title"), info.get("uploader"), basename, size, location, time.time(), job_id),
            )
    except Exception as e:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job:
                job.update(status="error", error=clean_error(e))
        with get_db() as conn:
            conn.execute(
                "UPDATE downloads SET status='error', error=?, location=?, finished_at=? WHERE job_id=?",
                (clean_error(e), location, time.time(), job_id),
            )


@app.route("/api/library")
def library():
    log_by_name = {}
    with get_db() as conn:
        rows = conn.execute(
            "SELECT filename, url, ip, location, title, channel, finished_at "
            "FROM downloads WHERE status='done' AND filename IS NOT NULL "
            "ORDER BY finished_at ASC"
        ).fetchall()
    for row in rows:
        log_by_name[row["filename"]] = row  # last (most recent) wins

    items = []
    for name in os.listdir(DOWNLOAD_FOLDER):
        path = os.path.join(DOWNLOAD_FOLDER, name)
        if not os.path.isfile(path):
            continue
        ext = os.path.splitext(name)[1].lower().lstrip(".")
        if ext not in ("mp4", "mp3", "m4a", "webm", "mkv"):
            continue
        st = os.stat(path)
        log = log_by_name.get(name)
        when = log["finished_at"] if log else st.st_mtime
        items.append({
            "name": name,
            "kind": "audio" if ext in ("mp3", "m4a") else "video",
            "size": format_size(st.st_size),
            "date": time.strftime("%d %b %Y, %I:%M %p", time.localtime(when)),
            "mtime": when,
            "url": "/files/" + quote(name),
            "source_url": log["url"] if log else None,
            "ip": log["ip"] if log else None,
            "location": log["location"] if log else None,
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return jsonify({"items": items})


@app.route("/api/library/<path:filename>", methods=["DELETE"])
def delete_file(filename):
    safe = os.path.basename(filename)
    path = os.path.join(DOWNLOAD_FOLDER, safe)
    if safe != filename or not os.path.isfile(path):
        return jsonify({"error": "File not found"}), 404
    os.remove(path)
    return jsonify({"success": True})

@app.route("/api/library/clear", methods=["POST"])
def clear_library():
    count = 0
    for name in os.listdir(DOWNLOAD_FOLDER):
        path = os.path.join(DOWNLOAD_FOLDER, name)
        if os.path.isfile(path) and os.path.splitext(name)[1].lower() in (".mp4", ".mp3", ".m4a", ".webm", ".mkv"):
            os.remove(path)
            count += 1
    return jsonify({"removed": count})


@app.route("/files/<path:filename>")
def serve_file(filename):
    # as_attachment makes phones/browsers save the file instead of playing it
    return send_from_directory(DOWNLOAD_FOLDER, filename, as_attachment=True)


@app.route("/manifest.json")
def manifest():
    return send_from_directory(os.path.join(os.path.dirname(__file__), "static"), "manifest.json")


@app.route("/sw.js")
def service_worker():
    return send_from_directory(os.path.join(os.path.dirname(__file__), "static"), "sw.js",
                               mimetype="application/javascript")


def quality_list(formats):
    seen = {}
    for f in formats:
        h = f.get("height")
        if h and h >= 360 and f.get("vcodec", "none") != "none":
            key = h
            if key not in seen or f.get("filesize") or f.get("filesize_approx"):
                seen[key] = {
                    "height": h,
                    "vcodec": f.get("vcodec", "avc1"),
                    "acodec": f.get("acodec", "mp4a"),
                    "fps": f.get("fps") or 30,
                    "filesize": f.get("filesize") or f.get("filesize_approx") or 0,
                }
    return [seen[k] for k in sorted(seen, reverse=True)]


EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FFFF☀-➿←-⇿⬀-⯿️]"
)


def sanitize_filename(name):
    """Strip emoji/hashtags/full-width punctuation that YouTube titles are
    often stuffed with, so downloaded files get readable names."""
    base, ext = os.path.splitext(name)
    base = base.replace("｜", "-")
    base = EMOJI_RE.sub("", base)
    base = re.sub(r"#(\w+)", r"\1", base)
    base = re.sub(r"\s+", " ", base).strip()
    base = re.sub(r"^[\s\-.]+|[\s\-.]+$", "", base)
    base = re.sub(r"-{2,}", "-", base)
    return (base or "video") + ext


def unique_path(folder, filename):
    """Avoid clobbering an existing file when a sanitized name collides."""
    base, ext = os.path.splitext(filename)
    candidate = filename
    n = 2
    while os.path.exists(os.path.join(folder, candidate)):
        candidate = f"{base} ({n}){ext}"
        n += 1
    return candidate


def format_duration(seconds):
    if not seconds:
        return "0:00"
    seconds = int(seconds)
    h, m, s = seconds // 3600, (seconds % 3600) // 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_size(b):
    for unit in ["B", "KB", "MB", "GB"]:
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"


def clean_error(e):
    msg = str(e)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)  # strip ANSI colors from yt-dlp
    if "not a valid URL" in msg or "Unsupported URL" in msg:
        return "That doesn't look like a valid YouTube URL"
    if "Video unavailable" in msg:
        return "This video is unavailable"
    return msg


if __name__ == "__main__":
    # never expose debug mode publicly (ngrok etc.) — the Werkzeug debugger allows remote code execution
    debug = os.environ.get("FLASK_DEBUG") == "1"
    print("YT Downloader running at http://localhost:5000")
    app.run(host="0.0.0.0", debug=debug, port=5000)
