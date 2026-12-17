"""Core logic for YouTube audio/video extraction, transcription, and text generation."""

import os
import queue
import re
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import ytdlp_sets  # Must come before yt_dlp. It picks the version.
import yt_dlp
from yt_dlp.networking.exceptions import TransportError
from yt_dlp.utils import DownloadError

from captions import BotCheckError, fetch_captions
from diagnostics import dependency_issues
from media_types import Transcript, TranscriptionOptions
import highlights
import jobs
import transcription

DEFAULT_OUTPUT_DIR = Path(__file__).parent / "output"
HOMEBREW_NODE_PATH = Path("/opt/homebrew/opt/node/bin/node")


def _configured_output_dir() -> Path:
    configured = os.environ.get("YOUTUBE_RIPPER_OUTPUT_DIR")
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_OUTPUT_DIR


OUTPUT_DIR = _configured_output_dir()
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# Downloads still work if this has not been built.
POT_PROVIDER_HOME = ytdlp_sets.ACTIVE.generator / "server"

# The first YouTube video. Public, 19 seconds long and unlikely to go away.
CHECK_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

# YouTube's bot check often clears within minutes. Retry at once with a PO
# token, then after each of these waits, in seconds.
BOT_CHECK_WAITS = (0, 30, 90, 180)


@dataclass(frozen=True)
class MediaInfo:
    title: str
    video_id: str
    channel: str | None = None
    published: str | None = None
    duration: str | None = None
    live_status: str | None = None


@dataclass(frozen=True)
class DownloadedMedia:
    path: Path
    info: MediaInfo


def _sanitize_filename(title: str) -> str:
    """Convert a video title into a safe filename."""
    name = re.sub(r'[<>:"/\\|?*]', "", title)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:200] if name else "untitled"


def _output_stem(info: MediaInfo) -> str:
    """Return the shared output filename stem for a YouTube item."""
    return f"{_sanitize_filename(info.title)} [{info.video_id}]"


def _format_bytes(num_bytes) -> str:
    """Format bytes into human-readable string."""
    if not num_bytes:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num_bytes) < 1024:
            return f"{num_bytes:.1f}{unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f}TB"


def _format_speed(bps) -> str:
    """Format bytes/sec into human-readable speed."""
    if not bps:
        return "?"
    return f"{_format_bytes(bps)}/s"


def _format_eta(seconds) -> str:
    """Format seconds into M:SS or H:MM:SS."""
    if seconds is None:
        return "?"
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60}:{seconds % 60:02d}"
    return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


QUALITY_FORMATS = {
    "1080p": "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
    "720p": "bestvideo[height<=720]+bestaudio/best[height<=720]",
    "480p": "bestvideo[height<=480]+bestaudio/best[height<=480]",
    "best": "bestvideo+bestaudio/best",
}


def _parse_cookies_from_browser(value: str) -> tuple[str, str | None, str | None, str | None] | None:
    value = value.strip()
    if not value or value.lower() in {"0", "false", "none", "off"}:
        return None

    browser, _, profile = value.partition(":")
    browser = browser.strip()
    profile = profile.strip() or None
    return (browser, profile, None, None)


def _yt_dlp_opts(
    extra_opts: dict | None = None, *, use_cookies: bool = True, use_pot: bool = False,
) -> dict:
    """Build common yt-dlp options. Cookies are used only when configured."""
    opts = dict(extra_opts or {})
    node_config = {"path": str(HOMEBREW_NODE_PATH)} if os.access(HOMEBREW_NODE_PATH, os.X_OK) else {}
    opts.setdefault("js_runtimes", {"node": node_config})
    opts.setdefault("remote_components", ["ejs:github"])

    if use_pot and (POT_PROVIDER_HOME / "build" / "generate_once.js").is_file():
        opts["extractor_args"] = {
            **opts.get("extractor_args", {}),
            "youtube": {"fetch_pot": ["always"]},
            "youtubepot-bgutilscript": {"server_home": [str(POT_PROVIDER_HOME)]},
        }

    if not use_cookies:
        return opts

    cookie_file = (
        os.environ.get("YOUTUBE_RIPPER_COOKIES")
        or os.environ.get("YT_DLP_COOKIES")
    )
    if cookie_file:
        opts["cookiefile"] = cookie_file
        return opts

    cookies_from_browser = (
        os.environ.get("YOUTUBE_RIPPER_COOKIES_FROM_BROWSER")
        or os.environ.get("YT_DLP_COOKIES_FROM_BROWSER")
        or ""
    )
    parsed = _parse_cookies_from_browser(cookies_from_browser)
    if parsed:
        opts["cookiesfrombrowser"] = parsed

    return opts


