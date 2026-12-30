"""Firmware targets on a wired mouse and a standalone HyperPolling receiver."""
from importlib.resources import files
from pathlib import Path

import pytest

from razerfw.core import session
from razerfw.core.device import DetectedDevice
from razerfw.core.version import Version
from razerfw.drivers.registry import supports_bootloader_entry
from razerfw.index.schema import Index, Trust
from razerfw.transport.base import FakeTransport
from razerfw.transport.report import RazerReport


@pytest.mark.parametrize("pid,tid,major", [(0x00AA, 0x1F, 1), (0x00B3, 0xFF, 2)])
def test_shipped_version_targets(monkeypatch, pid, tid, major):
    index = Index.load(files("razerfw.index").joinpath("devices.yaml"))
    device = DetectedDevice(0x1532, pid, "Razer", Path("/dev/hidraw0"))
    response = RazerReport(
        command_class=0, command_id=0x87, transaction_id=tid, status=2,
        data_size=8, arguments=bytes([major, 1, 3]),
    )
    transport = FakeTransport(responses=[response.pack()])
    monkeypatch.setattr(session, "HidrawTransport", lambda path: transport)
    # A paired mouse can return a plausible, but unrelated, nonzero version.
    proxy = Version.parse("1.1") if pid == 0x00B3 else None
    monkeypatch.setattr(session, "firmware_from_dbus", lambda dev: proxy)
    monkeypatch.setattr(session, "firmware_from_sysfs", lambda dev: proxy)
    result, = session.run_check([device], index)
    assert result.current == Version.parse(f"{major}.01.03")
    assert result.status is (session.Status.OUTDATED if pid == 0x00AA else session.Status.UP_TO_DATE)
    assert result.entry.trust is Trust.UNTESTED
    assert supports_bootloader_entry(result.entry.driver) == (pid == 0x00AA)
    sent, = transport.sent
    request = RazerReport.unpack(sent)
    assert (request.transaction_id, request.command_class, request.command_id) == (tid, 0, 0x87)


def test_receiver_does_not_substitute_mouse_on_failure(monkeypatch):
    index = Index.load(files("razerfw.index").joinpath("devices.yaml"))
    device = DetectedDevice(0x1532, 0x00B3, "Razer", Path("/dev/hidraw0"))
    monkeypatch.setattr(session, "firmware_from_dbus", lambda dev: Version.parse("1.1"))
    monkeypatch.setattr(session, "firmware_from_sysfs", lambda dev: Version.parse("0.0"))
    monkeypatch.setattr(session, "HidrawTransport", lambda path: FakeTransport())
    result, = session.run_check([device], index)
    assert result.status is session.Status.UNREADABLE
    assert result.current is None


@pytest.mark.parametrize("tid,size", [(0x1F, 8), (0xFF, 2)])
def test_wrong_target_or_truncated_reply(monkeypatch, tid, size):
    index = Index.load(files("razerfw.index").joinpath("devices.yaml"))
    device = DetectedDevice(0x1532, 0x00B3, "Razer", Path("/dev/hidraw0"))
    response = RazerReport(
        command_class=0, command_id=0x87, transaction_id=tid, status=2,
        data_size=size, arguments=bytes([2, 1]),
    )
    transport = FakeTransport(responses=[response.pack()])
    monkeypatch.setattr(session, "HidrawTransport", lambda path: transport)
    result, = session.run_check([device], index)
    assert result.status is session.Status.UNREADABLE
    assert result.current is None


@pytest.mark.parametrize("pid,prefix,version", [
    (0x00AA, "021f000000080087010100", "1.01.00"),
    (0x00B3, "02ff000000080087020100", "2.01.00"),
])
def test_observed_version_prefixes(monkeypatch, pid, prefix, version):
    # Only the header and three version bytes were recorded. Pad the rest
    # for the in-memory transport, without claiming a complete USB trace.
    index = Index.load(files("razerfw.index").joinpath("devices.yaml"))
    device = DetectedDevice(0x1532, pid, "Razer", Path("/dev/hidraw0"))
    response = bytes.fromhex(prefix).ljust(90, b"\0")
    monkeypatch.setattr(session, "HidrawTransport", lambda path: FakeTransport([response]))
    result, = session.run_check([device], index)
    assert str(result.current) == version
