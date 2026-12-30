"""Orchestrate the read-only check pipeline: detect -> resolve -> read version."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from razerfw.core.device import DetectedDevice
from razerfw.core.version import Version
from razerfw.drivers.base import DriverError
from razerfw.drivers.registry import UnknownDriverError, driver_for
from razerfw.fetch.download import DEFAULT_CACHE, download_firmware
from razerfw.fetch.extract import extract_firmware
from razerfw.index.resolver import is_bootloader_id, resolve, resolve_bootloader
from razerfw.index.schema import Blob, FirmwareRelease, Index, IndexEntry
from razerfw.openrazer.dbus import firmware_from_dbus
from razerfw.openrazer.sysfs import firmware_from_sysfs
from razerfw.transport.base import TransportError
from razerfw.transport.hidraw import HidrawTransport


class Status(Enum):
    UP_TO_DATE = "up-to-date"
    OUTDATED = "outdated"
    UNKNOWN_DEVICE = "unknown device"
    NO_FIRMWARE_KNOWN = "no firmware known"
    UNREADABLE = "unreadable"
    IN_BOOTLOADER = "IN BOOTLOADER"


@dataclass(frozen=True)
class CheckResult:
    device: DetectedDevice
    entry: IndexEntry | None
    current: Version | None
    latest: Version | None
    status: Status
    detail: str = ""


VersionReader = Callable[[DetectedDevice, IndexEntry], Version]


def read_version_over_hidraw(device: DetectedDevice, entry: IndexEntry) -> Version:
    """Read the version by talking to the device directly over hidraw.

    Uses whichever driver the index names, configured with the entry's
    transaction ID, so it works for any family whose read protocol that driver
    implements. On the BlackShark it still fails — not for want of a protocol
    (KrakenDriver speaks the real one) but because the bound kernel driver
    consumes the response input report (see docs/known-issues.md). The layered
    reader's OpenRazer-first order is fixed independently by CLAUDE.md
    constraint 6, and happens to sidestep that — see read_version_layered.

    Raises TransportError if the device has no hidraw node at all (e.g. it is
    reachable only over its raw control endpoint — see `_detect_endpointless`
    in core/detect.py); core/access.py's open_transport reports the same
    "nothing to open" condition for other call sites. run_check catches
    TransportError and turns this into an UNREADABLE row (the CLI prefixes
    the message with the device's usb_id itself) rather than crashing.
    """
    if device.hidraw_path is None:
        raise TransportError("no hidraw node to read from directly.")
    driver_class = driver_for(entry.driver)
    with HidrawTransport(device.hidraw_path) as transport:
        return driver_class(transport, transaction_id=entry.transaction_id).read_version()


def read_version_layered(device: DetectedDevice, entry: IndexEntry) -> Version:
    """Default reader: cooperate with OpenRazer first, then read the device directly.

    Order is fixed by CLAUDE.md constraint 6: OpenRazer's D-Bus API, then its
    kernel firmware_version sysfs node, *before* any direct hidraw read. Each
    source is best-effort; the direct read (KrakenDriver now speaks the real
    Kraken protocol) runs only when OpenRazer cannot help, so we never *require*
    OpenRazer to read a device we can talk to directly.

    ⚠ **Do not gate a write on this.** On the Ornata V3 X both OpenRazer sources
    return a bogus `v0.0` on roughly 30% of reads — the device answers
    `RAZER_CMD_BUSY` to OpenRazer's too-short 600 us wait and OpenRazer counts
    BUSY as success (docs/known-issues.md). D-Bus is first here and *succeeds*
    with the wrong answer rather than failing, so this function inherits it and
    never falls through to the clean direct read. For `check` that is cosmetic.
    For a flasher it means deciding to reflash an already-current device, which
    is silent and in the unsafe direction. The write path must call
    `read_version_over_hidraw` directly.
    """
    # OpenRazer 3.12.4 only exposes two components and queries the mouse
    # even on a standalone HyperPolling receiver. Never mix firmware targets.
    if entry.driver in {"mouse87", "basilisk"}:
        return read_version_over_hidraw(device, entry)
    version = firmware_from_dbus(device)
    if version is not None:
        return version
    version = firmware_from_sysfs(device)
    if version is not None:
        return version
    return read_version_over_hidraw(device, entry)


def run_check(
    devices: Sequence[DetectedDevice],
    index: Index,
    read_version: VersionReader = read_version_layered,
) -> list[CheckResult]:
    """Check every device, isolating per-device failures.

    Every *expected* device-failure mode — a driver error, a transport/permission
    error, or an unknown driver — becomes an UNREADABLE status row rather than
    aborting the whole check, so one bad device can't hide the others. An
    unexpected exception (a genuine bug) is deliberately NOT swallowed: it
    propagates, and the CLI's top-level handler turns it into an error exit rather
    than this function hiding it as "unreadable"."""
    results = []
    for device in devices:
        # Bootloader mode first: the device presents a different PID and will
        # not answer standard queries, so never try to read a version from it.
        bootloader_entry = resolve_bootloader(index, device)
        if bootloader_entry is not None or is_bootloader_id(device.usb_id):
            results.append(
                CheckResult(
                    device,
                    bootloader_entry,
                    None,
                    None,
                    Status.IN_BOOTLOADER,
                    "device is in bootloader mode; a previous flash may have been interrupted",
                )
            )
            continue

        entry = resolve(index, device)
        if entry is None:
            results.append(
                CheckResult(device, None, None, None, Status.UNKNOWN_DEVICE)
            )
            continue

        latest_release = entry.latest
        latest = latest_release.version if latest_release else None

        try:
            current = read_version(device, entry)
        except (DriverError, TransportError, UnknownDriverError) as exc:
            results.append(
                CheckResult(device, entry, None, latest, Status.UNREADABLE, str(exc))
            )
            continue

        if latest is None:
            status = Status.NO_FIRMWARE_KNOWN
        elif current < latest:
            status = Status.OUTDATED
        else:
            status = Status.UP_TO_DATE

        results.append(CheckResult(device, entry, current, latest, status))

    return results


def run_extract(
    release: FirmwareRelease,
    cache_dir: Path = DEFAULT_CACHE,
    download=download_firmware,
    extract=extract_firmware,
) -> list[tuple[Blob, Path]]:
    """Download the release's .exe (verified) and extract+verify its blobs.

    Injectable `download`/`extract` keep this testable without network or 7z.
    """
    exe = download(release.url, release.sha256, cache_dir)
    dest = cache_dir / f"{release.sha256.lower()}.extracted"
    return extract(exe, dest, list(release.blobs))


# `run_update` used to live here as a phase-2 stub that stopped at a `pass`
# where the flash would go. The real one is `core/update.py`, next to
# `core/recover.py`, because they are two halves of one write path -- this
# module is the read pipeline.
