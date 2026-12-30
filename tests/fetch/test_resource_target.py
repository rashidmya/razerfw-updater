from dataclasses import replace

import pytest

from razerfw.fetch.assemble import AssembleError, assemble, find_resources_files
from razerfw.index.schema import Blob, BlobEncoding, BlobSource


def test_filter_shared_resource_keys_by_usb_id(tmp_path, monkeypatch):
    blob = Blob(role="dongle_dev", sha256="0" * 64, source=BlobSource.RESOURCE,
                encoding=BlobEncoding.INTEL_HEX_LINES, line_key="DevFWLine",
                count_key="DevFWLineNum", resource_usb_id="1532:00b3")
    tables = {}
    for name, pid in [("mouse", "00AA"), ("receiver", "00B3"), ("unknown", None)]:
        path = tmp_path / f"{name}.resources"
        path.touch()
        tables[path] = {"VID": "1532", "PID": pid, "DevFWLineNum": 1, "DevFWLine0": ""}
    monkeypatch.setattr("razerfw.fetch.assemble.read_resources", tables.__getitem__)
    assert find_resources_files(tmp_path, blob) == [tmp_path / "receiver.resources"]
    assert len(find_resources_files(tmp_path, replace(blob, resource_usb_id=None))) == 3
    with pytest.raises(AssembleError, match="VID/PID"):
        assemble(tables[tmp_path / "mouse.resources"], blob)
    tables[tmp_path / "receiver.resources"]["VID"] = "9999"
    assert find_resources_files(tmp_path, blob) == []


def test_index_rejects_another_device_table(tmp_path):
    from importlib.resources import files

    from razerfw.index.schema import Index, IndexError_

    source = files("razerfw.index").joinpath("devices.yaml").read_text()
    path = tmp_path / "devices.yaml"
    path.write_text(source.replace('resource_usb_id: "1532:00b3"', 'resource_usb_id: "1532:00aa"'))
    with pytest.raises(IndexError_, match="resource_usb_id must match"):
        Index.load(path)
