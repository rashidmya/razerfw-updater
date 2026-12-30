# Contributing to razerfw

The most valuable contribution is a device the index does not know. This page
explains what a contribution enables — honestly — and exactly how to make one.

## The path from "indexed" to "updatable"

An index entry and a working `update` are separated by two gaps, and they close
differently depending on your device:

1. **The bytes** (blob entries): which image inside Razer's updater belongs to
   your device. For the one updater family razerfw fully understands
   (`--draft-blobs` below), this is derived automatically from the updater's own
   metadata. For anything else it is reverse-engineering work — your
   contribution's *inventory report* is the head start for whoever does it, and
   they don't need to own your device.
2. **The protocol** (family flash support): how razerfw talks to your device
   during a flash. This is per-family, not per-device, with the following coverage.

   | index `driver` | typical hardware | flash path |
   |---|---|---|
   | `ornata` | `razerkbd`-family keyboards | implemented; wire-proven on **one** device |
   | `standard` | mice and mouse receivers | **none** |
   | `basilisk` | Basilisk V3 Pro wired (00aa) | experimental HID DFU |
   | `mouse87` | HyperPolling Wireless Dongle | **none** |
   | `kraken` | Airoha headsets | **none** |

   That table is not a trust tier — it is what the code can do at all. Both
   write commands, `update` and `recover`, refuse any family whose driver has
   not overridden `enter_bootloader`, whatever the entry's trust says
   (`supports_bootloader_entry` in `src/razerfw/drivers/registry.py`), as implemented by `OrnataDriver` and inherited by `BasiliskDriver`. On a `standard` or `kraken` device you get
   *"razerfw has no flash protocol for the ... device family"* and no flag
   relaxes it — which also means razerfw has no way to *rescue* a device of
   those families if something else strands it in a bootloader. The
   mouse-receiver protocol has been statically reverse-engineered
   (`docs/re/razer-mouse-flash-protocol.md`) but never validated against a USB
   capture and never written into a driver; the Airoha headset protocol has not
   been reversed at all. No contribution closes this gap — it takes a maintainer
   decision and hardware testing.

   Even inside `ornata`, "implemented" is not "proven for you": the one
   wire-proven flash is the Ornata V3 X (`1532:02a2`), on 2026-08-08. A
   different keyboard reaches the code, and is still someone's first flash.

Once both gaps are closed, *you* (the device owner) flash first, with
`--allow-untested` — it is your hardware and your call — and file a
[successful flash report]. That report is the evidence that promotes the entry
from `untested` to `community-tested`, which is the tier that lets everyone else
flash without the flag.

So for a keyboard, the funnel is short: contribute with `--draft-blobs` → review
→ you flash → everyone benefits. For a mouse or a headset your contribution
still gives every user `check` coverage (including outdated-firmware detection)
and gives the RE effort everything it needs to proceed without your hardware —
which is the whole point of the inventory report.

## Contributing your device

You need: the device plugged in, device access (the udev rule under the README's
`Install` section, or just run under `sudo` — `contribute` opens the hidraw node
read-write, like every other direct read), and two facts about your device's
family.

- **`--driver`** — the family driver, one of `basilisk`, `standard`, `mouse87`, `ornata`, `kraken`
  (`src/razerfw/drivers/registry.py`). `standard` for mice and anything else
  speaking Razer's standard 90-byte report; `kraken` for headsets, which speak
  a different report entirely; `ornata` for keyboards.

  **The driver choice changes what `check` reports, so it is not a free
  pick.** `ornata` subclasses `standard` but overrides the version read to use
  `GetFWVersion 0x87` instead of `0x81`, which returns three version bytes
  rather than two. The same keyboard reads `2.01.00` under `ornata` and `2.0`
  under `standard` — and an index holding a three-part version would then call
  an up-to-date keyboard outdated, forever. For a keyboard, `ornata` is the
  right answer.

  Use `basilisk` for 1532:00aa (0x1f) and `mouse87` for
  1532:00b3 (0xff). Both require direct hidraw access for all three version
  bytes. On 00b3, 0x1f queries the paired mouse.

  If
  `--driver ornata` fails the verification read on your keyboard but
  `--driver standard` succeeds, **do not just take the one that worked** —
  that is exactly the difference above, and it deserves an issue rather than a
  quiet downgrade. Say what both attempts did; a two-part version from a
  keyboard is a finding, not a contribution defect.
- **`--transaction-id`** — the transaction id of the **version read**, and
  nothing else. (The flash path uses `0x00` regardless; the two are different
  protocol parameters that share a name.) Where to get it:
  - **Keyboards: `0xff`.** OpenRazer's `razerkbd_driver.c` hardcodes it in
    `razer_attr_read_firmware_version` with no switch on the PID, so it is a
    family constant rather than a per-model lookup — see the Ornata V3 X entry's
    notes in `devices.yaml`.
  - **Mice: look it up.** Find your device's case in
    `razermouse_driver.c`'s version-read function. The one indexed mouse
    receiver uses `0x1f`.
  - **Headsets: it is ignored, so pass `0xff`.** `KrakenDriver` reads the
    version with OpenRazer's `razer_kraken_request_report` (an output report to
    EEPROM `0x0030`, then an input report) — a protocol with no transaction-id
    field at all. The flag is required by the CLI and the value is emitted into
    the entry, where it is inert; say so in your PR and a reviewer can drop the
    line to match the shipped headset entries.

