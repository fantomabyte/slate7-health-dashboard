# Slate 7 Health Dashboard

A local, self-hosted monitoring dashboard for the GL.iNet Slate 7 (GL-BE3600).
Python runs on a Linux workstation, collecting telemetry over SSH and storing
history in SQLite. The browser interface is embedded in the application.

## Dashboard Preview

![Slate 7 Health Dashboard](docs/images/dashboard.png)

*Demonstration screenshot using synthetic telemetry.*

## Features

- CPU, memory, temperature, fan RPM/output, storage and uptime
- Uplink type, Wi-Fi signal/noise, throughput, SNR and connected clients
- Tailscale, MagicDNS, DNS, VPN and configuration change monitoring
- Gateway and internet latency, packet loss and reconnect tracking
- Health alerts and charts covering 30 minutes to 30 days

## Architecture

Browser (localhost:8765) -> Python HTTP server on Linux -> OpenSSH -> Slate 7

Fast polling targets 2 seconds, slow polling 10 seconds, diagnostics 30 seconds,
and SQLite sampling 10 seconds. Sample history is pruned after 30 days during
hourly cleanup. Daily traffic totals and metadata are not pruned by that cleanup.

## Requirements

- Linux, Python 3, OpenSSH client and a user systemd session
- GL.iNet Slate 7 with SSH access and OpenWrt/GL.iNet utilities
  (`uci`, `iwinfo`, `ubus`, `ip`, `nslookup`, `ping`, standard shell tools)
- A trusted router SSH host key and an authorized key usable non-interactively.
  The original implementation uses root access to read router metrics.
- Tailscale on the router and a MagicDNS hostname to test.

No third-party Python packages are required.

## Installation

On Fedora, install prerequisites if needed:

```bash
sudo dnf install python3 openssh-clients
```

From the cloned repository:

```bash
bash install.sh
nano ~/.config/slate7-dashboard/config.env
```

Set the actual router address, SSH key path and MagicDNS hostname.
The example MagicDNS hostname is a placeholder and must be replaced.
The router default is the Slate 7 factory LAN address. Never commit SSH keys.
For a new installation, authorize a key using the router's supported SSH
configuration and verify the router host key before connecting.

Verify the SSH connection (adjust the address and key as needed):

```bash
ssh -i ~/.ssh/slate7_dashboard -o BatchMode=yes root@192.168.8.1 'uptime'
```

The installer backs up existing source and service files under
`~/.local/state/slate7-dashboard/backups/`, preserves the existing database
and config, refuses to deploy while the service is active, and does not
enable or start it.

After configuring:

```bash
systemctl --user start slate7-dashboard.service
systemctl --user status slate7-dashboard.service
```

Open http://127.0.0.1:8765 (or the configured port).

Optional automatic startup at user login:

```bash
systemctl --user enable slate7-dashboard.service
```

Logs and stopping:

```bash
journalctl --user -u slate7-dashboard.service -n 50 --no-pager
systemctl --user stop slate7-dashboard.service
```

## Settings

| Variable | Default / purpose |
| --- | --- |
| `SLATE7_ROUTER` | `root@192.168.8.1` |
| `SLATE7_SSH_KEY` | `~/.ssh/slate7_dashboard` |
| `SLATE7_MAGICDNS_HOST` | Required; actual router MagicDNS hostname |
| `SLATE7_PORT` | `8765` |
| `SLATE7_DATA_DIR` | `~/.local/share/slate7-dashboard` |

Systemd reads `~/.config/slate7-dashboard/config.env`. For a manual run,
export these variables in the shell first. HTTP is intentionally loopback-only.

## API and history

- `/` and `/index.html`: dashboard
- `/api/status`: current telemetry and connected client details
- `/api/history?range=30m`: historical samples (`30m`, `1h`, `24h`, `7d`, `30d`)

The app creates `slate7_history.db` in the data directory. To preserve
history, back up the database separately using SQLite's backup API or stop
the service and copy the database and any remaining WAL/SHM files together.

## Security and privacy

The HTTP API has no built-in authentication and exposes device names,
IP/MAC addresses, SSIDs and diagnostics. Keep the listener on loopback;
do not expose directly to the LAN or via Tailscale Funnel. Any remote access
requires an authenticated, restricted access layer. Keep SSH keys, private
configuration, databases and real-network screenshots out of Git.
Router commands are intended to collect data, not change configuration,
but the SSH account has root privileges.

## Development

```bash
python3 -m unittest discover -s tests -v
```

Offline tests cover configuration, parsing, mocked SSH, history and status.
Live router validation is recommended for new deployments.

Licensed under the [MIT License](LICENSE).
