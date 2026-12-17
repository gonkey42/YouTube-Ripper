# YouTube Ripper

Local web utility that extracts audio and video from YouTube, transcribes with Whisper, and generates clean text transcripts.

## Features

- **Six output modes:** Audio Only, Text Only, Audio + Text, Video, Video + Text, HTML Highlights
- **Video quality selection:** 480p, 720p, 1080p, or Best Available
- **Audio format:** M4A (AAC) — plays on Mac, Android, iOS
- **Video format:** MP4 with merged audio
- **Transcription:** Whisper Turbo, run locally. It is the only model. The app uses MLX on Apple Silicon and faster-whisper on other machines. Media stays local during transcription.
- **Captions first:** The UI tries uploaded YouTube captions, then automatic English captions, and falls back to local transcription. Select Transcribe locally to always transcribe the audio.
- **Transcript controls:** One setting, the transcript source. Transcription is in English.
- **Text output:** Clean `.txt` transcript with title, source URL, transcript source, language, and paragraph breaks.
- **Real-time progress** via Server-Sent Events, including audio/video download percentage, speed, ETA, and keepalives during processing.
- **Download checks:** Saved-file links use the actual final extension, and missing or empty downloads report an error.
- **Supported URLs:** `youtube.com/watch`, `youtu.be`, `youtube.com/shorts`, `youtube.com/live`

## Output Modes

| Mode | What you get | Quality picker? |
|------|-------------|-----------------|
| Audio Only | M4A | No |
| Text Only | TXT transcript | No |
| Audio + Text | M4A + TXT | No |
| Video | MP4 | Yes |
| Video + Text | MP4 + TXT | Yes |
| HTML Highlights | HTML report | No |

**Video + Text** downloads the video once. If captions are unavailable or Transcribe locally is selected, the transcription engine reads the video's audio stream directly, without an intermediate AAC conversion.

## HTML Highlights

This mode writes one self-contained HTML page with a summary, highlights by topic, practical takeaways and limitations. Each point links to its moment in the video. The page has no scripts or external files.

The transcript comes from captions or local Whisper, as in the text modes. The app then runs the Claude Code CLI on this machine, with its tools turned off, so the transcript text goes to Anthropic and the run counts against the signed-in Claude account. Claude returns the content as JSON. The app builds the page itself and drops any timestamp that is not in the transcript. Transcripts over 60,000 characters, about an hour of speech, are read in parts before the report is written.

Live and upcoming videos return an error. Running the same video again replaces its report.

To start it from a script or another Tailscale machine:

```bash
curl -sN http://localhost:4039/rip \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.youtube.com/watch?v=VIDEO_ID", "mode": "highlights", "transcription": {"source": "captions"}}'
```

