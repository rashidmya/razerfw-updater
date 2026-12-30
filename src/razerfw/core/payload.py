"""Choosing and fetching the exact bytes a flash will write.

`recover` and `update` share this module rather than each doing their own
selection and checksumming, and that is a safety decision rather than a tidiness
one: constraint 3 -- never write a blob whose sha256 is absent from the index --
is enforced in **one** place, so it cannot be relaxed in one caller during a
debugging session and left intact in the other. There is no override parameter
here, and there must never be one.

No device I/O. Nothing here knows what a hidraw node is.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from razerfw.index.schema import Blob, BlobTransport, FirmwareRelease, IndexEntry


class PayloadError(Exception):
    """Raised when the bytes to write cannot be chosen or cannot be trusted."""


def select_usb_blob(entry: IndexEntry, blobs: tuple[Blob, ...]) -> Blob:
    """The single USB-writable blob in a release, or a refusal.

    Filtering on transport is not bookkeeping: the DeathAdder's two mouse images
    are Nordic Secure DFU over GATT, and pushing one down this path would write
    BLE firmware to a receiver over HID. Safety invariant 2 -- a `ble` blob
    reaching the USB path is a hard error, never a skip.
    """
    if not blobs:
        raise PayloadError(
            f"{entry.usb_id}: this release pins provenance only (the updater "
            "URL and its hash); no flashable image is indexed. Filling in the "
            "blobs is reverse-engineering work -- see CONTRIBUTING.md."
        )
    usb = [b for b in blobs if b.transport is BlobTransport.USB]
    if not usb:
        raise PayloadError(
            f"{entry.usb_id}: no blob in this release is writable over usb "
            f"(found: {', '.join(b.transport.value for b in blobs) or 'none'})"
        )
    if len(usb) > 1:
        raise PayloadError(
            f"{entry.usb_id}: this release has {len(usb)} usb blobs "
            f"({', '.join(b.role for b in usb)}); multi-image flashing is not "
            "implemented, and guessing an order could brick the device"
        )
    blob = usb[0]
    if blob.start_address is None:
        raise PayloadError(
            f"{entry.usb_id}: blob {blob.role!r} has no load address, so there is "
            "nowhere to write it -- the flash commands take absolute addresses"
        )
    if entry.driver == "basilisk" or entry.usb_id == "1532:00aa":
        if not (
            entry.driver == "basilisk"
            and entry.usb_id == entry.flash_usb_id == "1532:00aa"
            and entry.bootloader_usb_id == "1532:110e"
            and entry.transaction_id == 0x1F
            and blob.role == "mouse"
            and blob.line_key == "Dev2FWLine"
            and blob.start_address == 0x27000
        ):
            raise PayloadError("unexpected Basilisk wired target or image layout")
    return blob


def fetch_verified_image(
    entry: IndexEntry,
    release: FirmwareRelease,
    blob: Blob,
    cache_dir: Path,
    *,
    download,
    extract,
) -> bytes:
    """Download, extract and sha256-verify the image. Returns the bytes to write.

    The fetch layer already checksums what it extracts. This checks again, here,
    because this is the last point before the bytes reach a device and the
    duplication is the point: constraint 3 holds even if the fetch layer is
    refactored out from under it. No flag bypasses it.
    """
    exe = download(release.url, release.sha256, cache_dir)
    dest = cache_dir / f"{release.sha256.lower()}.extracted"
    extracted = dict(extract(exe, dest, [blob]))
    image = Path(extracted[blob]).read_bytes()

    actual = hashlib.sha256(image).hexdigest()
    if actual != blob.sha256.lower():
        raise PayloadError(
            f"{entry.usb_id}: extracted image sha256 {actual} does not match the "
            f"index ({blob.sha256.lower()}); refusing to write"
        )
    if entry.driver == "basilisk" and len(image) != 151692:
        raise PayloadError("unexpected Basilisk image length; refusing to erase")
    return image
