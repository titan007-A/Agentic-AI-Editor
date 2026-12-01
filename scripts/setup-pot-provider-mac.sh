#!/bin/bash
# Install the PO token server (bgutil-ytdlp-pot-provider) on macOS, so YouTube calls carry
# proof-of-origin tokens (download.py). It runs on 127.0.0.1:4416 as the launchd service
# com.agentic-editor.pot, and POT_PROVIDER_URL goes into .env; restart the editor after
# (scripts/macos-service.sh restart). Its version matches the bgutil-ytdlp-pot-provider
# plugin in pyproject.toml: change both together. Run again to reinstall.
set -e
export PATH=/opt/homebrew/bin:$PATH

VERSION=2.0.2
SRC="$HOME/bgutil-ytdlp-pot-provider"
PLIST="$HOME/Library/LaunchAgents/com.agentic-editor.pot.plist"
LOGDIR="$HOME/Library/Logs/agentic-editor"
PORT=4416
REPO="$(cd "$(dirname "$0")/.." && pwd)"
NODE="$(command -v node || true)"

echo "==> PO token server $VERSION"
if [ -z "$NODE" ]; then
  echo "node not found: brew install node"
  exit 1
fi
MAJOR=$("$NODE" -p 'process.versions.node.split(".")[0]')
if [ "$MAJOR" -lt 22 ]; then
  echo "node $MAJOR is too old: the server needs 22 or newer (brew upgrade node)"
  exit 1
fi

if [ -d "$SRC/.git" ]; then
  echo "==> Updating $SRC to $VERSION"
  git -C "$SRC" fetch -q --depth=1 origin "refs/tags/$VERSION:refs/tags/$VERSION"
  git -C "$SRC" -c advice.detachedHead=false checkout -q "$VERSION"
else
  echo "==> Cloning into $SRC"
  git -c advice.detachedHead=false clone -q --depth=1 --branch "$VERSION" \
    https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "$SRC"
fi

echo "==> Building"
cd "$SRC/server"
npm ci --no-audit --no-fund --loglevel=error
npx tsc

mkdir -p "$LOGDIR" "$(dirname "$PLIST")"
cat > "$PLIST" << XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.agentic-editor.pot</string>
    <key>ProgramArguments</key>
    <array>
        <string>$NODE</string>
        <string>$SRC/server/build/main.js</string>
        <string>--port</string>
        <string>$PORT</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$SRC/server</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$LOGDIR/pot.log</string>
    <key>StandardErrorPath</key>
    <string>$LOGDIR/pot.log</string>
    <key>ThrottleInterval</key>
    <integer>10</integer>
</dict>
</plist>
XML

launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "==> Service loaded; waiting for it to answer..."
for _ in $(seq 1 30); do
  if curl -s -o /dev/null "http://127.0.0.1:$PORT/ping"; then break; fi
  sleep 1
done
if ! PING=$(curl -s "http://127.0.0.1:$PORT/ping"); then
  echo "ERROR: the PO token server doesn't answer; see $LOGDIR/pot.log"
  exit 1
fi
echo "==> Answering: $PING"

if ! grep -q '^POT_PROVIDER_URL=' "$REPO/.env" 2>/dev/null; then
  echo "POT_PROVIDER_URL=http://127.0.0.1:$PORT" >> "$REPO/.env"
  echo "==> Added POT_PROVIDER_URL to $REPO/.env"
fi
echo "Next: scripts/macos-service.sh restart"