def _has_cookie_options(opts: dict) -> bool:
    return "cookiefile" in opts or "cookiesfrombrowser" in opts


def _is_bot_check(exc: Exception) -> bool:
    # YouTube's wording uses a curly apostrophe, so match the text after it.
    return "not a bot" in str(exc)


def _run_ytdlp(base_opts: dict, action, progress_queue=None):
    """Run yt-dlp, dropping bad cookies and waiting out YouTube's bot check."""
    def attempt(**settings):
        with yt_dlp.YoutubeDL(_yt_dlp_opts(base_opts, **settings)) as ydl:
            return action(ydl)

    try:
        return attempt()
    except DownloadError as exc:
        error = exc
    if _has_cookie_options(_yt_dlp_opts(base_opts)):
        try:
            return attempt(use_cookies=False)
        except DownloadError as exc:
            error = exc

    for wait in BOT_CHECK_WAITS:
        if not _is_bot_check(error):
            raise error
        if progress_queue is not None:
            progress_queue.put({"status": "blocked", "wait": wait})
        time.sleep(wait)
        try:
            return attempt(use_cookies=False, use_pot=True)
        except DownloadError as exc:
            error = exc
    if not _is_bot_check(error):
        raise error
    raise BotCheckError(
        "YouTube is blocking this connection with its bot check, and retrying for "
        f"{sum(BOT_CHECK_WAITS) // 60} minutes did not clear it. Try again later. "
        "If it keeps happening, see \"YouTube bot checks\" in the README."
    ) from error


def _is_offline(exc: Exception) -> bool:
    """True when the request never got an answer, so YouTube and yt-dlp are not to blame."""
    seen = []
    while exc is not None and exc not in seen:
        if isinstance(exc, TransportError):
            return True
        seen.append(exc)
        inner = (getattr(exc, "exc_info", None) or (None, None))[1]
        exc = inner or getattr(exc, "cause", None) or exc.__cause__ or exc.__context__
    try:
        socket.create_connection(("www.youtube.com", 443), timeout=10).close()
    except OSError:
        return True
    return False


class _WarningLog:
    """yt-dlp logger that keeps the first line of each warning."""

    def __init__(self):
        self.warnings = []

    def debug(self, message):
        pass

    error = debug

    def warning(self, message):
        self.warnings.append(message.splitlines()[0][:300])


def check_lookup() -> dict:
    """Read one public video's details without downloading it or waiting out a block.

    When "ok" is false, "reason" is bot_check, no_network or failed. Only failed
    suggests that yt-dlp itself is at fault.
    """
    result = {"ok": False, "reason": None, "detail": None, "used_token": False, "warnings": []}
    for use_pot in (False, True):
        log = _WarningLog()
        opts = _yt_dlp_opts(
            {"quiet": True, "skip_download": True, "logger": log}, use_cookies=not use_pot, use_pot=use_pot,
        )
        result.update(used_token=use_pot, warnings=log.warnings)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(CHECK_URL, download=False)
        except Exception as exc:
            blocked = _is_bot_check(exc)
            reason = "bot_check" if blocked else "no_network" if _is_offline(exc) else "failed"
            result.update(reason=reason, detail=str(exc)[:500])
            if blocked:
                continue
            return result
        if any(f.get("url") and f.get("acodec") not in (None, "none") for f in info.get("formats") or []):
            result.update(ok=True, reason=None, detail=info.get("title"))
        else:
            result.update(reason="failed", detail="YouTube returned no audio formats.")
        return result
    return result


def _media_info(metadata: dict) -> MediaInfo:
    """Keep the parts of yt-dlp's metadata that filenames and reports use."""
    try:
        published = datetime.strptime(metadata.get("upload_date") or "", "%Y%m%d").strftime("%B %-d, %Y")
    except ValueError:
        published = None
    return MediaInfo(
        title=metadata.get("title", "Untitled"),
        video_id=metadata.get("id", "unknown"),
        channel=metadata.get("channel") or metadata.get("uploader"),
        published=published,
        duration=_format_eta(metadata["duration"]) if metadata.get("duration") else None,
        live_status=metadata.get("live_status"),
    )


