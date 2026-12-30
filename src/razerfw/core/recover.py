"""Re-drive a device that is already in bootloader mode.

This is the *recovery* half of phase 3b, and it deliberately ships before the
flasher. It never puts a device into bootloader mode -- it can only help one
that is already there, whether because a flash was interrupted or because
something else left it stranded. See
`docs/superpowers/specs/2026-08-07-razerfw-phase3b-flasher-design.md`.

Every collaborator is injected, so the whole decision sequence -- which device,
which entry, which blob, whether to write at all -- is testable without
hardware, a network, or a daemon.

⚠ **`recover` refuses any device family whose driver has no flash protocol**,
exactly as `update` does, and for the same structural reason -- see the gate in
`_recover_locked`. It cannot ask that question until `identify_bootloader` has
answered, because bootloader PIDs are shared across families. The accepted cost
is stated plainly in the refusal: a stranded `standard` or `kraken` device has
**no** recovery path through razerfw until a driver for its family exists.

⚠ **This has run against real hardware, on exactly one device.** Both of its
paths were exercised on the Ornata V3 X on 2026-08-08: through `update`'s
delegation during the first successful flash, and standalone as
`recover --allow-untested` against a bootloader another process had paused
(`docs/hardware-notes.md`, "The first flash" and "The recovery-net rehearsal").
What that does *not* cover: recovery from a genuinely failed flash. Nothing has
ever failed mid-write, so the retry machinery and the stranded-device path are
still unexercised. **CLAUDE.md constraint 7 stands unchanged for every other
device** -- nothing has been run against the DeathAdder receiver (`1532:009c`)
or the BlackShark, and nothing may be without a fresh maintainer decision.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from razerfw.core.bootloader import wait_for_flashable_device, wait_for_usb_id
from razerfw.core.device import DetectedDevice
from razerfw.core.flash import write_image
from razerfw.core.lock import process_lock
from razerfw.core.payload import PayloadError, fetch_verified_image, select_usb_blob
from razerfw.core.record import Recorder
from razerfw.core.select import SelectionError, select_device
from razerfw.core.version import Version
from razerfw.drivers.registry import supports_bootloader_entry
from razerfw.fetch.download import DEFAULT_CACHE, download_firmware
from razerfw.fetch.extract import extract_firmware
from razerfw.index.resolver import is_bootloader_id
from razerfw.index.schema import Index, IndexEntry, Trust
from razerfw.openrazer.daemon import start_daemon, stop_daemon


class RecoverError(Exception):
    """Raised when recovery cannot proceed. Nothing has been written."""


@dataclass(frozen=True)
class RecoverResult:
    device: DetectedDevice
    entry: IndexEntry
    reported_usb_id: str
    flashed: bool
    message: str
    #: `None` for a dry run, which never opens a `Recorder` -- there is nothing
    #: to point at. Set to the record's path once a confirmed run creates one,
    #: mirroring `RoundTripResult.record_path` so the CLI can tell the operator
    #: where the observations went.
    record_path: Path | None = None


def _open_driver(device: DetectedDevice, entry: IndexEntry):
    """Default driver factory. Imported lazily to keep this module hardware-free.

    Goes through `core/access.py` rather than reaching for `HidrawTransport`: a
    bootloader-mode device has no hidraw node at all, which is the whole reason
    `recover` could not reach the device it exists for.
    """
    from razerfw.core.access import open_driver

    return open_driver(device, entry)


def _verify_control_interface(device: DetectedDevice) -> DetectedDevice:
    """Default verifier. Imported lazily to keep this module hardware-free."""
    from razerfw.core.access import verify_control_interface

    return verify_control_interface(device)


def run_recover(
    index: Index,
    *,
    allow_untested: bool,
    confirm: bool,
    expected_usb_id: str | None = None,
    selector: str | None = None,
    cache_dir: Path = DEFAULT_CACHE,
    detect: Callable[[], list[DetectedDevice]] | None = None,
    open_driver: Callable[[DetectedDevice, IndexEntry], object] = _open_driver,
    verify_interface: Callable[[DetectedDevice], DetectedDevice] = _verify_control_interface,
    download=download_firmware,
    extract=extract_firmware,
    stop=stop_daemon,
    start=start_daemon,
    wait=wait_for_usb_id,
    wait_flashable=wait_for_flashable_device,
    read_version: Callable[[DetectedDevice, IndexEntry], Version] | None = None,
    record_path: Path | None = None,
    lock=process_lock,
    progress: Callable[[int, int], None] | None = None,
) -> RecoverResult:
    """Select a device, refuse it unless it is in bootloader mode, and re-flash it.

    With `confirm=False` every step runs except the write, which is what makes a
    dry run worth anything: it identifies the device, resolves the entry,
    downloads and checksums the image, and stops at the boundary.

    `read_version` defaults to `None`, meaning (except for the wired Basilisk) "skip the post-flash
    confirmation" -- a caller that wants it passes something shaped like
    `core/session.py`'s `read_version_layered`.
    """
    if detect is None:  # pragma: no cover - the real detector needs a bus
        from razerfw.core.detect import detect_devices

        detect = detect_devices

    # The lock covers the dry run too, not just the write. A dry run sends a
    # real feature report to a real device; one landing in the middle of another
    # process's DFU sequence is the same hazard we stop the OpenRazer daemon to
    # avoid. `update` passes a null lock because it already holds this one.
    with lock():
        return _recover_locked(
            index, allow_untested=allow_untested, confirm=confirm,
            selector=selector, expected_usb_id=expected_usb_id,
            cache_dir=cache_dir, detect=detect, open_driver=open_driver,
            verify_interface=verify_interface,
            download=download, extract=extract, stop=stop, start=start,
            wait=wait, wait_flashable=wait_flashable, read_version=read_version,
            record_path=record_path, progress=progress,
        )


def _recover_locked(
    index: Index,
    *,
    allow_untested: bool,
    confirm: bool,
    expected_usb_id: str | None,
    selector: str | None,
    cache_dir: Path,
    detect: Callable[[], list[DetectedDevice]],
    open_driver: Callable[[DetectedDevice, IndexEntry], object],
    verify_interface: Callable[[DetectedDevice], DetectedDevice],
    download,
    extract,
    stop,
    start,
    wait,
    wait_flashable,
    read_version: Callable[[DetectedDevice, IndexEntry], Version] | None,
    record_path: Path | None,
    progress: Callable[[int, int], None] | None,
) -> RecoverResult:
    """The body of `run_recover`, with the lock already held."""
    # Selection first, eligibility second, as two separate refusals: the
    # strict rule (2+ devices always need a selector) lives in
    # `core/select.py`, and "the chosen device must actually be in bootloader
    # mode" stays here, where the command's own contract is enforced.
    try:
        device = select_device(detect(), selector)
    except SelectionError as exc:
        raise RecoverError(str(exc)) from exc
    if not is_bootloader_id(device.usb_id):
        raise RecoverError(
            f"{device.usb_id} is not in bootloader mode; `recover` only "
            "re-drives a device that is already there and cannot put one "
            "into it"
        )
    # Settle the flag before acting on it. Detection's usbfs sweep is
    # deliberately passive -- it opens nothing -- so a bootloader-mode device
    # always arrives False, and refusing on that basis would refuse the very
    # device this command exists to rescue. `verify_control_interface` sends one
    # standard GET_DESCRIPTOR; the usbfs round-trip confirmed the bootloader
    # declares the same 90-byte control report the application does.
    device = verify_interface(device)
    if not device.control_verified:
        # `verify_interface` collapses two different outcomes into the same
        # unchanged, unverified device (see `core/access.py`'s
        # `verify_control_interface`): the descriptor was read and does not
        # declare the control report, or nothing could read the descriptor at
        # all (unreachable device, a permission problem, `TransportError`).
        # From here those are indistinguishable, and the refusal is correct
        # either way -- an unread descriptor is exactly as unverified as a bad
        # one -- so the message must not claim the descriptor was read. "An
        # unverified usbfs device means 'nobody looked', not 'it failed'."
        raise RecoverError(
            f"{device.usb_id}: could not be verified as declaring the "
            "standard 90-byte control report -- either its report descriptor "
            "does not declare one, or nothing could read the descriptor at "
            "all (a common cause worth ruling out: another process still "
            "holding the usb interface claim, EBUSY) -- so this is not a "
            "confirmed control interface; refusing to write to it either way"
        )

    driver = open_driver(device, _bootloader_entry_stub(index))
    reported_pid = driver.identify_bootloader()
    reported_usb_id = f"{device.vendor_id:04x}:{reported_pid:04x}"

    if expected_usb_id is not None and reported_usb_id != expected_usb_id:
        raise RecoverError(f"expected {expected_usb_id}, bootloader reported {reported_usb_id}")
    if reported_usb_id == "1532:00aa" and device.usb_id != "1532:110e":
        raise RecoverError("unexpected Basilisk bootloader USB ID")

    if reported_usb_id == "1532:00aa" and confirm and expected_usb_id is None:
        raise RecoverError("wired Basilisk recovery requires --expect-device 1532:00aa")

    entry = next((e for e in index.devices if e.usb_id == reported_usb_id), None)
    if entry is None:
        raise RecoverError(
            f"the bootloader reports application id {reported_usb_id}, which is "
            "not in the index; refusing to write firmware we cannot identify"
        )
    # The family gate, before the trust gate and before any write -- and it
    # has to be *here*, not up with the other refusals, because until
    # `identify_bootloader` answered we did not know which device this is: the
    # Ornata and the DeathAdder receiver share bootloader PID 1532:110e, so the
    # PID on the bus cannot tell them apart (`_recover_selector`'s docstring in
    # cli/main.py says the same thing about selecting one).
    #
    # Without this, `recover` was the hole in a rule `update` enforces:
    # `_bootloader_entry_stub` hands `open_driver` the *ornata* entry to solve
    # the chicken-and-egg above, and nothing afterwards checked that the
    # device the bootloader named actually belongs to that family. A stranded
    # DeathAdder receiver (driver `standard`, no `enter_bootloader`, no
    # reversed flash protocol) therefore got a full erase-and-rewrite driven
    # by the Ornata's DFU commands -- precisely the "guessing at its
    # bootloader" that `update`'s own refusal promises razerfw will not do.
    # And it was a *guided* path: `check` prints the `recover` command for any
    # device it finds stranded.
    #
    # Gate on the family, never on the shape of the release: `kraken` happened
    # to be saved by `select_usb_blob`'s multi-blob refusal, which is an
    # accident of the BlackShark's three images and not a rule.
    if not supports_bootloader_entry(entry.driver):
        raise RecoverError(
            f"{entry.usb_id}: razerfw has no flash protocol for the "
            f"{entry.driver!r} device family, so it cannot drive this "
            "bootloader -- the only way to write would be to guess at it with "
            "another family's protocol, which is how a stranded device "
            "becomes a dead one. Nothing has been written and no flag "
            "changes this.\n"
            "You have not done anything wrong and there is nothing to retry: "
            "razerfw has no recovery path for this device until a driver for "
            "its family exists. The device is still in bootloader mode and is "
            "not damaged. Razer's own Windows firmware updater is the "
            "remaining route. Please open an issue with the output of "
            "`razerfw check` -- a stranded device of an unsupported family is "
            "exactly the evidence that this work needs doing."
        )
    if entry.trust is Trust.UNTESTED and not allow_untested:
        raise RecoverError(
            f"{entry.usb_id}: index entry is 'untested'; re-run with "
            "--allow-untested to proceed"
        )

    release = entry.latest
    if release is None:
        raise RecoverError(f"{entry.usb_id}: the index lists no firmware for this device")
    # Blob selection and the constraint-3 checksum live in `core/payload.py` so
    # that `update` cannot drift from them; the wrapper only restates the
    # failure as a `RecoverError` for the CLI.
    try:
        blob = select_usb_blob(entry, release.blobs)
        image = fetch_verified_image(
            entry, release, blob, cache_dir, download=download, extract=extract
        )
    except PayloadError as exc:
        raise RecoverError(str(exc)) from exc

    if not confirm:
        return RecoverResult(
            device, entry, reported_usb_id, flashed=False,
            message=(
                f"dry run: would write {len(image)} bytes to {entry.usb_id} at "
                f"{blob.start_address:#010x}. Re-run with --confirm-flash to write."
            ),
        )

    # Timestamped so a second run cannot overwrite the first, and opened before
    # the erase so a flash that dies at the point of no return still leaves the
    # operator everything known up to it -- exactly `roundtrip`'s reasoning,
    # applied to the longer and more dangerous operation.
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    record = Recorder(record_path or cache_dir / f"flash-{stamp}.md")
    record.note(f"target {entry.usb_id} on {device.hidraw_path or device.usbfs}")
    record.note(f"image {len(image)} bytes, sha256 {blob.sha256.lower()}, verified on disk")

    stopped_daemon = stop()
    restart_warning = ""
    try:
        try:
            write_image(driver, image, blob.start_address, progress=progress, observe=record.note)
        except Exception as exc:  # noqa: BLE001 - record the failure, then let it propagate unchanged
            # Without this, a flash that dies mid-write leaves a record that
            # just stops after the last successful observation -- silent on
            # the one run where the record matters most. The exception's type
            # and message are not altered or swallowed; it only gains a
            # `record_path` attribute so a caller (the CLI) that has to report
            # this failure to the operator can still say where the
            # observations went, even though no `RecoverResult` is ever
            # returned on this path.
            record.note(
                f"FAILED: {exc}. The device has been left in bootloader mode "
                "deliberately -- it was not told to start a half-written "
                f"image. Re-run `razerfw recover {device.usb_id}` to drive "
                "it again."
            )
            exc.record_path = record.path
            raise
    finally:
        # Restart only what was stopped, including on failure: a machine left
        # with OpenRazer stopped is a bad outcome, and the flash is over either
        # way by this point. A restart *failure* must never propagate from
        # here -- after a successful flash it would misreport the flash as
        # failed, which invites a destructive retry.
        if stopped_daemon:
            try:
                start()
            except Exception as exc:  # noqa: BLE001 - report, never mask the flash outcome
                restart_warning = (
                    f"; WARNING: could not restart openrazer-daemon: {exc}"
                )

    returned = wait(entry.usb_id, detect=detect)
    record.note(f"returned as {returned.usb_id}")

    version_note = ""
    if entry.driver == "basilisk" and read_version is None:
        from razerfw.core.session import read_version_over_hidraw

        read_version = read_version_over_hidraw
    if read_version is not None:
        try:
            # wait_for_flashable_device's postcondition (a verified control
            # interface, over a hidraw node) only holds if `detect` ran with
            # enough privilege to read sysfs `report_descriptor` -- without
            # it, `control_verified` stays False forever and this call times
            # out against a device that is, in fact, working fine.
            flashable = wait_flashable(entry.usb_id, detect=detect)
            version = read_version(flashable, entry)
            record.note(f"version after flash: {version}")
            if entry.driver == "basilisk" and version != release.version:
                raise RecoverError(f"read {version}, expected {release.version}")
            if version != release.version:
                version_note = (
                    f"; WARNING: unexpected version after a clean flash: read "
                    f"{version}, expected {release.version}. Every chunk "
                    "programmed and verified, so this is a puzzle rather than a "
                    "brick -- do NOT retry the flash on the strength of it"
                )
        except Exception as exc:  # noqa: BLE001 - a failed confirmation is not a failed flash
            record.note(f"version after flash could not be read: {exc}")
            if entry.driver == "basilisk":
                raise RecoverError(
                    f"Image verified but firmware version unconfirmed ({exc}). "
                    "Check the wired mouse before retrying."
                ) from exc

    return RecoverResult(
        device, entry, reported_usb_id, flashed=True,
        message=(
            f"wrote {len(image)} bytes; device returned as {returned.usb_id}"
            f"{restart_warning}{version_note}"
        ),
        record_path=record.path,
    )


def _bootloader_entry_stub(index: Index) -> IndexEntry:
    """The entry used only to open a driver before we know which device this is.

    A bootloader-mode device cannot tell us its identity until we have already
    opened it and asked, so this is a genuine chicken-and-egg. Any entry naming a
    driver that speaks the DFU commands will do for the open; the real entry is
    resolved from the identify reply immediately afterwards and everything that
    matters keys off that. Deliberately not the *first* entry in the index --
    that would silently depend on file ordering.
    """
    for entry in index.devices:
        if entry.driver in {"ornata", "basilisk"}:
            return entry
    raise RecoverError(
        "the index contains no entry using a driver that speaks the bootloader "
        "protocol, so there is no way to open a bootloader-mode device"
    )
