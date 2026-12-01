#!/usr/bin/env bash
set -euo pipefail

factory="$(cd "$(dirname "$0")/.." && pwd)"
src="$factory/scripts/systemd"
dest="$HOME/.config/systemd/user"
mkdir -p "$dest"
sed "s|@FACTORY@|$factory|g" "$src/factory-watch.service" > "$dest/factory-watch.service"
ln -sfn "$src/factory-watch.timer" "$dest/factory-watch.timer"
systemctl --user daemon-reload
systemctl --user enable --now factory-watch.timer
systemctl --user is-active --quiet factory-watch.timer || { echo "factory-watch.timer is not active" >&2; exit 1; }
echo "factory-watch.timer active for $factory; logs: journalctl --user -u factory-watch"