The response streams `data:` lines until the job ends. Success ends with `{"type": "result", "data": {"html": "Title [VIDEO_ID].html"}}`, and the report is then at `/files/<that name, URL-encoded>`. Failure ends with `"type": "error"`. Setup problems return HTTP 503 and a bad request returns 400. Keep the connection open until the last line.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager
- ffmpeg (`brew install ffmpeg`)
- Node.js 22+ for YouTube JavaScript challenges. On Homebrew systems, this app prefers `/opt/homebrew/opt/node/bin/node` without changing the system `node` link.
- For HTML Highlights only, the [Claude Code CLI](https://claude.com/claude-code), signed in. The app looks on `PATH`, then in `~/.local/bin`.

## Quick Start

```bash
cd tools/youtube-ripper
uv sync --locked
./setup_pot_provider.sh
uv run python app.py
```

Open http://localhost:4039, paste a YouTube URL, pick your mode, and hit **Rip It**.

For development with auto-reload:
```bash
FLASK_DEBUG=1 uv run python app.py
```

## Stack

| Component | Tool |
|-----------|------|
| YouTube download | yt-dlp |
| Transcription | Whisper Turbo, with MLX Whisper on Apple Silicon and faster-whisper elsewhere |
| Text generation | Python pathlib |
| Highlights | Claude Code CLI, rendered with Jinja |
| Web server | Flask |
| Frontend | Vanilla HTML/CSS/JS |

## Output

Files are saved to `output/` by default (gitignored). The UI shows clickable saved-file links after each run, so you can download the generated files directly from the browser.

Generated filenames include the YouTube id to avoid collisions between same-title videos:

- `Title [video_id].m4a`
- `Title [video_id].mp4`
- `Title [video_id].txt`
- `Title [video_id].html`

In "Text Only" mode, available captions produce the transcript without downloading media or loading Whisper. When local transcription is needed, the downloaded audio file is automatically deleted afterward. Video + Text transcribes the video directly when captions are unavailable.

The web form saves TXT transcripts for text modes. SRT/VTT export remains available through the API, but is not offered in the form. The transcript and progress messages identify whether the source is uploaded captions, automatic captions, MLX, or faster-whisper. The web interface uses English without a language picker. Caption selection excludes YouTube's machine-translated tracks; local transcription does not translate.

## Transcription speed

Turbo is the only model. There is no engine or model menu. The app picks the engine automatically. It uses MLX on the Apple GPU on Apple Silicon and faster-whisper on other machines. Set `YOUTUBE_RIPPER_TRANSCRIPTION_BACKEND` to `mlx` or `faster-whisper` to override that choice. The setting applies to every request, including requests from the web interface. The engine never switches during a job. If MLX fails, the app reports the error and does not fall back to faster-whisper.

The model downloads from Hugging Face on first use and stays on disk after that. The app unloads the model and releases its GPU memory when each job ends, so the server does not hold several gigabytes between jobs. Each job reloads the model, which takes a few seconds. faster-whisper uses voice activity detection. MLX uses its native no-speech filtering.

Choose captions when speed matters most. Choose Transcribe locally when you want a fresh transcription of the audio. English is supplied explicitly, avoiding language detection.

## Validation and maintenance

```bash
uv run python -m unittest discover -q
```

Startup and the web page check ffmpeg and Node.js and show actionable setup errors. Captions-only requests can work without ffmpeg; fallback to media download checks it before proceeding. The lockfile includes yt-dlp 2026.12.12 and MLX Whisper 0.4.3.

## Keeping yt-dlp current

YouTube changes often break older yt-dlp releases. LocalAI keeps yt-dlp current on Hal's Mac. It runs the updater, tests the app, and goes back if the test fails. Do not add another scheduled update here.

```bash
./update_ytdlp.sh          # move to the newest stable release
./update_ytdlp.sh --want 2026.12.12   # install exactly this version
./update_ytdlp.sh --back   # return to the previous set, and skip this one
./update_ytdlp.sh --force  # install a version that --back skipped
```

The updater installs yt-dlp, its JavaScript solver, the bot-check plugin and the generator built for that plugin into a new folder in `~/Library/Application Support/youtube-ripper/ytdlp/`. Set `YOUTUBE_RIPPER_YTDLP_DIR` to use another place. It runs the unit tests, makes a token and looks up one real video before it selects the set. When no job is running, the app exits and launchd starts it again with that set. This needs `start.sh`. An app started by hand must be restarted by hand. `uv.lock` does not change. If the set is missing or does not import, the app uses the versions in `uv.lock`.

Each run prints one JSON line. Exit code 0 means done, 10 means there was nothing to do, and 1 means it failed and nothing changed.

| Address | Answer |
|---------|--------|
| `GET /status` | Versions in use, whether they come from an updated set or `uv.lock`, `restart_needed`, `job_running` and `started_at` |
| `GET /selftest` | `ok` is true if one real YouTube lookup worked, without downloading. If not, `reason` is `bot_check`, `no_network` or `failed`. Only `failed` suggests a broken yt-dlp. It asks YouTube at most once every 10 minutes and repeats the last answer in between |

`job_running` stays true while work continues after a browser tab closes, and while a file is downloading.

## Notes

- The first local transcription downloads the Whisper Turbo model from Hugging Face. The download is about 1.5 GB for MLX.
- No database, application accounts, or cloud transcription service. HTML Highlights is the only mode that sends a transcript to a cloud service.
- Port: 4039
- The server binds to `0.0.0.0` for Tailscale reachability, but requests are accepted only from loopback and Tailscale client ranges by default.

## YouTube bot checks

YouTube sometimes answers "Sign in to confirm you're not a bot" for every video on a connection. It can clear by itself within minutes. The app needs no browser, cookies or Google account. When it meets the check it retries at once with a PO token, then again after 30, 90 and 180 seconds, and shows this in the progress messages.

`./setup_pot_provider.sh` builds the PO token generator, [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider), in `pot-provider/`, which git ignores. It needs git and Node.js. Without it the app still retries, but without a token. Its project says a token does not guarantee passing the check. The script builds the version that fits the installed plugin. It stops if the GitHub code is not the commit PyPI recorded for that release.

If the check never clears, run `./update_ytdlp.sh` first. The last resort is signing in. Use a spare Google account, because yt-dlp warns that YouTube can ban accounts used this way. Sign in with Firefox, then add `export YOUTUBE_RIPPER_COOKIES_FROM_BROWSER=firefox` to `start.sh` and restart the app. `YOUTUBE_RIPPER_COOKIES` takes a Netscape-format cookies file instead.

## Configuration

Optional environment variables:

| Variable | Default | Purpose |
|----------|---------|---------|
| `YOUTUBE_RIPPER_OUTPUT_DIR` | `output/` | Directory for generated files |
| `YOUTUBE_RIPPER_HOST` | `0.0.0.0` | Flask bind host |
| `YOUTUBE_RIPPER_PORT` | `4039` | Flask port |
| `YOUTUBE_RIPPER_ALLOWED_CLIENTS` | `127.0.0.0/8,::1/128,100.64.0.0/10,fd7a:115c:a1e0::/48` | Comma-separated allowed client IPs/CIDR ranges |
| `YOUTUBE_RIPPER_TRANSCRIPTION_BACKEND` | `auto` | Transcription engine for every request, including the web interface. One of `auto`, `mlx`, or `faster-whisper` |
| `YOUTUBE_RIPPER_WHISPER_DEVICE` | `cpu` | Device for the faster-whisper backend only |
| `YOUTUBE_RIPPER_WHISPER_COMPUTE_TYPE` | `int8` | Compute type for the faster-whisper backend only |
| `YOUTUBE_RIPPER_HIGHLIGHTS_MODEL` | `sonnet` | Claude model for HTML Highlights |
| `YOUTUBE_RIPPER_COOKIES_FROM_BROWSER` | unset | Browser cookies source for yt-dlp, such as `firefox` |
| `YOUTUBE_RIPPER_COOKIES` | unset | Netscape-format cookies file path |

`auto` selects MLX on Apple Silicon and faster-whisper elsewhere. Setting `mlx` on any other machine is an error.
