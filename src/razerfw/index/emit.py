"""Serialize an IndexEntry back into devices.yaml-shaped YAML.

The inverse of `Index.load` for a single entry, used by `razerfw contribute`
to print a ready-to-paste entry. Field order follows the shipped file's
convention. PyYAML's SafeDumper already refuses to emit a bare scalar that
would reload as a different type -- `yaml.safe_dump({"x": "0xff"})` comes out
single-quoted on its own, with no help from this module -- so round-trip
safety does not depend on `_Quoted` below. `_Quoted` exists only to force
*double* quotes on scalars like hex strings, versions, and IDs, matching the
shipped file's quoting convention.
"""

from __future__ import annotations

import yaml

from razerfw.index.schema import Blob, FirmwareRelease, IndexEntry


class _Quoted(str):
    """A str that the dumper below always double-quotes."""


def _quoted_representer(dumper: yaml.Dumper, data: _Quoted) -> yaml.nodes.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"')


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(_Quoted, _quoted_representer)


def _blob_mapping(blob: Blob) -> dict:
    out: dict = {
        "role": blob.role,
        "source": blob.source.value,
        "transport": blob.transport.value,
    }
    if blob.resource_usb_id is not None:
        out["resource_usb_id"] = blob.resource_usb_id
    if blob.path is not None:
        out["path"] = blob.path
    if blob.encoding is not None:
        out["encoding"] = blob.encoding.value
    if blob.start_address is not None:
        out["start_address"] = _Quoted(f"0x{blob.start_address:08x}")
    if blob.size_key is not None:
        out["size_key"] = _Quoted(blob.size_key)
    if blob.sector_key is not None:
        out["sector_key"] = _Quoted(blob.sector_key)
    if blob.line_key is not None:
        out["line_key"] = _Quoted(blob.line_key)
    if blob.count_key is not None:
        out["count_key"] = _Quoted(blob.count_key)
    if blob.key is not None:
        out["key"] = _Quoted(blob.key)
    out["sha256"] = _Quoted(blob.sha256)
    return out


def _release_mapping(release: FirmwareRelease) -> dict:
    return {
        "version": _Quoted(str(release.version)),
        "url": _Quoted(release.url),
        "sha256": _Quoted(release.sha256),
        "blobs": [_blob_mapping(b) for b in release.blobs],
    }


def entry_to_yaml(entry: IndexEntry) -> str:
    """One entry as a `devices:` list item (2-space indented, `- ` prefixed)."""
    mapping: dict = {
        "name": entry.name,
        "usb_id": _Quoted(entry.usb_id),
        "driver": entry.driver,
    }
    if entry.transaction_id is not None:
        mapping["transaction_id"] = _Quoted(f"0x{entry.transaction_id:02x}")
    mapping["trust"] = entry.trust.value
    if entry.bootloader_usb_id is not None:
        mapping["bootloader_usb_id"] = _Quoted(entry.bootloader_usb_id)
    if entry.flash_usb_id is not None:
        mapping["flash_usb_id"] = _Quoted(entry.flash_usb_id)
    if entry.notes:
        mapping["notes"] = entry.notes
    mapping["firmware"] = [_release_mapping(r) for r in entry.firmware]
    text = yaml.dump(
        [mapping], Dumper=_Dumper, sort_keys=False, default_flow_style=False,
        width=88, allow_unicode=True,
    )
    # yaml.dump emits a top-level list ("- name: ..."); indent it under
    # `devices:` (two spaces, matching the shipped file).
    return "".join(f"  {line}\n" if line else "\n" for line in text.splitlines())
