#!/bin/sh
# Remove the Mac runner. Keeps the saved topic, state and log.
set -eu

LABEL="com.hawknest.ps5-scanner"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Removed $LABEL."
