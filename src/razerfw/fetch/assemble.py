"""Rebuild a firmware image from a Razer updater's .NET resources.

No Razer updater ships a usable `.bin` — the images are generated at runtime
from a `.resources` table, so every blob in razerfw's index is
`source: resource` and this is the only way to obtain the bytes a flash would
write. Ported from the C# `tools/extract-resources`, which was written first
because indexing needed it; that port is what this module is.

Three layouts, one per `BlobEncoding`, because vendors embed images in
unrelated ways:

- **`intel_hex_lines`** — Intel-HEX *text* lines under `<line_key>N`, assembled
  into a `0xFF`-padded flat image. Razer's `CustomerFWU2Point5` reuses one
  writer across products and only renames the keys, so there is one
  implementation here for the same reason there is one in the C# tool: a second
  copy is a second thing to audit.
- **`concat_sectors`** — `byte[]` chunks under `<sector_key>N`, concatenated
  until the running total reaches `<size_key>`.
- **`raw`** — a `byte[]` resource stored verbatim under `<key>`.

⚠ **The writer is reproduced, not improved.** `_assemble_intel_hex` follows
`backgroundWorkerProcessFWData_DoWork` step for step, including its 512-byte
block buffering and its use of `0` as a "not started yet" sentinel for the
previous end address. It would be shorter written as a sparse-address dict, and
that version would be a different program: the sha256 in the index pins what
Razer's code produces, and any difference — in padding, in gap handling, in the
tail — is a mismatch that stops the flash.

The oracles below are not the authorisation to write. That is the index sha256,
checked in `core/payload.py` immediately before any device I/O. These run first
because they turn "sha256 mismatch" into a sentence that says which line was
malformed.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from razerfw.fetch.dotnet_resources import ResourceError, read_resources
from razerfw.index.schema import Blob, BlobEncoding

_BLOCK = 512
_PAD = 0xFF


class AssembleError(Exception):
    """Raised when an image cannot be rebuilt from the updater's resources."""


def _matches_device(resources: dict[str, object], blob: Blob) -> bool:
    if blob.resource_usb_id is None:
        return True
    vid, pid = resources.get("VID"), resources.get("PID")
    return (isinstance(vid, str) and isinstance(pid, str)
            and f"{vid}:{pid}".lower() == blob.resource_usb_id)


def find_resources_files(root: Path, blob: Blob) -> list[Path]:
    """Every `.resources` file under `root` that carries this blob's keys.

    Chosen by *content* rather than by a name in the index: the three updaters
    name theirs differently (`BSUpdater.resources`, `DeviceUpdater.resources`)
    and the file that matters is simply the one holding the keys this blob
    names. Multi-device bundles may repeat those keys across tables. In
    that case resource_usb_id also requires matching VID and PID values.

    Returns the matches and judges none of them, because "no file carries these
    keys" and "several do" are unrelated situations and only the caller knows
    what each means to it. Searching a second cache tree after finding nothing
    is right; searching on after *declining to guess between two candidates* is
    not -- the bytes were there. Callers that conflate them report a refusal as
    an absence, and an absence is what makes the oracle skip.

    Raises `AssembleError` only when the blob's own index metadata is unusable
    (no encoding, or an encoding whose key names are missing), which is a
    property of the blob and so is true of every root.
    """
    required = required_keys(blob)
    matches = []
    for candidate in sorted(root.rglob("*.resources")):
        try:
            resources = read_resources(candidate)
        except (ResourceError, OSError):
            # An updater tree holds unrelated `.resources` files, and a
            # malformed one is not this blob's problem.
            continue
        if required <= resources.keys() and _matches_device(resources, blob):
            matches.append(candidate)
    return matches


def ambiguous_resources_message(blob: Blob, matches: Sequence[Path]) -> str:
    """The shared wording for "several files carry the same keys"."""
    return (
        f"blob {blob.role!r}: {len(matches)} .resources files carry the same "
        f"keys ({', '.join(str(m) for m in matches)}); refusing to guess"
    )


