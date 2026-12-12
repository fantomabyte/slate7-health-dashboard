#!/usr/bin/env bash
set -euo pipefail
umask 077
src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
app="$HOME/.local/share/slate7-dashboard"
cfg="$HOME/.config/slate7-dashboard"
units="$HOME/.config/systemd/user"
unit=slate7-dashboard.service

if systemctl --user is-active --quiet "$unit"; then
    echo "Stop $unit before deploying; no changes made." >&2
    exit 1
fi
mkdir -p "$app" "$cfg" "$units"
if [[ -f "$app/slate7_dashboard.py" || -f "$units/$unit" ]]; then
    backups="$HOME/.local/state/slate7-dashboard/backups"
    mkdir -p "$backups"
    backup="$(mktemp -d "$backups/deploy-XXXXXXXX")"
    [[ ! -f "$app/slate7_dashboard.py" ]] || cp -p "$app/slate7_dashboard.py" "$backup/"
    [[ ! -f "$units/$unit" ]] || cp -p "$units/$unit" "$backup/"
    echo "Previous deployment saved to $backup"
fi
if [[ ! -e "$cfg/config.env" ]]; then
    install -m 600 "$src/config.env.example" "$cfg/config.env"
fi
install -m 644 "$src/slate7_dashboard.py" "$app/slate7_dashboard.py"
install -m 644 "$src/systemd/$unit" "$units/$unit"
systemctl --user daemon-reload
echo "Installed without starting or enabling the service."
echo "Review $cfg/config.env before starting the dashboard."