def _fetch_media_info(url: str, progress_queue=None) -> MediaInfo:
    """Fetch title and id without downloading media."""
    base_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    info = _run_ytdlp(
        base_opts,
        lambda ydl: ydl.extract_info(url, download=False),
        progress_queue,
    )

    return _media_info(info)


def _validate_downloaded_path(path: Path) -> Path:
    """Require a usable file before announcing a completed download."""
    try:
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(
                f"Download did not produce a nonempty media file: {path.name}. "
                "Retry the download and check that ffmpeg is installed and the output directory is writable."
            )
    except OSError as exc:
        raise RuntimeError(f"Cannot access downloaded file {path.name}: {exc}") from exc
    return path


def _download_media(url: str, info: MediaInfo, dl_opts: dict, progress_queue=None) -> DownloadedMedia:
    """Track this download's final path, including extension changes by ffmpeg."""
    final_paths = []

    def progress_hook(update):
        if progress_queue is None:
            return
        status = update.get("status")
        if status == "downloading":
            total = update.get("total_bytes") or update.get("total_bytes_estimate") or 0
            downloaded = update.get("downloaded_bytes", 0)
            progress_queue.put({
                "status": "downloading",
                "phase": update.get("filename") or update.get("info_dict", {}).get("format_id"),
                "percent": round(min(100, downloaded / total * 100), 1) if total > 0 else None,
                "speed": _format_speed(update.get("speed")),
                "eta": _format_eta(update.get("eta")),
            })
        elif status == "finished":
            progress_queue.put({"status": "finished"})

    def postprocessor_hook(update):
        processor = update.get("postprocessor", "")
        # MoveFiles runs after conversion/merging and supplies the final filepath.
        if update.get("status") == "finished" and processor == "MoveFiles":
            filepath = update.get("info_dict", {}).get("filepath")
            if filepath:
                final_paths.append(filepath)
        if progress_queue is not None and update.get("status") == "started":
            progress_queue.put({"status": "merging" if "Merger" in processor else "processing"})

    opts = dict(dl_opts, progress_hooks=[progress_hook], postprocessor_hooks=[postprocessor_hook])

    def download(ydl):
        # A retry must not inherit an earlier attempt's completed path.
        final_paths.clear()
        if progress_queue is not None:
            progress_queue.put({"status": "starting"})
        return ydl.extract_info(url, download=True)

    result = _run_ytdlp(opts, download, progress_queue)
    reported_paths = []
    if isinstance(result, dict):
        reported_paths = [
            item["filepath"] for item in result.get("requested_downloads", [])
            if isinstance(item, dict) and item.get("filepath")
        ]
        if not reported_paths and result.get("filepath"):
            reported_paths.append(result["filepath"])
    paths = reported_paths or final_paths
    if not paths:
        raise RuntimeError(
            "yt-dlp reported no completed media file. Retry the download; "
            "if this continues, update yt-dlp and check ffmpeg."
        )
    output_path = _validate_downloaded_path(Path(paths[-1]))
    return DownloadedMedia(path=output_path, info=info)


def download_video(
    url: str,
    quality: str = "1080p",
    progress_queue: queue.Queue | None = None,
) -> DownloadedMedia:
    """Download video, preferring MP4 and preserving the actual final extension."""
    info = _fetch_media_info(url, progress_queue)
    dl_opts = {
        "format": QUALITY_FORMATS.get(quality, QUALITY_FORMATS["1080p"]),
        "merge_output_format": "mp4",
        "outtmpl": str(OUTPUT_DIR / f"{_output_stem(info)}.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
    }
    return _download_media(url, info, dl_opts, progress_queue)


def extract_audio_from_video(video_path: Path) -> Path:
    """Extract temporary audio from a downloaded video for transcription."""
    audio_path = video_path.with_name(f"{video_path.stem}.transcription.m4a")

    def _remove_partial_audio():
        if audio_path.exists():
            audio_path.unlink()

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-acodec",
        "aac",
        "-b:a",
        "128k",
        str(audio_path),
    ]

    try:
        subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError as exc:
        _remove_partial_audio()
        raise RuntimeError("ffmpeg is required to extract audio from downloaded video.") from exc
    except subprocess.CalledProcessError as exc:
        _remove_partial_audio()
        message = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RuntimeError(f"ffmpeg audio extraction failed: {message}") from exc

    return audio_path


