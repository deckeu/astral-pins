# astral-pins

Per-pin **12V-2x6 / 12VHPWR** current monitoring and over-current watchdog for Linux
(and, as a [preview](#windows-preview), Windows), with an [Android app](#android-app):
the GPU Tweak III "Power Detector+" experience for **ASUS ROG Astral** RTX 50 cards,
plus optional **Thermal Grizzly WireView Pro II** support.

![Tray readout with both devices and per-pin graphs (rendered with sample data)](docs/screenshot.png)

## Features

- **Live per-pin readings** from the ROG Astral's onboard current sensor (ITE IT8915FN,
  read over the NVIDIA driver's I2C buses), no root needed once access is granted.
- **Watchdog** (systemd user service), checked 4 times a second, alert after about 2 s sustained:

  | Condition | Level |
  |---|---|
  | any pin ≥ 9.2 A (lower end of the contacts' 9.2–9.5 A rating) | critical |
  | any pin ≥ 8.8 A (8.3 A is normal at 600 W) | warning |
  | highest and lowest pin differ by ≥ 3 A (adjustable from 1 to 8 A) | warning |
  | a pin below 11.4 V while total ≥ 10 A | warning |
  | WireView device fault flag set | warning |
  | current keeps going over 9.2 A and back (about half of 10 s) | warning |

  Alerts pop up a window offering **Shut down now / Ignore for 5 minutes**. An unanswered
  **critical** alert powers the PC off after **30 s** if the problem is still present, or if the
  sensor that reported it can't be read any more. Only *Ignore* stops that, for the pins shown;
  a closed alert comes back. Shutting down closes all programs, so unsaved work is lost.
- **Tray icon** (StatusNotifierItem): six live bars, one per pin; colored border on
  alerts. Left-click opens a popup *anchored to the icon* (Wayland layer-shell) with
  per-device cards: total power, per-pin bars with peaks and 8.8/9.2 A marks,
  voltages, power history, and optional per-pin graphs.
- **WireView Pro II** (USB): second card with per-pin current/voltage, totals,
  temperature probes, PSU power limit, fault flags, and a button to cycle the
  device's display screen.

## Supported hardware

| Device | Status |
|---|---|
| ASUS ROG Astral RTX 5080 (subsystem `1043:8A45`) | tested |
| ASUS ROG Astral RTX 5090 / other Astral RTX 50 | same sensor per community reports, untested here |
| Thermal Grizzly WireView Pro II (fw 5) | tested |
| WireView Pro II Noctua Edition | same protocol per community reports, untested here |

Other GPUs have no per-pin sensor; the WireView part works with any GPU.

## Requirements

- Python 3 (standard library only for the watchdog)
- NVIDIA proprietary or open kernel driver (exposes the `NVIDIA i2c adapter` buses), `i2c-dev` module
- Tray: PyGObject, GTK 3, gtk-layer-shell, pycairo
  - Fedora: `python3-gobject gtk3 gtk-layer-shell python3-cairo`
  - Debian/Ubuntu: `python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1`
- Alerts: a window of the tray program, or `kdialog` without it; notifications: `notify-send`

Developed on Fedora Kinoite / Bazzite, KDE Plasma on Wayland.

## Install

```bash
tar xzf astral-pins-*-linux.tar.gz && cd astral-pins-*/
./install.sh --system   # first time: udev rules for I2C + WireView access (asks for sudo)
```

`./install.sh` alone (no root) installs into `~/.local/bin` and enables the
`astral-pins` and `astral-pins-tray` systemd **user** services. If OpenRGB's or
ddcutil's udev rules already give you `/dev/i2c-*` access, `--system` is only needed
for the WireView. Use `--no-tray` to skip the tray; alerts then need
`kdialog`. `--headless` skips the tray too, but also installs if `kdialog` is missing (it is still
used if you have it). Without it, a critical alert is only a notification, and the PC shuts down
after 30 s unless you run `astral-pins --ignore`.

Remove with `./uninstall.sh` (add `--system` to remove the udev rules too).

## Usage

```bash
astral-pins                   # live per-pin view in the terminal
astral-pins --once            # one reading
astral-pins --test-alert      # show the alert with fake data ("Shut down" is a dry run)
astral-pins --ignore          # answer the open alert with Ignore
astral-pins --wv-screen temp  # switch WireView display: main|simple|current|temp|status
journalctl --user -u astral-pins -f
```

Thresholds are constants at the top of the watchdog section in `astral-pins`.

## Graphs and measuring interval

The popup's graphs show the last 2 minutes. Point at a graph to read a single sample, turn
the mouse wheel to change the time axis (up to an hour) and double-click to reset it.

*Settings* at the bottom right sets how often the PC measures, from 100 to 2000 ms, and how far two
pins may differ before you get a warning, from 1 to 8 A (normally 3 A). An alert needs about 2 s of abnormal readings at any setting. The Astral's sensor has a new value
only twice a second, so it is read at most 5 times a second. For the alerts it is always read at least
4 times a second; a WireView follows your setting.

Each point in a graph is the highest reading of its slice of time (one second in the 2-minute
view), so short peaks stay visible. An outage of the sensor shows as a gap. The numbers and bars settle twice a second on the average of the
latest readings, or on the highest one for a pin that reached the warning level. Alerts and peaks
use every reading.

*Stacked graph* shows all pins on top of each other, each in its own colour, adding up to the
total in watts or amps. Every point is one single reading, the one with the highest total in its
slice of time. If one area is thicker than the others, that pin carries more than its share.

## Updates

The PC programs and the Android app ask GitHub once a day for the number of the newest version.
If there is a newer one, you get one notification (on the phone, a message) and an *Update* button.

- **Linux and Windows** update themselves once you confirm: the new version is downloaded from
  GitHub, compared with the checksum GitHub names for it, installed and started. The connector isn't
  watched for a few seconds meanwhile, so it doesn't start during an alert. If the new version
  doesn't run, the previous one is put back. Settings are kept. Changes to the Linux system rules
  (`--system`) still need `./install.sh --system`.
- **Android**, and PC copies that can't replace themselves (for example in *Program Files*), open
  the download page instead.

Nothing is installed without your confirmation, and nothing about you or your readings is sent. To
turn the check off: on Linux and Android in *Settings*, on Windows in the tray menu.

## Android app

Shows the readings on a phone or tablet next to you while you play, with the PC on Linux or
Windows. Needs Android 8 or later. In short:

1. On the PC, choose *Turn on phone app* when it asks on the first launch, or later in the
   window behind the tray icon.
2. On the phone, install `astral-pins-*-android.apk` from the
   [latest release](https://github.com/deckeu/astral-pins/releases/latest). Android asks you
   to allow installs from your browser, because the app isn't from the Play Store.
3. Open the app, tap your PC in the list and enter the 8-digit code the PC shows.

The app remembers the PC, finds it again if its address changes, and keeps the screen on
while readings arrive. It sounds an alarm on warnings and critical readings, but only while
it is on screen; the PC's own alert and auto-shutdown don't depend on it. Pinch a graph to
change its time axis, double-tap to reset, touch it to read a sample. The button at the top
switches between bars, one graph per pin and the stacked graph. *Settings* has the
refresh rate (the PC's own by default), the alarm sound and *Forget this PC*.

If the app doesn't find the PC: both must be in the same network (no guest Wi-Fi or VPN), and
the firewall must allow port 47125 (TCP and UDP). Windows asks once: choose *Allow*.

Phone access is off by default and read-only: nothing on the phone can change or shut down the
PC. The PC answers only local addresses that send the code, and blocks an address for a minute
after 5 wrong codes. The connection isn't encrypted, so others in your network could read
the values and the code; use it in a network you trust. On Linux without the tray:
`systemctl --user enable --now astral-pins-phone` and `astral-pins-phone --code`
(`--new-code` to unpair all phones).

To build it: `cd android && ./gradlew assembleDebug` (JDK 17+, Android SDK 36). A build of your
own has a different signature, so uninstall the released app first.

## Windows (preview)

> An earlier preview was tested on one Windows PC; later versions passed the automated tests only. Before relying on it for protection, compare its
> readings with GPU Tweak III or HWiNFO.

`windows/` holds a separate program with the same limits, alerts, 30 s auto-shutdown and
popup, in a single process with a tray icon. It needs 64-bit Windows 10/11 and the NVIDIA
driver, and no administrator rights. Differences from the Linux version:

- Astral pins are numbered 1-6, as other Windows tools do. Pin 1 is `P0` on Linux.
- Only known ROG Astral cards are read (list in `windows/astral_hw.py`).
- It runs only while you are logged in. Turn on *Start with Windows* in the tray menu.
- The alert doesn't take keyboard focus, so typing in a game can't answer it. Exclusive
  fullscreen games may hide it; the countdown runs anyway.
- The tray menu also has a dry-run test alert, a diagnostics report and the log.

Close Thermal Grizzly's software first: only one program can use the WireView.

Unzip `astral-pins-*-windows-x64.zip` from the
[latest release](https://github.com/deckeu/astral-pins/releases/latest) and run `astral-pins.exe`. It isn't code-signed, so
SmartScreen may warn about it. To run from source instead (Python 3.12):

```powershell
cd windows
pip install -r requirements.txt
python astral_app.py
```

## How it talks to the hardware

**ROG Astral** — I2C address `0x2B` on one of the NVIDIA buses, 24 bytes from register
`0x80`: 6 pins × (u16 mV, u16 mA), big-endian, SMBus **reads only**. On
Windows the same block is read through NVAPI's I2C read call.

**WireView Pro II** — USB CDC-ACM (`0483:5740`), 115200 8N1, polled. Commands sent:
`0x01` (identify), `0x04` (100-byte little-endian sensor frame, sanity-checked since the
protocol has no CRC), and `0x0C <E0–E4>` (screen change, only on request). Config
writes, fault clearing, calibration, flash and bootloader commands are never sent.
Only one program can hold the port: don't run the vendor app or `wireviewd` at the
same time.

Programs share data through `$XDG_RUNTIME_DIR/astral-pins.json` and `wireview.json`;
the tray never touches the hardware.

## Disclaimer

Not affiliated with ASUS or Thermal Grizzly. The register layouts come from community
reverse engineering and may change with firmware updates. This is a monitoring aid,
not a certified safety device: inspect and seat your power cable properly.

## Credits

- [vhpwr-guard](https://github.com/eugeneoh04/vhpwr-guard) — Astral sensor register layout
- [wireview-hwmon](https://github.com/emaspa/wireview-hwmon) and
  [wireview-linux](https://github.com/emaspa/wireview-linux) — WireView Pro II protocol
- [wireview-monitor](https://github.com/panayotovip/wireview-monitor)
- [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) and
  [12vhpwr-guard](https://github.com/humza-khalid/12vhpwr-guard): NVAPI sensor access and card ids

## License

[MIT](LICENSE)