def required_keys(blob: Blob) -> set[str]:
    if blob.encoding is BlobEncoding.INTEL_HEX_LINES:
        _require(blob, line_key=blob.line_key, count_key=blob.count_key)
        return {blob.count_key, f"{blob.line_key}0"}
    if blob.encoding is BlobEncoding.CONCAT_SECTORS:
        _require(blob, size_key=blob.size_key, sector_key=blob.sector_key)
        return {blob.size_key, f"{blob.sector_key}0"}
    if blob.encoding is BlobEncoding.RAW:
        _require(blob, key=blob.key)
        return {blob.key}
    raise AssembleError(
        f"blob {blob.role!r} is resource-sourced but the index gives no encoding, "
        "so there is no way to know how its bytes are laid out"
        if blob.encoding is None
        else f"blob {blob.role!r}: unsupported encoding {blob.encoding}"
    )


def _require(blob: Blob, **fields) -> None:
    missing = [name for name, value in fields.items() if not value]
    if missing:
        raise AssembleError(
            f"blob {blob.role!r} is {blob.encoding.value} but the index gives no "
            f"{', '.join(missing)}"
        )


def assemble(resources: dict[str, object], blob: Blob) -> bytes:
    """Rebuild `blob`'s image from an already-read resource table."""
    if not _matches_device(resources, blob):
        raise AssembleError(f"resource VID/PID does not match {blob.resource_usb_id}")
    if blob.encoding is BlobEncoding.INTEL_HEX_LINES:
        return _assemble_intel_hex(resources, blob)
    if blob.encoding is BlobEncoding.CONCAT_SECTORS:
        return _assemble_concat_sectors(resources, blob)
    if blob.encoding is BlobEncoding.RAW:
        return _assemble_raw(resources, blob)
    raise AssembleError(f"blob {blob.role!r}: unsupported encoding {blob.encoding}")


def assemble_from_file(path: Path, blob: Blob) -> bytes:
    """Read a `.resources` file and rebuild `blob`'s image from it."""
    try:
        resources = read_resources(path)
    except ResourceError as exc:
        raise AssembleError(f"blob {blob.role!r}: {exc}") from exc
    return assemble(resources, blob)


# --- raw -------------------------------------------------------------------


def _assemble_raw(resources: dict[str, object], blob: Blob) -> bytes:
    _require(blob, key=blob.key)
    value = resources.get(blob.key)
    if not isinstance(value, bytes):
        raise AssembleError(
            f"blob {blob.role!r}: resource {blob.key!r} is "
            f"{type(value).__name__}, expected byte[]"
        )
    return value


# --- concat_sectors --------------------------------------------------------


def _assemble_concat_sectors(resources: dict[str, object], blob: Blob) -> bytes:
    """Concatenate `<sector_key>N` until the running total reaches `<size_key>`.

    Exactly `UpdateInfo.ParseFWFile`'s loop, including that it writes each chunk
    whole rather than truncating at the declared size — so an over-long final
    sector would produce an image longer than `<size_key>`. That is checked, not
    silently trimmed: trimming would be inventing bytes the vendor does not.
    """
    _require(blob, size_key=blob.size_key, sector_key=blob.sector_key)
    declared = resources.get(blob.size_key)
    if not isinstance(declared, int):
        raise AssembleError(
            f"blob {blob.role!r}: size resource {blob.size_key!r} is "
            f"{type(declared).__name__}, expected an integer"
        )

    parts: list[bytes] = []
    written = index = 0
    while written < declared:
        chunk = resources.get(f"{blob.sector_key}{index}")
        if not isinstance(chunk, bytes):
            raise AssembleError(
                f"blob {blob.role!r}: sector {blob.sector_key}{index} is missing "
                f"or not byte[] after {written} of {declared} bytes"
            )
        parts.append(chunk)
        written += len(chunk)
        index += 1

    if written != declared:
        raise AssembleError(
            f"blob {blob.role!r}: sectors sum to {written} bytes but "
            f"{blob.size_key!r} declares {declared}"
        )
    if f"{blob.sector_key}{index}" in resources:
        raise AssembleError(
            f"blob {blob.role!r}: sector {blob.sector_key}{index} exists past the "
            f"declared size of {declared} bytes; the family is inconsistent"
        )
    return b"".join(parts)


