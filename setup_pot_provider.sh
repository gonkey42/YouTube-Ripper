#!/bin/bash
# Build the PO token generator used when YouTube shows its bot check.
# Usage: setup_pot_provider.sh [VERSION FOLDER]
# With no arguments it builds the version that fits the locked plugin.
# It only builds the commit that PyPI recorded for that release of the plugin.
set -euo pipefail

export PATH="/opt/homebrew/bin:$PATH"
cd "$(dirname "$0")"

VERSION=${1:-$(.venv/bin/python -c 'from importlib.metadata import version; print(version("bgutil-ytdlp-pot-provider"))')}
DEST=${2:-pot-provider}

# Build beside the old copy so a failed build leaves the working one alone.
NEW="$DEST.new"
rm -rf "$NEW"
git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$VERSION" \
    https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "$NEW"

# Check before npm runs anything from the download.
EXPECTED=$(.venv/bin/python -c 'import sys, update_ytdlp; print(update_ytdlp.release_commit(sys.argv[1]))' "$VERSION")
ACTUAL=$(git -C "$NEW" rev-parse HEAD)
if [ "$ACTUAL" != "$EXPECTED" ]; then
    echo "GitHub tag $VERSION is commit $ACTUAL, but PyPI's release came from $EXPECTED. Stopping." >&2
    rm -rf "$NEW"
    exit 1
fi

(cd "$NEW/server" && npm ci --no-fund --no-audit && npx tsc && npm prune --omit=dev --no-fund --no-audit)
BUILT=$(node "$NEW/server/build/generate_once.js" --version)
if [ "$BUILT" != "$VERSION" ]; then
    echo "Expected generator $VERSION but built $BUILT. Stopping." >&2
    exit 1
fi

rm -rf "$DEST"
mv "$NEW" "$DEST"
echo "PO token generator $VERSION ready."
