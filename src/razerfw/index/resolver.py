"""Map a detected device to its index entry."""

from __future__ import annotations

from razerfw.core.device import DetectedDevice
from razerfw.index.schema import Index, IndexEntry


def resolve(index: Index, device: DetectedDevice) -> IndexEntry | None:
    """Return the index entry for `device`, or None if it isn't known."""
    for entry in index.devices:
        if entry.usb_id == device.usb_id:
            return entry
    return None


#: Generic "Razer Bootloader" USB IDs, used across several device families.
#:
#: `110e` is the one that matters here: it is the `BLPID` both the Ornata V3 X
#: and the DeathAdder receiver updaters declare in their resources
#: (docs/re/ornata-v3-x-updater.md). `110d` was the master spec's *guess* for
#: those devices before the RE, and the guess was wrong -- but it is a real
#: Razer bootloader ID for other hardware, so it stays.
#:
#: A shared bootloader PID still identifies DFU mode even when the application
#: cannot be resolved without a direct Identify query.
GENERIC_BOOTLOADER_IDS = frozenset({"1532:110d", "1532:110e"})


def is_bootloader_id(usb_id: str) -> bool:
    """True if this USB ID is a known generic Razer bootloader."""
    return usb_id.lower() in GENERIC_BOOTLOADER_IDS


def resolve_bootloader(index: Index, device: DetectedDevice) -> IndexEntry | None:
    """Return the entry whose bootloader USB ID matches `device`, if any.

    A device in bootloader mode presents a different PID from its normal one and
    will not answer standard firmware-version queries.
    """
    # A shared PID is not an application identity. Recover uses DFU Identify.
    matches = [e for e in index.devices if e.bootloader_usb_id == device.usb_id]
    return matches[0] if len(matches) == 1 else None