# --- intel_hex_lines -------------------------------------------------------


def intel_hex_image_and_span(
    resources: dict[str, object], blob: Blob
) -> tuple[bytes, int, int]:
    """Assemble an INTEL_HEX_LINES blob and return (image, start, end).

    Public because the contribute drafter needs the span: a drafted blob's
    `start_address` is *derived* from the records, not declared by anyone.
    All validation (`count`, per-record checksums, contiguity, span == length)
    happens here; the `blob.start_address` cross-check stays in
    `_assemble_intel_hex`, which is the index-driven path.
    """
    _require(blob, line_key=blob.line_key, count_key=blob.count_key)
    count = resources.get(blob.count_key)
    if not isinstance(count, int):
        raise AssembleError(
            f"blob {blob.role!r}: count resource {blob.count_key!r} is "
            f"{type(count).__name__}, expected an integer"
        )

    lines = []
    for index in range(count):
        line = resources.get(f"{blob.line_key}{index}")
        if not isinstance(line, str):
            raise AssembleError(
                f"blob {blob.role!r}: resource {blob.line_key}{index} is missing "
                f"or not a string ({blob.count_key} says there are {count})"
            )
        lines.append(line)

    present = 0
    while f"{blob.line_key}{present}" in resources:
        present += 1
    if present != count:
        raise AssembleError(
            f"blob {blob.role!r}: {blob.count_key} says {count} lines but "
            f"{present} are present"
        )

    _validate_hex_records(lines, blob)
    image, start, end = _write_padded_image(lines)

    # Should be unreachable: _validate_hex_records already enforces contiguity,
    # and contiguous records make the padded length equal the address span by
    # construction. Kept as a tripwire on _write_padded_image's own block
    # arithmetic -- that writer is a deliberately unimproved port of vendor
    # logic (see the module docstring), so this is what would catch it if a
    # future edit ever let its bookkeeping drift out of sync with itself.
    if len(image) != end - start:
        raise AssembleError(
            f"blob {blob.role!r}: assembled {len(image)} bytes but the records "
            f"span {end - start} ({start:#010x}..{end:#010x})"
        )
    return image, start, end


def _assemble_intel_hex(resources: dict[str, object], blob: Blob) -> bytes:
    """Adds the `blob.start_address` cross-check on top of
    `intel_hex_image_and_span`; this is the entry point for index-driven
    blobs, which declare a load address to check the records against."""
    image, start, end = intel_hex_image_and_span(resources, blob)
    if blob.start_address is not None and start != blob.start_address:
        raise AssembleError(
            f"blob {blob.role!r}: records start at {start:#010x} but the index "
            f"says the image loads at {blob.start_address:#010x}"
        )
    return image


