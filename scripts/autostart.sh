#!/usr/bin/env bash
# Keep the bots running whenever this Mac is logged in and online (macOS LaunchAgent).
#   scripts/autostart.sh on | off | status
# Every 30 s it starts whatever is down: recorders, paper bot, live bot. A bot that can't
# reach Kalshi exits and is retried here, so they come back on their own after Wi-Fi returns.
# Anything you stop by hand (scripts/live.sh stop etc.) stays stopped until you start it again.
# Holds a no-idle-sleep assertion while on; closing the lid still sleeps the Mac.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
LABEL="com.kalshi-btc15-sniper.autostart"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
case "${1:-status}" in
  run)  # what launchd runs; not for manual use
    mkdir -p data/logs
    caffeinate -is -w $$ &
    while true; do
      [ -f data/.stopped-recorders ] || scripts/recorders.sh start >/dev/null 2>&1 || true
      [ -f data/.stopped-paper ] || scripts/paper.sh start >/dev/null 2>&1 || true
      [ -f data/.stopped-live ] || scripts/live.sh start >/dev/null 2>&1 || true
      sleep 30
    done ;;
  on)
    mkdir -p "$HOME/Library/LaunchAgents" data/logs
    cat >"$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$ROOT/scripts/autostart.sh</string><string>run</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardOutPath</key><string>$ROOT/data/logs/autostart.log</string>
  <key>StandardErrorPath</key><string>$ROOT/data/logs/autostart.log</string>
</dict></plist>
PL
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    "$0" status ;;
  off)
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "autostart off (running bots keep running; stop them with their own scripts)" ;;
  status)
    if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then echo "autostart ON"; else echo "autostart OFF"; fi
    for t in recorders paper live; do [ -f "data/.stopped-$t" ] && echo "  $t: stopped by hand (start it to re-enable)"; done
    true ;;
esac
