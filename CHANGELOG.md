# Changelog

## 1.4.0 — 2026-12-24

- New limits: critical from 9.2 A per pin (was 9.5), the lower end of what the contacts are rated
  for; warning from 8.8 A (was 8.5), because 8.3 A is normal at 600 W.
- Uneven load is now found at low power, too, and the alert names the pin and the likely cause. The
  largest allowed difference between two pins can be set from 1 to 8 A (normally 3 A).
- Linux and Windows update themselves: confirm the notification or press *Update*, and the new
  version is downloaded, checked, installed and started. If it doesn't run, the old one comes back.
- The button at the bottom right of the popup is now called *Settings*.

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