def _validate_hex_records(lines: list[str], blob: Blob) -> None:
    """Per-record checksum and contiguity, independent of the writer below."""
    upper = expect = 0
    started = False
    for index, line in enumerate(lines):
        if len(line) < 11 or not line.startswith(":") or len(line) % 2 == 0:
            raise AssembleError(
                f"blob {blob.role!r}: {blob.line_key}{index} is not an Intel-HEX "
                f"record ({line!r})"
            )
        try:
            record = bytes.fromhex(line[1:])
        except ValueError as exc:
            raise AssembleError(
                f"blob {blob.role!r}: {blob.line_key}{index} is not hex ({exc})"
            ) from exc
        # The declared data length must match the bytes actually present
        # (`LL` + address + type + checksum = LL + 5). Without this a record
        # claiming more data than it carries reaches `_write_padded_image`,
        # whose `int(line[...], 16)` walks off the end of the string and
        # raises ValueError from inside what is supposed to be a validated
        # assembler.
        if len(record) != record[0] + 5:
            raise AssembleError(
                f"blob {blob.role!r}: {blob.line_key}{index} declares "
                f"{record[0]} data bytes but carries {len(record) - 5} "
                f"({line!r})"
            )
        if sum(record) & 0xFF:
            raise AssembleError(
                f"blob {blob.role!r}: {blob.line_key}{index} fails its own "
                "Intel-HEX checksum"
            )
        if record[3] == 0x04:  # extended linear address
            # Must be exactly 2 data bytes, per the Intel-HEX spec -- and this
            # is load-bearing twice over, not pedantry. This validator reads
            # the upper address from fixed offsets record[4:6] while
            # `_write_padded_image` reads it as `int(line[9:9 + count * 2])`,
            # so any other length makes the two disagree: the writer would act
            # on an address jump this function had approved, producing a
            # megabytes-long image of padding that passes every check and gets
            # a sha256 drafted onto it. A zero-length type-04 record would
            # also index past the end of `record` here.
            if record[0] != 2:
                raise AssembleError(
                    f"blob {blob.role!r}: {blob.line_key}{index} is an "
                    f"extended-linear-address record declaring {record[0]} "
                    f"data bytes, but Intel-HEX requires exactly 2 ({line!r})"
                )
            upper = (record[4] << 8) | record[5]
        elif record[3] == 0x00:  # data
            address = upper * 0x10000 + ((record[1] << 8) | record[2])
            if started and address != expect:
                raise AssembleError(
                    f"blob {blob.role!r}: {blob.line_key}{index} starts at "
                    f"{address:#010x}, leaving a gap after {expect:#010x}; "
                    "razerfw only assembles contiguous images"
                )
            started = True
            expect = address + record[0]


def _write_padded_image(lines: list[str]) -> tuple[bytes, int, int]:
    """`backgroundWorkerProcessFWData_DoWork`'s writer, step for step.

    512-byte blocks pre-filled with `0xFF`, flushed when full. Reproduced rather
    than rewritten -- see the module docstring. In particular `previous_end == 0`
    is the vendor's "not started" sentinel, so an image genuinely loading at
    address 0 would take the wrong branch; no Razer image does, and inventing a
    fix would change the bytes.
    """
    out = bytearray()
    block = bytearray([_PAD]) * _BLOCK
    previous_end = segment = 0
    position = 0
    start_address = end_address = 0
    begun = False

    for line in lines:
        low_address = int(line[3:7], 16)
        record_type = int(line[7:9], 16)
        count = int(line[1:3], 16)

        if record_type == 0x04:
            segment = int(line[9 : 9 + count * 2], 16)
            continue
        if record_type != 0x00:
            continue

        address = segment * 64 * 1024 + low_address
        if not begun:
            begun = True
            start_address = address
        if previous_end == 0:
            previous_end = address
        elif address != previous_end:
            if position + address - previous_end >= _BLOCK:
                out += block
                block = bytearray([_PAD]) * _BLOCK
                previous_end = previous_end + _BLOCK - position
                position = address - previous_end
                for _ in range(position // _BLOCK):
                    out += block
                position %= _BLOCK
            else:
                position = position + address - previous_end

        for offset in range(count):
            if position == _BLOCK:
                out += block
                block = bytearray([_PAD]) * _BLOCK
                position = 0
            block[position] = int(line[9 + offset * 2 : 11 + offset * 2], 16)
            position += 1
            address += 1

        previous_end = address
        end_address = address

    if position > 0:
        out += block[:position]
    return bytes(out), start_address, end_address