def download_audio(url: str, progress_queue: queue.Queue | None = None) -> DownloadedMedia:
    """Download audio as M4A and verify the path reported after conversion."""
    info = _fetch_media_info(url, progress_queue)
    dl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio",
        "outtmpl": str(OUTPUT_DIR / f"{_output_stem(info)}.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}
        ],
        "quiet": True,
        "no_warnings": True,
    }
    return _download_media(url, info, dl_opts, progress_queue)


def _run_with_keepalive(action, status: str, error_prefix: str):
    """Keep the current response alive during a blocking local or network step."""
    result = {"value": None, "error": None}
    done = threading.Event()

    def run():
        with jobs.running():
            try:
                result["value"] = action()
            except Exception as exc:
                result["error"] = str(exc)
            finally:
                done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    while not done.wait(timeout=3):
        yield ("status", status)
    thread.join()
    if result["error"] is not None:
        yield ("error", f"{error_prefix}: {result['error']}")
    else:
        yield ("_done", result["value"])


def _run_transcription_with_keepalive(filepath: Path, options: TranscriptionOptions):
    yield from _run_with_keepalive(
        lambda: transcription.transcribe(filepath, options),
        "Still transcribing...", "Transcription failed",
    )


def _write_transcript(transcript: Transcript, info: MediaInfo, url: str, options: TranscriptionOptions):
    return transcription.write_transcript_files(
        transcript, title=info.title, url=url, stem=_output_stem(info),
        output_dir=OUTPUT_DIR, subtitle_formats=options.subtitle_formats,
    )


def _transcribe_media(audio_path: Path, options: TranscriptionOptions):
    """Transcribe locally, yielding progress and then the transcript."""
    try:
        backend = transcription.resolve_backend()
    except Exception as exc:
        yield ("error", f"Transcription setup failed: {exc}")
        return
    engine = "MLX on the Apple GPU" if backend == "mlx" else "faster-whisper"
    yield ("status", f"Transcribing with {engine}... The first run downloads the model.")
    transcript = None
    for msg_type, msg_data in _run_transcription_with_keepalive(audio_path, options):
        if msg_type == "_done":
            transcript = msg_data
        else:
            yield (msg_type, msg_data)
            if msg_type == "error":
                return
    if transcript is None:
        yield ("error", "Transcription produced no result.")
        return
    yield ("status", f"Transcript source: {transcript.source}. Language: {transcript.language or 'unknown'}.")
    yield ("_done", transcript)


def _transcribe_to_text_file(
    audio_path: Path, info: MediaInfo, url: str, options: TranscriptionOptions | None = None,
):
    options = options or TranscriptionOptions()
    transcript = None
    for msg_type, msg_data in _transcribe_media(audio_path, options):
        if msg_type == "_done":
            transcript = msg_data
        else:
            yield (msg_type, msg_data)
    if transcript is None:
        return
    yield ("status", "Generating transcript files...")
    try:
        files = _write_transcript(transcript, info, url, options)
    except Exception as exc:
        yield ("error", f"Text generation failed: {exc}")
        return
    yield ("_done", files)


