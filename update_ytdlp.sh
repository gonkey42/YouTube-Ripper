#!/bin/bash
# Move yt-dlp and its helpers to the newest release. See update_ytdlp.py.
OWNER_HOME=$(eval echo "~$(id -un)")
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$OWNER_HOME/.local/bin"
cd "$(dirname "$0")" || exit 1
exec .venv/bin/python update_ytdlp.py "$@"
