# razerfw

Linux firmware updater for Razer peripherals.

Razer ships Windows-only firmware updaters, is absent from LVFS/fwupd, and
OpenRazer has no firmware write path. `razerfw` closes that gap: it detects
connected Razer devices, reports whether their firmware is outdated, and — for
devices with a proven flash path — updates them.

**Status:** `check` works broadly. The Ornata V3 X keyboard (`1532:02a2`)
has a maintainer-verified flash. One successful wired Basilisk V3 Pro update
is [documented here](docs/re/basilisk-hyperpolling.md#hardware-flash-report).
The mouse remains `untested` pending review and is refused by default.

Not affiliated with, authorised by, or endorsed by Razer Inc. "Razer" and the
device names below are their trademarks, used here only to say which hardware
this talks to. razerfw downloads Razer's own updater binaries from Razer's
servers at runtime and redistributes nothing. Firmware flashing can permanently
destroy hardware; there is no warranty (see the License section).

## Supported devices

Everything razerfw knows about ships in
[`src/razerfw/index/devices.yaml`](https://github.com/rashidmya/razerfw-updater/blob/master/src/razerfw/index/devices.yaml).
If your device is not here, `check` will list it as unknown and no flash is
possible.

| device | USB ID | latest indexed firmware | trust |
|---|---|---|---|
| Razer Ornata V3 X | `1532:02a2` | 2.01.00 | `maintainer-verified` |
| Razer BlackShark V3 Pro (USB cable) | `1532:0576` | 1.3.3 | `untested` |
| Razer BlackShark V3 Pro (wireless) | `1532:0577` | — (flash over `1532:0576`) | `untested` |
| Razer DeathAdder V2 X HyperSpeed (receiver) | `1532:009c` | 1.02.00 | `untested` |
| Razer Basilisk V3 Pro (wired) | `1532:00aa` | 2.00.03 (experimental DFU) | `untested` |
| Razer HyperPolling Wireless Dongle | `1532:00b3` | 2.00.02 (extract only) | `untested` |

Basilisk recovery after an interrupted write has only been simulated. The dongle supports reads and extraction only. Both use
[historical Razer packages](docs/re/basilisk-hyperpolling.md). The latest
indexed release can be older than the installed firmware. The receiver
requires direct hidraw permission to query its own version.

`untested` means the index has no accepted flash report for that device
— see "The safety model" below before you volunteer.

## Install

Requires Linux and Python 3.11 or newer.

Flashing (and `razerfw extract`) also needs **7-Zip** on `PATH` as `7z`, to open
Razer's updater `.exe`. `razerfw check` does not. A Python package cannot pull
in a system tool, so install it yourself:

| distro | package |
|---|---|
| Arch | `pacman -S 7zip` |
| Debian/Ubuntu | `apt install p7zip-full` |

Elsewhere, look for 7-Zip under whatever name your distribution gives it —
`7zip`, `p7zip` and `p7zip-full` are all in use. `innoextract` works as a
fallback if you have that instead. The AUR package
depends on `7zip` already, so this only applies to the `pipx` route.

From PyPI:

```bash
pipx install razerfw
```

⚠ `pipx` installs to `~/.local/bin`, which `sudo` drops from `PATH` via its
`secure_path` default on essentially every distro — so plain `sudo razerfw`
after a `pipx install` fails with `command not found`. The flashing examples
below use `sudo "$(command -v razerfw)"`, which resolves the path in your own
shell before `sudo` sees it. A system-wide install (the AUR package, or
`sudo pip install --break-system-packages razerfw`) puts `razerfw` on
`secure_path` and needs no such dance.

On Arch and derivatives, the AUR package installs the udev rule and the
`razerfw` group automatically:

```bash
# via your AUR helper, e.g.:
paru -S razerfw
sudo usermod -aG razerfw "$USER"   # then log out and back in
```

On other distros, reading a device version needs read-write access to its
hidraw node (HID feature reports require `O_RDWR` even for reads). Either run
under `sudo`, or install the shipped udev rule from the repo:

```bash
sudo groupadd -f razerfw && sudo usermod -aG razerfw "$USER"
sudo curl -sSf -o /etc/udev/rules.d/99-razerfw.rules \
  https://raw.githubusercontent.com/rashidmya/razerfw-updater/master/packaging/udev/99-razerfw.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
# log out and back in for the group change to take effect
```

Without the rule, keyboards are the awkward case: they get no uaccess ACL on
most distros, so their hidraw nodes are root-only and even a read needs `sudo`.
Flashing needs root in any case — the machine-wide lock lives in `/run/lock`.

⚠ Know what that group grants. The rule matches *every* hidraw node of any
Razer device (`KERNEL=="hidraw*", ATTRS{idVendor}=="1532"`), not just the
vendor control interface — so on a Razer keyboard it also covers the interface
that carries your keystrokes, and any member of the `razerfw` group can read
them. Joining that group is therefore a real trust decision: put yourself in it
and nobody else, and if you would rather not, use `sudo` for every razerfw
command instead and skip the rule entirely.

## Checking firmware

```bash
razerfw check
```

```
DEVICE                       USB ID     CURRENT  LATEST   STATUS
---------------------------  ---------  -------  -------  -----------------
Razer Razer Ornata V3 X      1532:02a2  2.1      2.01.00  up-to-date
Razer Inc BlackShark V3 Pro  1532:0577  1.0      -        no firmware known
```

`check` is strictly read-only and makes no network requests — the device index
ships with the package. Exit codes: `0` every device current (or none has known
firmware) · `1` something outdated · `2` no devices found · `3` error · `4` a
device is unreadable or stranded in bootloader mode.

If OpenRazer is installed, `check` reads through it first (D-Bus, then sysfs)
and falls back to talking to the device directly. It works fine without it.
Versions read through OpenRazer carry only two components (`2.1`), where a
direct read of the same field gives all three (`2.01.00`); razerfw compares
them zero-padded, so those two are equal and the row above really is current.

## Flashing

**Read this section before flashing anything.**

`razerfw update` is a dry run by default: it reads the running version off the
device, downloads Razer's official updater, verifies it against a pinned
sha256, extracts and verifies the firmware image, and tells you what it *would*
do. Nothing is written to the device.

```bash
sudo "$(command -v razerfw)" update 1532:02a2                   # dry run — always do this first
sudo "$(command -v razerfw)" update 1532:02a2 --confirm-flash
```

A real flash stops the OpenRazer daemon, puts the device in bootloader mode,
erases, programs, verifies, reboots the device, and confirms the new version.
A per-run record is written under `~/.cache/razerfw/` — keep it; it is what a
bug report needs.

### Saying which device

`update`, `recover`, `extract` and `roundtrip` all take the same optional
selector. The rule is strict: **with two or more Razer devices connected, a
selector is required** — even when only one of them could possibly be the
target. These commands can write to hardware, so razerfw would rather refuse
than guess. With exactly one device connected you can leave it off.

A selector is a USB ID (`1532:02a2`), a hidraw node (`/dev/hidraw9`) or a usbfs
node (`/dev/bus/usb/001/013`); it must match exactly one connected device. The
usbfs form is the one to reach for when a device is stranded in bootloader
mode, since it then has no hidraw node and several Razer models share the same
bootloader PID. `razerfw check` prints the USB IDs, and any refusal lists every
device it saw.

### Gates that can refuse a flash

Beyond the trust tier below, `update` refuses to write when the device reports
a battery level under 50% (read from OpenRazer's `charge_level`; skipped when
no level is available, as on wired hardware), and when the index says the
family must be flashed over its USB cable (`flash_usb_id`) but the device is
currently enumerated on its wireless PID. The BlackShark V3 Pro is the live
example: connected on the 2.4 GHz dongle as `1532:0577`, it is told to connect
the cable and come back as `1532:0576`.

### The safety model

Every indexed device carries a trust tier:

| tier | meaning | default |
|---|---|---|
| `maintainer-verified` | a maintainer flashed this exact USB ID successfully | flashable |
| `community-tested` | a user reported a successful flash | flashable |
| `untested` | no accepted flash report | **refused** |

`--allow-untested` overrides the refusal. Understand what it signs you up for:
the flash protocol was reverse-engineered from Razer's Windows updater, and on
an untested device **you may be the first person to try it**. A failed flash may
leave the device in bootloader mode; `razerfw recover` exists and has been
proven on a healthy bootloader, but **recovery from a genuinely failed flash
has never been exercised** — nothing has ever failed mid-write. A bricked
device is a real possibility.

Independent structural gates (no flag relaxes these): firmware images are
sha256-verified against the index before any device is touched; `update`
refuses any device family whose bootloader-entry path razerfw has not reversed,
whatever its tier; and `--confirm-flash` is required for any write.

### Getting your device trusted

Flashed your device successfully with `--allow-untested`? Open a
[successful-flash report](https://github.com/rashidmya/razerfw-updater/issues/new?template=flash-report.yml).
The form asks for the USB ID, versions before and after, your distro and
kernel, how the device was connected, the exact command, the flash record from
`~/.cache/razerfw/`, and — the part that actually matters — confirmation that
the device still works normally after a reboot or power cycle. That is the
evidence for promoting the device to `community-tested`, which unlocks flashing
it by default for everyone.

## Contributing a device

Plug it in and run `razerfw contribute` — it verifies your device against your
own hardware, by reading its firmware version with the driver and transaction id
you name, and emits a ready-to-PR index entry. With `--updater-url` it also pins
Razer's updater by sha256, writes an inventory report, and can draft the
firmware image entries automatically. See
[CONTRIBUTING.md](https://github.com/rashidmya/razerfw-updater/blob/master/CONTRIBUTING.md)
for the full guide, including what your
contribution enables and what still needs maintainer work — an index entry buys
`check` coverage for everyone, while flashing additionally needs a reversed flash
protocol for that device family, currently available for Ornata and the wired Basilisk.

Leave `trust: untested` — tiers are only raised with flash evidence. A device
that presents separate wireless/USB PIDs gets one entry per PID (see the
BlackShark V3 Pro). **Never commit firmware blobs** — images are downloaded from
Razer and rebuilt locally at runtime, and are never redistributed.

To build and test a checkout (no hardware needed — the whole suite runs against
fakes):

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e . pytest
pytest
```

A green run does not mean everything ran. `tests/fetch/test_shipped_index_hashes.py`
rebuilds every indexed firmware image and checks it against the index hashes —
the project's only oracle — and it *skips* unless the vendor updaters are
already unpacked under `~/.cache/razerfw/` (the exact directories are listed at
the top of that file). Nothing in it is committed, per the no-blobs rule above.

## Troubleshooting

- `unreadable` rows → device access; see Install for the udev rule, or `sudo`.
- `RAZERFW_DEBUG=1` prints a full traceback instead of a one-line error.
- A device stuck showing a `1532:110e`-style bootloader ID → `razerfw check`
  will flag it and print the exact `recover` command.

## Design

Full design:
[`docs/superpowers/specs/2026-07-24-razer-firmware-updater-design.md`](https://github.com/rashidmya/razerfw-updater/blob/master/docs/superpowers/specs/2026-07-24-razer-firmware-updater-design.md).
Empirical per-device findings:
[`docs/hardware-notes.md`](https://github.com/rashidmya/razerfw-updater/blob/master/docs/hardware-notes.md).

## License

Copyright (C) 2026 rashidmya

This program is free software; you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation; either version 2 of the License, or (at your option) any later
version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

The full text of version 2 is in
[`LICENSE`](https://github.com/rashidmya/razerfw-updater/blob/master/LICENSE).
