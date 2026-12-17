#!/bin/bash
# Build the PO token generator used when YouTube shows its bot check.
# Safe to rerun. Keep VERSION equal to the version in pyproject.toml.
set -euo pipefail

VERSION=2.0.2
COMMIT=26475e9d3665b972c4aeb83b4dbaafcf64b88438

export PATH="/opt/homebrew/bin:$PATH"
cd "$(dirname "$0")"

# Build beside the old copy so a failed build leaves the working one alone.
NEW=pot-provider.new
rm -rf "$NEW"
git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$VERSION" \
    https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "$NEW"
if [ "$(git -C "$NEW" rev-parse HEAD)" != "$COMMIT" ]; then
    echo "Tag $VERSION no longer points at the expected commit. Stopping." >&2
    exit 1
fi

(cd "$NEW/server" && npm ci --no-fund --no-audit && npx tsc && npm prune --omit=dev --no-fund --no-audit)
node "$NEW/server/build/generate_once.js" --version

rm -rf pot-provider
mv "$NEW" pot-provider
echo "PO token generator ready."
