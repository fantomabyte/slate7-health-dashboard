# Changelog

## 1.0.0 - 2026-12-12

- Initial stable public release.
- Validated against physical GL.iNet Slate 7 hardware.
- Verified SSH, DNS, MagicDNS and Tailscale connectivity.
- Verified SQLite history collection and chart rendering.
- Fixed missing historical values being displayed as zero.
- Added dashboard preview using synthetic telemetry.
- Released under the MIT License.
- Passed all seven offline unit tests.

## 0.1.0

- Initial repository import of the existing dashboard (application identifies itself as v3).
- Move router connection, SSH key path, MagicDNS target, port and data directory into environment configuration.
- Remove machine-specific dashboard subtitle.
- Add systemd deployment, installation instructions and offline tests.
- Retain collection logic, alert thresholds, history schema and UI.