Then:

```bash
sudo "$(command -v razerfw)" contribute --device 1532:XXXX \
    --driver standard --transaction-id 0x1f
```

The tool reads the firmware version off your device using exactly the driver and
transaction id you supplied — that read *is* the verification, and it is the only
thing razerfw sends. Nothing is written to the device, ever. If the read fails,
razerfw distinguishes the two causes: a device-node problem (a forgotten `sudo`)
says so and tells you your flags are untested rather than wrong; a device that
opened fine and did not answer means the driver or the transaction id is wrong.
Do not guess flags until one works without understanding why — ask in an issue
instead.

`contribute` will also refuse, on purpose, if the device is already indexed, if
it is sitting in a bootloader PID (run `razerfw check`, which prints the recovery
command), or if it exposes no hidraw node to read from.

### Pinning the updater (strongly encouraged)

Find your device's firmware updater on Razer's support site and add:

```bash
sudo "$(command -v razerfw)" contribute --device 1532:XXXX \
    --driver standard --transaction-id 0x1f \
    --updater-url "https://dl.razerzone.com/.../YourDevice_FirmwareUpdater.exe" \
    --draft-blobs
```

Point `--updater-url` at the installer `.exe` itself, not at a product or
download landing page — a landing page downloads successfully and then is not an
archive. Unpacking needs **7-Zip** on `PATH` as `7z` (see the README's Install
section).

This downloads the updater, pins its sha256, writes an inventory report
(`~/.cache/razerfw/contribute-*.md`, which also contains the emitted entry) and
— when the updater's own metadata makes it deterministic — drafts the blob
entries. If drafting is refused you'll see the exact reason; the entry is still
emitted with `blobs: []` and is still valuable. `--draft-blobs` is opt-in and
needs `--updater-url`; without either you get the recognition-tier entry, which
is a complete, useful contribution on its own.

If razerfw cannot read a release version out of the updater's metadata it says
so and emits nothing; pass `--updater-version` with the version from Razer's
download page in that case.

**About drafted blobs.** Every drafted blob comes out with `role: device` — a
deliberate placeholder, and razerfw says so in three places (`contribute
--help`, the run's own output, and the emitted entry's `notes`, so the warning
survives into `devices.yaml`). It is not a bug and not a failed lookup: `role`
is human semantics ("keyboard", "dongle", "headset_master"), the vendor metadata
does not encode it, so the drafter states the one thing it knows and leaves the
naming to review. A human replaces it during review with what the image actually
is.

### Opening the PR

razerfw's index ships inside the package, so a `pipx install` has no checkout to
edit. Get one:

```bash
# fork https://github.com/rashidmya/razerfw-updater on GitHub first, then:
git clone https://github.com/<you>/razerfw-updater.git
cd razerfw-updater
git checkout -b add-1532-XXXX
python -m venv .venv && . .venv/bin/activate
pip install -e . pytest
```

You do **not** need to re-run `contribute` from the checkout — the entry you
already have was produced against your hardware and is the same either way.
Then:

1. Paste the emitted entry into `src/razerfw/index/devices.yaml`, as a new item
   under `devices:` (the emitter already indents it to fit). Keep the file
   ordered as you found it and change no other entry.
2. Verify the entry and include the output in the PR:

   ```bash
   razerfw index verify --network --changed-since origin/master
   ```

   That re-downloads your pinned updater, re-checks its sha256, and rebuilds
   every blob you drafted to compare against the hash in your entry — which is
   the same command, on the same entries, that CI will run. `--changed-since`
   is worth using: bare `index verify --network` re-downloads *every* pinned
   updater in the index, several hundred megabytes to re-prove entries your PR
   did not touch. Run `pytest` too.
3. Attach the inventory report if one was written.
4. Leave `trust: untested` exactly as emitted — trust tiers are only ever raised
   with flash evidence, never in the contributing PR.
5. Never commit firmware blobs or updater binaries. The index carries URLs and
   hashes; the bytes stay on Razer's CDN and in local caches. Nothing under
   `~/.cache/razerfw/` belongs in the repo.
6. Rename any drafted `role: device` to what the image is, or say in the PR that
   you don't know and let a reviewer decide.

CI will re-download your pinned updater and re-check every hash
(`.github/workflows/verify-index.yml`, which runs the same
`index verify --network` against the entries your PR changed). A maintainer
reviews drafted blobs as what they are: write authorizations.

## Other contributions

- **Flashed a device successfully?** File a [successful flash report] — that is
  the only thing that raises a trust tier.
- **Something wrong with an existing entry, or a device razerfw cannot read at
  all?** Open an issue rather than a PR; a wrong index entry is worse than a
  missing one.
- **Code?** The whole suite runs against fakes with no hardware attached
  (`pytest`). Read
  [`CLAUDE.md`](https://github.com/rashidmya/razerfw-updater/blob/master/CLAUDE.md)
  in the repository first — it carries the project's non-negotiable
  constraints, and the one that governs most contributions is that the index is
  the write-authorization list.

[successful flash report]: https://github.com/rashidmya/razerfw-updater/issues/new?template=flash-report.yml
