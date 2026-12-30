"""`update`: put a device into its bootloader, then flash it.

Phase 3b stage 2. The design claim this module has to keep honest is the spec's:
**`update` is `recover` with `enter_bootloader()` and a re-enumeration wait in
front, and that is the whole difference.** So it really does delegate: once the
device has re-enumerated in bootloader mode, `run_recover` drives the erase,
program, verify and exit. One write sequence, one checksum, one identity check,
exercised by both commands.

Everything before that delegation is refusal. In order:

1. the device must not already be in bootloader mode -- that is `recover`'s job,
   and entering the bootloader from the bootloader is undefined (invariant 6);
2. its control interface must have been identified, not guessed (invariant 3);
3. razerfw must have a reversed flash protocol for the family at all;
4. the preflight gates must pass (battery, trust, USB cable);
5. the running version must be read **directly**, never through OpenRazer, and
   must actually be older than the index's (invariant 5);
6. the image must be downloaded and sha256-verified **before** entry (invariant
   4) -- not because entry writes it, but because a device that refuses to leave
   its bootloader turns the next five minutes into a real flash, and that is not
   the moment to discover the download is broken.

⚠ **This has been run against a device exactly once**: the Ornata V3 X on
2026-08-08, under an explicit maintainer decision (D3), and it succeeded
(`docs/ornata-d3-runbook.md`, `docs/hardware-notes.md` "The first flash").
That is one device. **CLAUDE.md constraint 7 stands unchanged for every other
one** -- the bootloader-entry command has never been sent to the DeathAdder
receiver (`1532:009c`) or the BlackShark, where the margin is thinner than the
Ornata's, and it may not be without a fresh maintainer decision.
`--confirm-flash` is a gate against accident, not a substitute for that.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from razerfw.core.bootloader import wait_for_bootloader
from razerfw.core.device import DetectedDevice
from razerfw.core.lock import process_lock
from razerfw.core.payload import PayloadError, fetch_verified_image, select_usb_blob
from razerfw.core.preflight import gather_blocks
from razerfw.core.recover import run_recover
from razerfw.core.version import Version
from razerfw.drivers.base import DriverError
from razerfw.drivers.registry import UnknownDriverError, supports_bootloader_entry
from razerfw.fetch.download import DEFAULT_CACHE, download_firmware
from razerfw.fetch.extract import extract_firmware
from razerfw.index.resolver import is_bootloader_id, resolve_bootloader
from razerfw.index.schema import Index, IndexEntry
from razerfw.openrazer.daemon import start_daemon, stop_daemon
from razerfw.transport.base import TransportError


class UpdateError(Exception):
    """Raised when an update cannot proceed. Nothing has been written."""


@dataclass(frozen=True)
class UpdateResult:
    device: DetectedDevice
    entry: IndexEntry
    current: Version | None
    latest: Version | None
    flashed: bool
    message: str
    blocks: list[str] = field(default_factory=list)
    #: `None` until a confirmed run opens a `Recorder` -- mirrors
    #: `RecoverResult.record_path`. `update` delegates the actual write to
    #: `recover` (see the module docstring), so this is just that inner
    #: result's `record_path` carried through -- without it, `update` (the
    #: natural entry point for a first real flash, since the device starts in
    #: application mode) would never tell the operator where the observations
    #: went, even on success.
    record_path: Path | None = None


def _enter_bootloader(device: DetectedDevice, entry: IndexEntry) -> None:
    """Open the control interface, send the entry command, close it.

    Deliberately a *function*, not a driver handed around: the node this opens
    stops existing seconds later when the device re-enumerates, and the
    bootloader-side driver is opened fresh by `recover` against the new node.
    Holding one open across the transition would be holding a stale fd over the
    riskiest ten seconds in the program.

    It takes no mode argument and passes none. See `_BOOTLOADER_MODE` in
    `drivers/ornata.py`.
    """
    from razerfw.core.access import open_driver

    driver = open_driver(device, entry)
    try:
        driver.enter_bootloader()
    finally:
        driver.transport.close()


def run_update(
    index: Index,
    device: DetectedDevice,
    entry: IndexEntry,
    *,
    allow_untested: bool,
    confirm: bool,
    battery_percent: int | None = None,
    cache_dir: Path = DEFAULT_CACHE,
    detect: Callable[[], list[DetectedDevice]] | None = None,
    read_version: Callable[[DetectedDevice, IndexEntry], Version] | None = None,
    enter: Callable[[DetectedDevice, IndexEntry], None] = _enter_bootloader,
    wait_bootloader=wait_for_bootloader,
    recover=run_recover,
    download=download_firmware,
    extract=extract_firmware,
    stop=stop_daemon,
    start=start_daemon,
    lock=process_lock,
    progress: Callable[[int, int], None] | None = None,
) -> UpdateResult:
    """Flash `device`. With `confirm=False` nothing is written and no mode is entered.

    A dry run is the default and it is worth something: it runs every gate,
    reads the version off the device, downloads and checksums the image, and
    stops at the last instruction before the irreversible one.
    """
    with lock():
        return _update_locked(
            index, device, entry,
            allow_untested=allow_untested, confirm=confirm,
            battery_percent=battery_percent, cache_dir=cache_dir, detect=detect,
            read_version=read_version, enter=enter,
            wait_bootloader=wait_bootloader, recover=recover,
            download=download, extract=extract, stop=stop, start=start,
            progress=progress,
        )


def _update_locked(
    index: Index,
    device: DetectedDevice,
    entry: IndexEntry,
    *,
    allow_untested: bool,
    confirm: bool,
    battery_percent: int | None,
    cache_dir: Path,
    detect,
    read_version,
    enter,
    wait_bootloader,
    recover,
    download,
    extract,
    stop,
    start,
    progress,
) -> UpdateResult:
    """The body of `run_update`, with the lock already held."""
    if read_version is None:
        # Imported here rather than at module scope only to keep the import
        # graph acyclic; `session` is the read pipeline and knows about drivers.
        from razerfw.core.session import read_version_over_hidraw

        read_version = read_version_over_hidraw

    if detect is None:  # pragma: no cover - the real detector needs a bus
        from razerfw.core.detect import detect_devices

        detect = detect_devices

    # 1. Invariant 6. Entering the bootloader from the bootloader is undefined,
    #    and the device cannot answer the version query this path depends on.
    if is_bootloader_id(device.usb_id) or resolve_bootloader(index, device) is not None:
        raise UpdateError(
            f"{device.usb_id}: this device is already in bootloader mode. "
            "`update` cannot enter a bootloader from a bootloader -- try "
            f"`razerfw recover {device.usb_id}` instead, which re-drives a "
            "flash from there for families whose flash protocol razerfw has "
            "reversed, and refuses without writing for the rest."
        )

    # 2. Invariant 3. A guessed interface is never a write target.
    if not device.control_verified:
        raise UpdateError(
            f"{device.usb_id}: the control interface was guessed, not identified "
            "from its report descriptor; refusing to write to it"
        )

    # 3. No reversed protocol, no flash. This is what keeps `update` off the
    #    BlackShark and the DeathAdder without an index flag deciding safety.
    if not supports_bootloader_entry(entry.driver):
        raise UpdateError(
            f"{entry.usb_id}: razerfw has no flash protocol for the {entry.driver!r} "
            "device family -- only the version read is implemented. Flashing this "
            "device would mean guessing at its bootloader."
        )

    # 4. The protocol-independent gates: battery, trust, USB cable.
    blocks = gather_blocks(entry, device, battery_percent, allow_untested)
    if blocks:
        return UpdateResult(
            device, entry, None, None, flashed=False,
            message="preflight gates blocked the update", blocks=blocks,
        )

    release = entry.latest
    if release is None:
        raise UpdateError(f"{entry.usb_id}: the index lists no firmware for this device")

    # 5. Invariant 5. The direct read, never the cascade: on this family D-Bus
    #    and sysfs both return a bogus v0.0 about 30% of the time and *succeed*
    #    doing it, so gating on them means reflashing an already-current device
    #    one run in three. See read_version_layered's warning.
    try:
        current = read_version(device, entry)
    except (DriverError, TransportError, UnknownDriverError) as exc:
        raise UpdateError(
            f"{entry.usb_id}: could not read the running firmware version directly "
            f"({exc}); refusing to flash a device whose current version is unknown. "
            "The direct read needs write access to the hidraw node -- try sudo."
        ) from exc

    if not current < release.version:
        return UpdateResult(
            device, entry, current, release.version, flashed=False,
            message=(
                f"{entry.name} is already on {current} (index has "
                f"{release.version}); nothing to flash."
            ),
        )

    # 6. Invariant 4. Both of these happen before the irreversible command, on
    #    purpose -- see the module docstring.
    try:
        blob = select_usb_blob(entry, release.blobs)
        image = fetch_verified_image(
            entry, release, blob, cache_dir, download=download, extract=extract
        )
    except PayloadError as exc:
        raise UpdateError(str(exc)) from exc

    if not confirm:
        return UpdateResult(
            device, entry, current, release.version, flashed=False,
            message=(
                f"dry run: would enter the bootloader and write {len(image)} bytes "
                f"to {entry.usb_id} at {blob.start_address:#010x}, taking it from "
                f"{current} to {release.version}. Re-run with --confirm-flash to write."
            ),
        )

    # The daemon is stopped for the whole transition, not just the write: a poll
    # landing on the entry command is as bad as one landing mid-flash, and the
    # restart is in a `finally` so a crash can never leave a machine with
    # OpenRazer down (invariant 7).
    if entry.driver == "basilisk":
        if device.usb_id != entry.usb_id or any(is_bootloader_id(d.usb_id) for d in detect()):
            raise UpdateError("expected the wired Basilisk and no existing bootloader")
    stopped_daemon = stop()
    restart_warning = ""
    try:
        enter(device, entry)
        bootloader = wait_bootloader(
            detect=detect, expected_usb_id=entry.bootloader_usb_id
        )
        # From here it is exactly `recover`, which re-finds the device, asks it
        # which application PID it is, re-verifies the image against the index
        # and drives erase -> program -> verify -> exit. The daemon callbacks
        # and the lock are neutered because this function already owns both --
        # and flock does not nest: a second acquire on a fresh descriptor from
        # this same process would fail exactly as another process's would.
        node = getattr(bootloader.usbfs, "node", None)
        result = recover(
            expected_usb_id=entry.usb_id,
            index=index,
            allow_untested=allow_untested,
            confirm=True,
            # Without this, a second connected Razer device makes the inner
            # `select_device` refuse -- AFTER the irreversible entry command
            # has already fired. The node path is preferred because a second
            # stranded device would share the generic bootloader usb id.
            selector=str(node) if node is not None else bootloader.usb_id,
            cache_dir=cache_dir,
            detect=detect,
            download=download,
            extract=extract,
            stop=lambda: None,
            start=lambda: None,
            lock=contextlib.nullcontext,
            progress=progress,
            # `read_version` was resolved to a real reader above (never left
            # `None`) for the *pre*-flash gate at step 5, but until this fix it
            # stopped there: `recover` defaults its own `read_version` to
            # `None`, meaning "skip the post-flash confirmation", so the
            # feature added for exactly this moment never fired on `update`.
            # Passing the same reader through means the post-flash read uses
            # the identical direct-hidraw-not-OpenRazer reader invariant 5
            # already requires, rather than a second, undeclared default.
            read_version=read_version,
        )
    finally:
        # Restart only what was stopped. A restart failure must never
        # propagate from here: after a successful flash it would misreport
        # the flash as failed, which invites a destructive retry.
        if stopped_daemon:
            try:
                start()
            except Exception as exc:  # noqa: BLE001 - report, never mask the flash outcome
                restart_warning = (
                    f" WARNING: could not restart openrazer-daemon: {exc}."
                )

    return UpdateResult(
        device, entry, current, release.version, flashed=result.flashed,
        message=(
            f"entered the bootloader as {bootloader.usb_id}; {result.message}. "
            f"{entry.name} should now be on {release.version}.{restart_warning}"
        ),
        record_path=result.record_path,
    )
