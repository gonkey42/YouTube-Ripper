#!/bin/bash
# Start YouTube Ripper Flask server
# Called by launchd plist

cd /Users/hal9000/claudebot/tools/youtube-ripper

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
# launchd restarts the app whenever it exits, so it may exit to load a new yt-dlp.
export YOUTUBE_RIPPER_SELF_RESTART=1

exec /Users/hal9000/.local/bin/uv run python app.py
