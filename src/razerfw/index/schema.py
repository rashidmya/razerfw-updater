"""Metadata index: what firmware exists, for which device.

The index ships inside the installed package and is never fetched over the
network. Updating it means updating razerfw.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

import yaml

from razerfw.core.version import Version

SCHEMA_VERSION = 1
_USB_ID = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$")


class IndexError_(Exception):
    """Raised when the index file is malformed. Named with a trailing underscore
    to avoid shadowing the builtin IndexError."""


def _require_str(raw: object, key: str, path: Path, context: str) -> str:
    """Fetch a required string field, naming what is missing and where.

    devices.yaml is community-maintained, so a contributor who omits a field
    must get an actionable message. Direct indexing would raise a bare
    KeyError, which the CLI does not catch — it only handles IndexError_.

    Takes `object` rather than `dict` deliberately: `key not in raw` is generic
    containment and can spuriously succeed on a string, so this must reject
    non-mappings itself rather than trusting callers to have checked.
    """
    if not isinstance(raw, dict):
        raise IndexError_(
            f"{path}: {context}: expected a mapping, got {type(raw).__name__}"
        )
    if key not in raw or raw[key] is None:
        raise IndexError_(f"{path}: {context}: missing required field {key!r}")
    value = raw[key]
    if isinstance(value, (list, dict)):
        raise IndexError_(
            f"{path}: {context}: field {key!r} must be a scalar, "
            f"got {type(value).__name__}"
        )
    return str(value)


def _optional_str(
    raw: dict, key: str, path: Path, context: str, default: str | None
) -> str | None:
    """Like _require_str but the field may be absent. A present container value
    is still rejected — a list where a string belongs is a mistake, not a default."""
    if key not in raw or raw[key] is None:
        return default
    value = raw[key]
    if isinstance(value, (list, dict)):
        raise IndexError_(
            f"{path}: {context}: field {key!r} must be a scalar, got {type(value).__name__}"
        )
    return str(value)


#: A pinned digest, exactly. Not a prefix match: the whole string must be it.
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _require_sha256(raw: dict, key: str, path: Path, context: str) -> str:
    """A pinned sha256, gated to 64 hex characters and normalised to lowercase.

    Typing this as a plain string was load-bearing in the wrong direction.
    These digests are **contributor-supplied data that becomes a path
    component**: `download.py` writes `cache_dir / f"{sha}.exe"`,
    `core/payload.py` extracts into `cache_dir / f"{sha}.extracted"`, and
    `index/verify.py` unpacks into `cache_dir / f"verify-{sha}"`. A PR whose
    `sha256:` held `../../..` therefore steered writes out of the cache, and
    each of those three sites would have had to defend itself separately.
    Gating at the parse boundary is the one place that covers all of them, and
    it is where the rest of the index's "quote your hex" rules already live.

    Lowercasing here is a second guarantee rather than a replacement for the
    `.lower()` the comparison sites do: constraint 3 says the index is the
    authorization to write, and `Index.load` is not the only way to build a
    `FirmwareRelease` -- the drafter and the tests construct them directly.
    """
    value = _require_str(raw, key, path, context)
    digest = value.lower()
    if not _SHA256.fullmatch(digest):
        raise IndexError_(
            f"{path}: {context}: {key} {value!r} is not a sha256 digest "
            "(64 hexadecimal characters, no whitespace)"
        )
    return digest


def _require_blob_path(raw: dict, key: str, path: Path, context: str) -> str:
    """An SFX blob's location inside the extracted updater, confined to it.

    Same property as `_require_sha256` and the same reason: this is
    contributor-supplied text that becomes a path component. `verify_blob` does
    `dest_dir / blob.path`, so `../../outside.bin` resolves outside the
    extracted tree entirely, and `fetch_verified_image` will then read and
    flash whatever is there if the declared sha256 matches it -- which the
    author of the entry also chose. The digest check is not a defence here,
    because both halves come from the same person.

    Unreachable in the shipped index today (no entry is `source: sfx`), which
    is exactly why it is worth closing now: this is the branch that opened the
    index to strangers, and the first SFX entry will arrive as a pull request.
    """
    value = _require_str(raw, key, path, context)
    parts = PurePosixPath(value).parts
    if not value or PurePosixPath(value).is_absolute() or ".." in parts:
        raise IndexError_(
            f"{path}: {context}: {key} {value!r} must be a relative location "
            "inside the extracted updater, with no '..' components -- it is "
            "resolved against the extraction directory and must not escape it"
        )
    return value


def _require_list(raw: dict, key: str, path: Path, context: str) -> list:
    """Fetch a field that must be a list, defaulting an absent (None) value to [].

    Deliberately checks `is None` rather than falsiness: `{}` is falsy but not a
    list, and must still be rejected rather than silently coerced to [].
    """
    value = raw.get(key)
    if value is None:
        value = []
    if not isinstance(value, list):
        raise IndexError_(
            f"{path}: {context}: {key!r} must be a list, got {type(value).__name__}"
        )
    return value


#: Drivers that cannot talk to a device without knowing its transaction ID.
#: Deliberately a name string, not an import from drivers/ — the index must stay
#: loadable without importing the driver layer.
_TRANSACTION_ID_REQUIRED = frozenset({"standard", "mouse87", "basilisk"})


def _transaction_id(raw: dict, path: Path, usb_id: str, driver: str) -> int | None:
    """Parse the per-device Razer transaction ID.

    Requires a *quoted, 0x-prefixed* hex byte, e.g. `transaction_id: "0x1f"`.
    Both halves of that are load-bearing, and neither is pedantry:

    - PyYAML resolves an unquoted `0x1f` to the int 31, discarding the fact that
      it was ever written in hex. No later rule can tell `0x1f` from `31`, so
      accepting ints means guessing a base — and guessing wrong is silent.
    - A bare `"80"` is ambiguous the same way: read as hex it is 0x80, read as
      the decimal it looks like it is 0x50. Requiring the prefix puts the base
      in the text, where it survives the YAML parse.

    Hence also no _optional_str: it would stringify int 31 to "31" and re-parse
    it as hex 0x31 — a wrong byte, on the wire, with no error.

    ⚠ **This is the transaction id for the version *read*, and nothing else.**
    It is whatever OpenRazer's driver sends for this family (`0xff` for
    keyboards, `0x1f` for the mouse receiver), because that is the exchange it
    describes. The **flash** path uses a different value: every DFU command in
    Razer's `FWUpdaterDLL.dll` goes out at transaction id `0x00`, left there by
    the vendor's `memset` (`docs/re/razer-mouse-flash-protocol.md`). A flasher
    must therefore carry its own constant and must not reach for this field —
    they are two different protocol parameters that happen to share a name.
    """
    value = raw.get("transaction_id")
    if value is None:
        if driver in _TRANSACTION_ID_REQUIRED:
            raise IndexError_(
                f"{path}: {usb_id}: driver {driver!r} requires a transaction_id"
            )
        return None
    # bool first: it is a subclass of int, so `true` would otherwise fall through
    # to the int branch and be reported as an integer rather than a type error.
    if isinstance(value, (bool, list, dict)):
        raise IndexError_(
            f"{path}: {usb_id}: transaction_id must be a hex byte, "
            f"got {type(value).__name__}"
        )
    if isinstance(value, int):
        raise IndexError_(
            f"{path}: {usb_id}: transaction_id must be a quoted hex byte like "
            f'"0x1f"; got the YAML integer {value} (= 0x{value:02x}). '
            "Quote it so the base is unambiguous."
        )
    text = str(value)
    malformed = (
        f"{path}: {usb_id}: malformed transaction_id {value!r}, "
        "expected a quoted, 0x-prefixed hex byte like '0x1f'"
    )
    if not text.lower().startswith("0x"):
        raise IndexError_(malformed)
    try:
        parsed = int(text, 16)
    except ValueError as exc:
        raise IndexError_(malformed) from exc
    # Kept separate from the parse so an in-band-but-too-big value like "0x1ff"
    # gets told it is out of range rather than lumped in with garbage.
    if not 0x00 <= parsed <= 0xFF:
        raise IndexError_(
            f"{path}: {usb_id}: transaction_id {value!r} (= {parsed}) "
            "out of range 0x00-0xff"
        )
    return parsed


class Trust(Enum):
    UNTESTED = "untested"
    COMMUNITY_TESTED = "community-tested"
    MAINTAINER_VERIFIED = "maintainer-verified"


class BlobSource(Enum):
    SFX = "sfx"           # a file inside the extracted updater SFX (has a path)
    RESOURCE = "resource" # generated at runtime from the .NET updater resources


class BlobTransport(Enum):
    """Which bus an image is flashed over.

    Independent of `BlobSource`/`BlobEncoding`, which describe where the bytes
    come from; this says where they may go. A single updater `.exe` can carry
    images for two different buses — Razer's DeathAdder V2 X updater flashes the
    receiver over USB HID and the mouse over Bluetooth LE (Nordic Secure DFU),
    and razerfw has no BLE transport at all.

    Constraint 3 makes the index the write-authorization list, so this must be
    machine-readable rather than a YAML comment: a flasher iterating
    `release.blobs` would otherwise push a signed Nordic BLE application image
    into the receiver's flash. Filter on this before writing anything.
    """

    #: USB HID — the only transport razerfw implements.
    USB = "usb"
    #: Bluetooth LE. Indexed for provenance (the image ships in the same `.exe`
    #: and its sha256 is pinned), never writable by razerfw today.
    BLE = "ble"


class BlobEncoding(Enum):
    """How a RESOURCE-sourced image is laid out inside the .NET `.resources` file.

    The source is the same in every case — a managed resource table — but vendors
    embed the image in unrelated ways, and the assembly code differs completely
    per layout. Recording the layout is what lets a later flasher rebuild the
    exact bytes the sha256 pins.
    """

    #: `byte[]` chunks named `<sector_key>N`, concatenated in order until the byte
    #: total reaches `<size_key>`. (Razer's BlackShark V3 Pro updater.)
    CONCAT_SECTORS = "concat_sectors"
    #: Intel-HEX *text* lines named `<line_key>N` for N in 0..`<count_key>`-1,
    #: parsed and assembled (0xFF-padding any address gap). Note `<count_key>`
    #: counts LINES, not bytes. (Razer's DeathAdder V2 X HyperSpeed updater.)
    INTEL_HEX_LINES = "intel_hex_lines"
    #: One resource named `<key>` holding the finished image verbatim.
    RAW = "raw"


#: The fields each encoding requires — and, by exclusion, the fields it forbids.
#: Supplying another encoding's key is rejected rather than ignored: it means the
#: author misread the embedding, and a wrong index entry is worse than none.
_ENCODING_FIELDS: dict[BlobEncoding, tuple[str, ...]] = {
    BlobEncoding.CONCAT_SECTORS: ("size_key", "sector_key"),
    BlobEncoding.INTEL_HEX_LINES: ("line_key", "count_key"),
    BlobEncoding.RAW: ("key",),
}

_ALL_ENCODING_FIELDS = frozenset(
    field for fields in _ENCODING_FIELDS.values() for field in fields
)

#: Encodings that describe an image loaded at an absolute address, and so must
#: say where. `DFUErase` and `DFUProgram` both take absolute addresses, and
#: razerfw's Python path does not reproduce the resource extraction, so it
#: cannot recover the base from the blob itself -- without this, an entry passes
#: every other validation and is still unflashable.
#:
#: `concat_sectors` is deliberately absent. That is the BlackShark's Airoha
#: path, which is unreversed, so whether it takes a host-supplied load address
#: is unknown. Requiring the field there would mean inventing a value.
_ENCODINGS_NEEDING_START_ADDRESS = frozenset({BlobEncoding.INTEL_HEX_LINES})


def _start_address(raw: dict, path: Path, where: str, encoding: BlobEncoding) -> int | None:
    """Parse a blob's load address: a quoted, 0x-prefixed hex string.

    Quoted and prefixed for the same reason as `transaction_id`, and with a
    sharper consequence: PyYAML resolves an unquoted `0x2000` to the int 8192,
    and a bare `"2000"` reads as hex 0x2000 or decimal 2000 depending on who is
    guessing. A wrong base here is an erase at the wrong address.
    """
    value = raw.get("start_address")
    if value is None:
        if encoding in _ENCODINGS_NEEDING_START_ADDRESS:
            raise IndexError_(
                f"{path}: {where}: encoding {encoding.value!r} requires a "
                'start_address (a quoted, 0x-prefixed hex address like "0x2000") '
                "-- the flash commands take absolute addresses"
            )
        return None
    malformed = (
        f"{path}: {where}: malformed start_address {value!r}, expected a "
        'quoted, 0x-prefixed hex address like "0x2000"'
    )
    # bool before int: bool subclasses int and would otherwise be mis-reported.
    if isinstance(value, (bool, list, dict)) or isinstance(value, int):
        raise IndexError_(malformed)
    text = str(value)
    if not text.lower().startswith("0x"):
        raise IndexError_(malformed)
    try:
        return int(text, 16)
    except ValueError as exc:
        raise IndexError_(malformed) from exc


@dataclass(frozen=True)
class Blob:
    role: str
    sha256: str
    source: BlobSource = BlobSource.SFX
    #: Defaults to USB: every blob indexed before this field existed is a USB
    #: target, so an omitted `transport` keeps its meaning. Never widen this
    #: default -- a mis-defaulted BLE blob is a write to the wrong device.
    transport: BlobTransport = BlobTransport.USB
    path: str | None = None            # required when source is SFX
    encoding: BlobEncoding | None = None  # required when source is RESOURCE
    #: Absolute address the assembled image loads at. Required for encodings in
    #: `_ENCODINGS_NEEDING_START_ADDRESS`; None elsewhere. The flash path must
    #: refuse to write a blob without one rather than assuming a base.
    start_address: int | None = None
    size_key: str | None = None        # required when encoding is CONCAT_SECTORS
    sector_key: str | None = None      # required when encoding is CONCAT_SECTORS
    line_key: str | None = None        # required when encoding is INTEL_HEX_LINES
    count_key: str | None = None       # required when encoding is INTEL_HEX_LINES
    key: str | None = None             # required when encoding is RAW
    resource_usb_id: str | None = None  # VID/PID in a per-device resource table


@dataclass(frozen=True)
class FirmwareRelease:
    version: Version
    url: str
    sha256: str
    blobs: tuple[Blob, ...]


@dataclass(frozen=True)
class IndexEntry:
    name: str
    usb_id: str          # normalised lowercase "1532:0576"
    driver: str
    trust: Trust
    bootloader_usb_id: str | None
    notes: str
    firmware: tuple[FirmwareRelease, ...]
    flash_usb_id: str | None = None
    transaction_id: int | None = None   # required when driver == "standard"

    @property
    def latest(self) -> FirmwareRelease | None:
        """Highest version, not last listed — ordering in the file is not trusted."""
        if not self.firmware:
            return None
        return max(self.firmware, key=lambda release: release.version)


@dataclass(frozen=True)
class Index:
    devices: tuple[IndexEntry, ...]

    @classmethod
    def load(cls, path: Path) -> Index:
        try:
            data = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError as exc:
            raise IndexError_(f"{path}: invalid YAML: {exc}") from exc

        if not isinstance(data, dict):
            raise IndexError_(
                f"{path}: top-level document must be a mapping, got {type(data).__name__}"
            )

        version = data.get("schema_version")
        if version != SCHEMA_VERSION:
            raise IndexError_(
                f"{path}: unsupported schema_version {version!r}, expected {SCHEMA_VERSION}"
            )

        devices = data.get("devices")
        if devices is None:
            raise IndexError_(f"{path}: missing required top-level 'devices' key")
        if not isinstance(devices, list):
            raise IndexError_(
                f"{path}: 'devices' must be a list, got {type(devices).__name__}"
            )

        return cls(devices=tuple(cls._entry(raw, path) for raw in devices))

    @staticmethod
    def _entry(raw: object, path: Path) -> IndexEntry:
        if not isinstance(raw, dict):
            raise IndexError_(
                f"{path}: each device entry must be a mapping, got {type(raw).__name__}"
            )

        usb_id = str(raw.get("usb_id", ""))
        if not _USB_ID.match(usb_id):
            raise IndexError_(f"{path}: malformed usb_id {usb_id!r}, expected 'vvvv:pppp'")

        try:
            trust = Trust(raw.get("trust"))
        except ValueError as exc:
            valid = ", ".join(t.value for t in Trust)
            raise IndexError_(
                f"{path}: {usb_id}: unknown trust {raw.get('trust')!r}, expected one of: {valid}"
            ) from exc

        firmware_raw = _require_list(raw, "firmware", path, usb_id)
        releases = tuple(Index._firmware(entry, path, usb_id) for entry in firmware_raw)

        bootloader = _optional_str(raw, "bootloader_usb_id", path, usb_id, default=None)

        driver = _require_str(raw, "driver", path, usb_id)

        return IndexEntry(
            name=_require_str(raw, "name", path, usb_id),
            usb_id=usb_id.lower(),
            driver=driver,
            trust=trust,
            bootloader_usb_id=bootloader.lower() if bootloader else None,
            notes=_optional_str(raw, "notes", path, usb_id, default=""),
            firmware=releases,
            flash_usb_id=_optional_str(raw, "flash_usb_id", path, usb_id, default=None),
            transaction_id=_transaction_id(raw, path, usb_id, driver),
        )

    @staticmethod
    def _firmware(entry: object, path: Path, usb_id: str) -> FirmwareRelease:
        if not isinstance(entry, dict):
            raise IndexError_(
                f"{path}: {usb_id}: each firmware entry must be a mapping, "
                f"got {type(entry).__name__}"
            )

        # `version` is the one required field that bypasses _require_str and goes
        # straight to Version.parse, which assumes str | None. An unquoted YAML
        # version (e.g. `version: 1.0`) parses as a float, so the type must be
        # checked here rather than trusting parse() to reject it gracefully.
        version_value = entry.get("version")
        parsed = Version.parse(version_value) if isinstance(version_value, str) else None
        if parsed is None:
            raise IndexError_(
                f"{path}: {usb_id}: unparseable firmware version {version_value!r}"
            )
        where = f"{usb_id} firmware {parsed}"

        blobs_raw = _require_list(entry, "blobs", path, where)
        blobs = tuple(Index._blob(b, path, where) for b in blobs_raw)
        for blob in blobs:
            if blob.resource_usb_id is not None and blob.resource_usb_id != usb_id:
                raise IndexError_(f"{path}: {where}: resource_usb_id must match the device")

        return FirmwareRelease(
            version=parsed,
            url=_require_str(entry, "url", path, where),
            sha256=_require_sha256(entry, "sha256", path, where),
            blobs=blobs,
        )

    @staticmethod
    def _blob(b: object, path: Path, where: str) -> Blob:
        if not isinstance(b, dict):
            raise IndexError_(
                f"{path}: {where}: each blob must be a mapping, got {type(b).__name__}"
            )
        raw_source = b.get("source", "sfx")
        try:
            source = BlobSource(raw_source)
        except ValueError as exc:
            valid = ", ".join(s.value for s in BlobSource)
            raise IndexError_(
                f"{path}: {where}: unknown blob source {raw_source!r}, expected one of: {valid}"
            ) from exc
        raw_transport = b.get("transport", "usb")
        try:
            transport = BlobTransport(raw_transport)
        except ValueError as exc:
            valid = ", ".join(t.value for t in BlobTransport)
            raise IndexError_(
                f"{path}: {where}: unknown blob transport {raw_transport!r}, "
                f"expected one of: {valid}"
            ) from exc
        role = _require_str(b, "role", path, where)
        sha256 = _require_sha256(b, "sha256", path, where)
        if source is BlobSource.SFX:
            if "resource_usb_id" in b:
                raise IndexError_(f"{path}: {where}: resource_usb_id requires a resource blob")
            return Blob(
                role=role,
                sha256=sha256,
                source=source,
                transport=transport,
                path=_require_blob_path(b, "path", path, where),
            )
        # Deliberately no default: an unstated encoding is an omission, not an
        # implied concat_sectors. _require_str gives the "missing required field"
        # message before the enum ever sees a None.
        raw_encoding = _require_str(b, "encoding", path, where)
        try:
            encoding = BlobEncoding(raw_encoding)
        except ValueError as exc:
            valid = ", ".join(e.value for e in BlobEncoding)
            raise IndexError_(
                f"{path}: {where}: unknown blob encoding {raw_encoding!r}, "
                f"expected one of: {valid}"
            ) from exc

        required = _ENCODING_FIELDS[encoding]
        for field in sorted(_ALL_ENCODING_FIELDS - set(required)):
            if b.get(field) is not None:
                raise IndexError_(
                    f"{path}: {where}: encoding {encoding.value!r} does not take "
                    f"field {field!r} (it takes: {', '.join(required)})"
                )

        # Encoding-specific fields first, deliberately. If a blob is missing
        # both `line_key` and `start_address`, "missing required field
        # 'line_key'" is the more useful message -- it says the entry was
        # written against the wrong encoding, which is the root cause. Keyword
        # arguments evaluate left to right, so this ordering is load-bearing
        # rather than cosmetic.
        encoding_fields = {
            field: _require_str(b, field, path, where) for field in required
        }
        return Blob(
            role=role,
            sha256=sha256,
            source=source,
            transport=transport,
            encoding=encoding,
            start_address=_start_address(b, path, where, encoding),
            resource_usb_id=_optional_str(b, "resource_usb_id", path, where, default=None),
            **encoding_fields,
        )
