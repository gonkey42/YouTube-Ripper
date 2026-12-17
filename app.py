"""Flask server for YouTube Ripper with SSE streaming."""

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network
from pathlib import Path

from flask import Flask, Response, abort, render_template, request, send_from_directory

from diagnostics import dependency_issues
from media_types import TranscriptionOptions
import highlights
import jobs
import ripper
import ytdlp_sets

app = Flask(__name__)
STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")
RESTART_CHECK_SECONDS = 10
SELFTEST_SECONDS = 10 * 60
_selftest_lock = threading.Lock()
_selftest = {"answer": None, "asked": 0.0}
DEFAULT_ALLOWED_CLIENTS = "127.0.0.0/8,::1/128,100.64.0.0/10,fd7a:115c:a1e0::/48"
LANGUAGES = {
    "auto": "Auto-detect",
    "en": "English", "es": "Spanish", "fr": "French", "de": "German",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish",
    "ru": "Russian", "uk": "Ukrainian", "ar": "Arabic", "hi": "Hindi",
    "zh": "Chinese", "ja": "Japanese", "ko": "Korean",
}

# Simple URL validation: must look like a YouTube URL
YT_PATTERN = re.compile(
    r"^https?://(www\.)?(youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/|youtube\.com/live/)[\w\-]+"
)


def _allowed_client_networks():
    configured = os.environ.get("YOUTUBE_RIPPER_ALLOWED_CLIENTS", DEFAULT_ALLOWED_CLIENTS)
    networks = []
    for item in configured.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ip_network(item, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _remote_addr_allowed(remote_addr: str | None) -> bool:
    if not remote_addr:
        return False

    try:
        addr = ip_address(remote_addr)
    except ValueError:
        return False

    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped

    return any(addr in network for network in _allowed_client_networks())


@app.before_request
def restrict_clients():
    if not _remote_addr_allowed(request.remote_addr):
        abort(403)


@app.route("/")
def index():
    return render_template("index.html", dependency_issues=dependency_issues() + highlights.setup_issues())


@app.route("/files/<path:filename>")
def files(filename):
    if Path(filename).name != filename:
        abort(404)

    file_path = ripper.OUTPUT_DIR / filename
    if not file_path.is_file():
        abort(404)

    # Highlights reports open in the browser. Everything else downloads.
    resp = send_from_directory(
        ripper.OUTPUT_DIR, filename, as_attachment=file_path.suffix != ".html"
    )
    # A large file can take a while to send, so a restart must wait for it too.
    if jobs.start():
        resp.call_on_close(jobs.finish)
    return resp


@app.route("/status")
def status():
    """Versions in use, and whether a job is running."""
    return {**ytdlp_sets.status(), "job_running": jobs.any_running(), "started_at": STARTED_AT}


@app.route("/selftest")
def selftest():
    """Try one real YouTube lookup. "ok" is the answer. The HTTP status is always 200.

    Within 10 minutes of the last try, this returns that answer again.
    """
    with _selftest_lock:
        cached = _selftest["answer"] is not None and time.monotonic() - _selftest["asked"] < SELFTEST_SECONDS
        if not cached:
            _selftest["asked"] = time.monotonic()
            _selftest["answer"] = {
                **ripper.check_lookup(),
                "versions": ytdlp_sets.ACTIVE.versions,
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        return {**_selftest["answer"], "cached": cached}


def restart_for_new_set() -> None:
    """Exit once a new yt-dlp set is chosen and no job is running. launchd starts the app again."""
    while not (ytdlp_sets.restart_needed() and jobs.close_if_idle()):
        time.sleep(RESTART_CHECK_SECONDS)
    app.logger.warning("Restarting to load the chosen yt-dlp set")
    os._exit(0)


@app.route("/rip", methods=["POST"])
def rip():
    data = request.get_json()
    if not isinstance(data, dict) or not data:
        return Response("Missing JSON body", status=400)

    url = data.get("url", "")
    if not isinstance(url, str):
        return Response("URL must be text", status=400)
    url = url.strip()
    mode = data.get("mode", "both")

    if not url:
        return Response("Missing URL", status=400)

    if not YT_PATTERN.match(url):
        return Response("Invalid YouTube URL", status=400)

    if mode not in ("audio", "text", "both", "video", "video_text", "highlights"):
        return Response("Invalid mode", status=400)

    quality = data.get("quality", "1080p")
    if quality not in ("480p", "720p", "1080p", "best"):
        quality = "1080p"

    settings = data.get("transcription", {})
    if not isinstance(settings, dict):
        return Response("Invalid transcription settings", status=400)
    language = settings.get("language", "en")
    source = settings.get("source", "local")
    formats = settings.get("subtitle_formats", [])
    if not isinstance(language, str) or language not in LANGUAGES:
        return Response("Invalid transcription language", status=400)
    if source not in ("local", "whisper", "captions"):
        return Response("Invalid transcript source", status=400)
    if not isinstance(formats, list) or any(fmt not in ("srt", "vtt") for fmt in formats):
        return Response("Invalid subtitle formats", status=400)
    options = TranscriptionOptions(
        language=None if language == "auto" else language,
        prefer_captions=source == "captions",
        subtitle_formats=tuple(dict.fromkeys(formats)),
    )
    issues = dependency_issues(require_ffmpeg=not (mode in ("text", "highlights") and options.prefer_captions))
    if mode == "highlights":
        issues = issues + highlights.setup_issues()
    if issues:
        return Response("\n".join(issues), status=503, mimetype="text/plain")

    def generate():
        for msg_type, msg_data in ripper.process(url, mode, quality, options):
            if msg_type.startswith("_"):
                continue
            payload = json.dumps({"type": msg_type, "data": msg_data})
            yield f"data: {payload}\n\n"

    if not jobs.start():
        return Response(
            "The app is restarting with a different yt-dlp. Try again in a few seconds.",
            status=503, mimetype="text/plain",
        )
    resp = Response(generate(), mimetype="text/event-stream")
    resp.call_on_close(jobs.finish)
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


if __name__ == "__main__":
    ytdlp_sets.remove_old_sets()
    for issue in dependency_issues():
        app.logger.warning(issue)
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    host = os.environ.get("YOUTUBE_RIPPER_HOST", "0.0.0.0")
    port = int(os.environ.get("YOUTUBE_RIPPER_PORT", "4039"))
    # Only start.sh sets this. Elsewhere nothing would start the app again.
    if os.environ.get("YOUTUBE_RIPPER_SELF_RESTART") == "1":
        threading.Thread(target=restart_for_new_set, daemon=True).start()
    app.run(host=host, port=port, debug=debug)
