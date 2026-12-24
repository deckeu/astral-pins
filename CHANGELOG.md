# Changelog

## 1.3.0 — 2026-12-24

- Looks for a new version once a day and suggests the update: in the popups, as one notification
  per version, and in the Android app. It only opens the download page, and can be turned off.
- Fixed (Linux): the programs of 1.2.0 called themselves 1.1.0.

## 1.2.0 — 2026-12-24

- Stacked graph in the popups and the Android app: every pin in its own colour, adding up to the
  total in watts or amps.

## 1.1.0 — 2026-12-24

- Windows preview (`windows/`): tray icon, popup, alerts and auto-shutdown for the ROG
  Astral and WireView Pro II.
- Android app (`android/`) that shows the readings over the local network, from Linux and
  Windows PCs. Off by default and read-only. The PC offers it once, on the first launch.
- Graphs have labelled axes, show single readings, and can be zoomed up to an hour.
- Reading the Astral on Linux takes one request instead of 24, about an eighth of the CPU
  time.
- Adjustable measuring interval (100-2000 ms), which the Android app follows. Alerts now need
  about 2 s of abnormal readings instead of 3 samples.
- Fixed (Linux): with an old critical alert still open, a single new critical reading shut
  the PC down at once. The 30 s countdown now restarts after 10 s without critical readings.
- Fixed (Linux): one failed sensor read no longer counts as an all-clear.

## 1.0.0 — 2026-11-25

First release.

- ROG Astral per-pin current/voltage reader over NVIDIA I2C (read-only)
- Watchdog user service: per-pin limits, imbalance and voltage-sag checks,
  KDE alert dialog with shutdown option, 30 s auto-shutdown on unanswered critical alerts
- Tray icon with live pin bars and a popup anchored to the icon (layer-shell)
- Optional per-pin history graphs
- Thermal Grizzly WireView Pro II support: second card, temperatures, PSU limit,
  fault flags, display screen switching
- Installer/uninstaller with optional udev rules
