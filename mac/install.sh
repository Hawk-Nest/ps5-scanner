#!/bin/sh
# Install (or reinstall) the Mac runner as a launchd agent.
#   sh mac/install.sh                               alerts as macOS notifications (default)
#   ALERT_CHANNEL=ntfy NTFY_TOPIC=<topic> sh mac/install.sh   alerts to the phone instead
#   INTERVAL=600 sh mac/install.sh                  change the interval (seconds, default 900)
# Settings live in ~/.config/ps5-scanner/env (ALERT_CHANNEL, NTFY_TOPIC, MAX_PRICE,
# BLIND_RUNS, REALERT_HOURS, PS5_PYTHON); only the keys passed here are changed, the rest are kept.
# Uninstall: sh mac/uninstall.sh
set -eu

LABEL="com.hawknest.ps5-scanner"
REPO_DIR=$(cd "$(dirname "$0")/.." && pwd)
CONFIG_DIR="$HOME/.config/ps5-scanner"
ENV_FILE="$CONFIG_DIR/env"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
INTERVAL=${INTERVAL:-900}
DOMAIN="gui/$(id -u)"

# Values are sourced by run_scanner.sh, so allow only plain tokens.
check_value() {
    case "$2" in
        "" | *[!A-Za-z0-9_./-]*) echo "Invalid $1: use letters, digits, '_', '-', '.', '/'." >&2; exit 1 ;;
    esac
}

# Replace one KEY=value line, keeping every other line.
set_env() {
    check_value "$1" "$2"
    if [ -f "$ENV_FILE" ]; then
        grep -v "^$1=" "$ENV_FILE" >"$ENV_FILE.tmp" || true
    else
        : >"$ENV_FILE.tmp"
    fi
    printf '%s=%s\n' "$1" "$2" >>"$ENV_FILE.tmp"
    mv "$ENV_FILE.tmp" "$ENV_FILE"
}

has_env() {
    [ -f "$ENV_FILE" ] && grep -q "^$1=" "$ENV_FILE"
}

# Validate everything before touching the running agent.
case "$INTERVAL" in
    "" | *[!0-9]* | 0*) echo "INTERVAL must be a positive whole number of seconds." >&2; exit 1 ;;
esac
if [ "$INTERVAL" -lt 60 ]; then
    echo "INTERVAL must be at least 60 seconds." >&2
    exit 1
fi
case "${ALERT_CHANNEL:-mac}" in
    mac | ntfy) ;;
    *) echo "ALERT_CHANNEL must be 'mac' or 'ntfy'." >&2; exit 1 ;;
esac
mkdir -p "$CONFIG_DIR" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
umask 077

if [ -n "${ALERT_CHANNEL:-}" ]; then
    set_env ALERT_CHANNEL "$ALERT_CHANNEL"
elif ! has_env ALERT_CHANNEL; then
    set_env ALERT_CHANNEL mac
fi
[ -n "${NTFY_TOPIC:-}" ] && set_env NTFY_TOPIC "$NTFY_TOPIC"
[ -n "${PS5_PYTHON:-}" ] && set_env PS5_PYTHON "$PS5_PYTHON"
# 24 runs of 15 minutes = 6 hours with no readable page before the "blind" warning.
has_env BLIND_RUNS || set_env BLIND_RUNS 24
# Repeat an alert every 6 hours while a product stays in stock, in case a banner was missed.
has_env REALERT_HOURS || set_env REALERT_HOURS 6

if grep -q '^ALERT_CHANNEL=ntfy$' "$ENV_FILE" && ! has_env NTFY_TOPIC; then
    echo "ALERT_CHANNEL=ntfy needs NTFY_TOPIC: NTFY_TOPIC=<topic> sh mac/install.sh" >&2
    exit 1
fi
umask 022

xml_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}
SCRIPT_XML=$(xml_escape "$REPO_DIR/mac/run_scanner.sh")
LAUNCHD_LOG_XML=$(xml_escape "$HOME/Library/Logs/ps5-scanner.launchd.log")

cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/sh</string>
        <string>$SCRIPT_XML</string>
    </array>
    <key>StartInterval</key>
    <integer>$INTERVAL</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
    <key>StandardOutPath</key>
    <string>$LAUNCHD_LOG_XML</string>
    <key>StandardErrorPath</key>
    <string>$LAUNCHD_LOG_XML</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null

# bootout returns before the job is gone; bootstrap too early fails with error 5.
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
tries=0
while launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -gt 20 ]; then
        echo "$LABEL did not unload after 10 s; run: launchctl bootout $DOMAIN/$LABEL" >&2
        exit 1
    fi
    sleep 0.5
done
launchctl bootstrap "$DOMAIN" "$PLIST"

echo "Installed $LABEL: every $INTERVAL s while the Mac is awake, alerts via $(sed -n 's/^ALERT_CHANNEL=//p' "$ENV_FILE")."
echo "Log: $HOME/Library/Logs/ps5-scanner.log"