def _run_download_with_progress(download, media_kind: str):
    """Yield stream progress, idle keepalives, and only verified completed media."""
    prog_queue = queue.Queue()
    result_holder = {"media": None, "error": None}

    def run_download():
        try:
            media = download(prog_queue)
            if media is None:
                raise RuntimeError("yt-dlp returned no media file. Retry the download.")
            _validate_downloaded_path(media.path)
            result_holder["media"] = media
        except Exception as exc:
            result_holder["error"] = str(exc)
        finally:
            prog_queue.put(None)

    def counted_download():
        with jobs.running():
            run_download()

    thread = threading.Thread(target=counted_download, daemon=True)
    thread.start()
    last_percent = -2
    last_phase = None
    idle_message = f"Still downloading {media_kind}..."
    while True:
        try:
            update = prog_queue.get(timeout=10)
        except queue.Empty:
            yield ("status", idle_message)
            continue
        if update is None:
            break
        status = update.get("status")
        if status == "starting":
            last_percent = -2
            last_phase = None
            idle_message = f"Still downloading {media_kind}..."
        elif status == "blocked":
            idle_message = "Still waiting out YouTube's bot check..."
            when = f"in {update['wait']} seconds" if update["wait"] else "now"
            yield ("status", f"YouTube asked for a bot check. Retrying {when}...")
        elif status == "downloading":
            percent = update["percent"]
            phase = update.get("phase")
            phase_changed = phase != last_phase
            if phase_changed or (percent is not None and percent < last_percent):
                last_percent = -2
            last_phase = phase
            idle_message = f"Still downloading {media_kind}..."
            if percent is None or percent - last_percent >= 2 or percent >= 99:
                last_percent = percent if percent is not None else -2
                msg = f"Downloading {media_kind}..."
                if percent is not None:
                    msg += f" {percent}%"
                if update["speed"] != "?":
                    msg += f" ({update['speed']}"
                    if update["eta"] != "?":
                        msg += f", ETA {update['eta']}"
                    msg += ")"
                yield ("status", msg)
        elif status == "merging":
            idle_message = "Still merging video and audio streams..."
            yield ("status", "Merging video and audio streams...")
        elif status == "processing":
            idle_message = f"Still processing {media_kind} with ffmpeg..."
            yield ("status", f"Processing {media_kind} with ffmpeg...")
        elif status == "finished":
            last_percent = -2
            idle_message = "Still finalizing downloaded media..."
            yield ("status", "Stream downloaded, finalizing...")

    thread.join()
    if result_holder["error"]:
        yield ("error", f"{media_kind.capitalize()} download failed: {result_holder['error']}")
        return
    media = result_holder["media"]
    size = _format_bytes(media.path.stat().st_size)
    yield ("status", f"{media_kind.capitalize()} saved: {media.info.title} ({size})")
    yield ("_done", media)


def _run_video_download_with_progress(url: str, quality: str):
    """Run download_video in a thread, yielding SSE status messages for progress."""
    yield from _run_download_with_progress(
        lambda progress_queue: download_video(url, quality, progress_queue=progress_queue), "video"
    )


def _run_audio_download_with_progress(url: str):
    """Run download_audio in a thread, yielding SSE status messages for progress."""
    yield from _run_download_with_progress(
        lambda progress_queue: download_audio(url, progress_queue=progress_queue), "audio"
    )


def _find_captions(url: str, options: TranscriptionOptions):
    """Look up captions, yielding progress and then (metadata, transcript) or None.

    An error means YouTube is blocking us, so a media download would fail too.
    """
    yield ("status", "Checking YouTube captions...")
    for msg_type, msg_data in _run_with_keepalive(
        lambda: fetch_captions(url, options.language, _run_ytdlp),
        "Still checking YouTube captions...", "Caption lookup failed",
    ):
        yield (msg_type, msg_data)


def _write_highlights(transcript: Transcript, info: MediaInfo):
    """Have Claude summarize the transcript, then save the HTML report."""
    lines = highlights.transcript_lines(transcript)
    if not lines:
        yield ("error", "No speech was found in this video, so there is nothing to summarize.")
        return
    parts = highlights.split_parts(lines)

    def run(action, status):
        yield ("status", f"{status}...")
        yield from _run_with_keepalive(action, f"Still {status[0].lower()}{status[1:]}...", "Highlights failed")

    source = parts[0]
    if len(parts) > 1:
        notes = []
        for number, part in enumerate(parts, 1):
            for msg_type, msg_data in run(
                lambda: highlights.take_notes(part, info.title),
                f"Reading transcript part {number} of {len(parts)}",
            ):
                if msg_type == "_done":
                    notes.append(msg_data)
                else:
                    yield (msg_type, msg_data)
                    if msg_type == "error":
                        return
        source = "\n\n".join(notes)

    def save():
        report = highlights.write_report(source, info.title, from_notes=len(parts) > 1)
        path = OUTPUT_DIR / f"{_output_stem(info)}.html"
        path.write_text(highlights.render(report, lines, info, transcript), encoding="utf-8")
        return path.name

    for msg_type, msg_data in run(save, "Writing highlights with Claude"):
        if msg_type == "_done":
            yield ("status", "Done! Your highlights are ready.")
            yield ("result", {"html": msg_data})
        else:
            yield (msg_type, msg_data)


