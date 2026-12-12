#!/usr/bin/env bash
# Makes PodBridge start (hidden) when you log in on macOS, so plugging in an iPod always syncs.
# Undo with:  launchctl unload ~/Library/LaunchAgents/top.crazychicken.podbridge.plist && rm ~/Library/LaunchAgents/top.crazychicken.podbridge.plist
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
home_="${PODBRIDGE_HOME:-$HOME/PodBridge}"
plist="$HOME/Library/LaunchAgents/top.crazychicken.podbridge.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>top.crazychicken.podbridge</string>
  <key>ProgramArguments</key><array>
    <string>$home_/venv/bin/python</string><string>-m</string><string>podbridge</string><string>--background</string>
  </array>
  <key>WorkingDirectory</key><string>$here</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
</dict></plist>
EOF
launchctl unload "$plist" 2>/dev/null || true
launchctl load "$plist"
echo "PodBridge will start when you log in. It is running now: open http://127.0.0.1:8737"