def _process_highlights(url: str, options: TranscriptionOptions):
    """Get a transcript from captions or local speech recognition, then summarize it."""
    found = None
    if options.prefer_captions:
        for msg_type, msg_data in _find_captions(url, options):
            if msg_type == "_done":
                found = msg_data
            else:
                yield (msg_type, msg_data)
                if msg_type == "error":
                    return
    if found:
        info, transcript = _media_info(found[0]), found[1]
        yield ("status", f"Transcript source: {transcript.source}. Language: {transcript.language or 'unknown'}.")
    else:
        issues = dependency_issues()
        if issues:
            yield ("error", "\n".join(issues))
            return
        yield ("status", "Transcribing locally. Fetching video info...")
        info = transcript = None
        for msg_type, msg_data in _run_with_keepalive(
            lambda: _fetch_media_info(url), "Still fetching video info...", "Video lookup failed",
        ):
            if msg_type == "_done":
                info = msg_data
            else:
                yield (msg_type, msg_data)
                if msg_type == "error":
                    return
    if info.live_status in ("is_live", "is_upcoming", "post_live"):
        yield ("error", "This video is live, upcoming, or still being processed by YouTube. Try again once the recording is up.")
        return

    if transcript is None:
        # An earlier Audio run may have saved this same file. Only remove audio
        # that this run downloaded.
        already_saved = (OUTPUT_DIR / f"{_output_stem(info)}.m4a").exists()
        media = None
        try:
            for msg_type, msg_data in _run_audio_download_with_progress(url):
                if msg_type == "_done":
                    media = msg_data
                else:
                    yield (msg_type, msg_data)
            if media is None:
                return
            for msg_type, msg_data in _transcribe_media(media.path, options):
                if msg_type == "_done":
                    transcript = msg_data
                else:
                    yield (msg_type, msg_data)
        finally:
            if media is not None and not already_saved:
                media.path.unlink(missing_ok=True)
        if transcript is None:
            return

    yield from _write_highlights(transcript, info)


def process(
    url: str, mode: str, quality: str = "1080p", options: TranscriptionOptions | None = None,
):
    """Download requested media and produce transcripts within this request."""
    options = options or TranscriptionOptions()
    if mode == "highlights":
        yield from _process_highlights(url, options)
        return
    needs_text = mode in ("text", "both", "video_text")
    is_video = mode in ("video", "video_text")
    captions = None
    result = {}

    if needs_text and options.prefer_captions:
        for msg_type, msg_data in _find_captions(url, options):
            if msg_type == "_done":
                captions = msg_data
            else:
                yield (msg_type, msg_data)
                if msg_type == "error":
                    return
        if captions:
            metadata, transcript = captions
            info = _media_info(metadata)
            yield ("status", f"Transcript source: {transcript.source}. Language: {transcript.language or 'unknown'}.")
            try:
                result.update(_write_transcript(transcript, info, url, options))
            except Exception as exc:
                yield ("error", f"Text generation failed: {exc}")
                return
            if mode == "text":
                yield ("status", "Done! Captions saved without downloading audio or running Whisper.")
                yield ("result", result)
                return
        else:
            yield ("status", "No usable captions in the requested language. Transcribing locally.")

    # Captions-only requests can succeed without ffmpeg. Check it here too so
    # falling back to a media download gives a useful setup error.
    issues = dependency_issues()
    if issues:
        yield ("error", "\n".join(issues))
        return
    yield ("status", "Fetching video info and downloading media...")
    download = _run_video_download_with_progress(url, quality) if is_video else _run_audio_download_with_progress(url)
    media = None
    for msg_type, msg_data in download:
        if msg_type == "_done":
            media = msg_data
        else:
            yield (msg_type, msg_data)
            if msg_type == "error":
                return
    if media is None:
        yield ("error", "Download produced no media file.")
        return
    if mode != "text":
        result["video" if is_video else "audio"] = media.path.name

    if needs_text and not captions:
        # Both engines decode the audio stream of a video directly. Avoid the
        # previous extra AAC conversion and temporary audio file.
        files = None
        for msg_type, msg_data in _transcribe_to_text_file(media.path, media.info, url, options):
            if msg_type == "_done":
                files = msg_data
            else:
                yield (msg_type, msg_data)
                if msg_type == "error":
                    return
        if files is None:
            yield ("error", "Text generation produced no output.")
            return
        result.update(files)

    if mode == "text" and media.path.exists():
        media.path.unlink()
        yield ("status", "Audio file cleaned up (text-only mode).")
    yield ("status", "Done! Your files are ready.")
    yield ("result", result)
