from pathlib import Path

import pytest

from razerfw.core import session as session_module
from razerfw.core.device import DetectedDevice
from razerfw.core.session import Status, run_check
from razerfw.core.version import Version
from razerfw.drivers.base import DriverError
from razerfw.index.schema import Index, IndexEntry, Trust

DEVICE = DetectedDevice(0x1532, 0x0576, "Razer", Path("/dev/hidraw6"))
ENTRY = IndexEntry(
    name="Razer", usb_id="1532:0576", driver="kraken", trust=Trust.UNTESTED,
    bootloader_usb_id=None, notes="", firmware=(),
)

YAML_WITH_FIRMWARE = """
schema_version: 1
devices:
  - name: "Razer Test Headset"
    usb_id: "1532:0576"
    driver: kraken
    trust: untested
    firmware:
      - version: "1.04.00"
        url: "https://example.invalid/a.exe"
        sha256: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        blobs: []
"""

YAML_NO_FIRMWARE = """
schema_version: 1
devices:
  - name: "Razer Test Headset"
    usb_id: "1532:0576"
    driver: kraken
    trust: untested
    firmware: []
"""


def index_from(tmp_path, text):
    path = tmp_path / "devices.yaml"
    path.write_text(text)
    return Index.load(path)


def device(pid=0x0576):
    return DetectedDevice(
        vendor_id=0x1532, product_id=pid, name="Razer Test Headset",
        hidraw_path=Path("/dev/hidraw6"),
    )


def reader(version):
    return lambda _device, _entry: version


def failing_reader(_device, _entry):
    raise DriverError("device did not respond")


def exploding_reader(_device, _entry):
    raise ValueError("a bug, not a device-failure mode")


def test_reports_outdated(tmp_path):
    results = run_check(
        devices=[device()],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=reader(Version.parse("1.02.00")),
    )
    assert results[0].status is Status.OUTDATED
    assert results[0].latest == Version.parse("1.04.00")


def test_reports_up_to_date(tmp_path):
    results = run_check(
        devices=[device()],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=reader(Version.parse("1.04.00")),
    )
    assert results[0].status is Status.UP_TO_DATE


def test_newer_than_index_is_up_to_date(tmp_path):
    results = run_check(
        devices=[device()],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=reader(Version.parse("2.00.00")),
    )
    assert results[0].status is Status.UP_TO_DATE


def test_no_index_entry(tmp_path):
    results = run_check(
        devices=[device(pid=0xFFFF)],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=reader(Version.parse("1.02.00")),
    )
    assert results[0].status is Status.UNKNOWN_DEVICE


def test_entry_without_firmware_reports_no_firmware_known(tmp_path):
    results = run_check(
        devices=[device()],
        index=index_from(tmp_path, YAML_NO_FIRMWARE),
        read_version=reader(Version.parse("1.02.00")),
    )
    assert results[0].status is Status.NO_FIRMWARE_KNOWN


def test_unreadable_version_is_unreadable_not_up_to_date(tmp_path):
    """A device we cannot talk to must never be reported as current."""
    results = run_check(
        devices=[device()],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=failing_reader,
    )
    assert results[0].status is Status.UNREADABLE
    assert results[0].current is None


def test_unexpected_exception_propagates_not_swallowed(tmp_path):
    """run_check isolates the *expected* device-failure modes only. An unexpected
    exception is a bug and must propagate to the CLI's top-level handler, not be
    hidden as UNREADABLE. If someone broadens the except to bare Exception, this
    fails — and the CLI's error path would silently become dead code."""
    with pytest.raises(ValueError, match="a bug"):
        run_check(
            devices=[device()],
            index=index_from(tmp_path, YAML_WITH_FIRMWARE),
            read_version=exploding_reader,
        )


def test_one_failing_device_does_not_hide_others(tmp_path):
    def flaky(dev, _entry):
        if dev.product_id == 0x0576:
            raise DriverError("nope")
        return Version.parse("1.04.00")

    results = run_check(
        devices=[device(), device(pid=0x0001)],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=flaky,
    )
    assert len(results) == 2
    assert {r.status for r in results} == {Status.UNREADABLE, Status.UNKNOWN_DEVICE}


YAML_WITH_BOOTLOADER_ID = """
schema_version: 1
devices:
  - name: "Razer Test Headset"
    usb_id: "1532:0576"
    driver: kraken
    trust: untested
    bootloader_usb_id: "1532:0577"
    firmware: []
"""


def reader_must_not_run(_device, _entry):
    # Named distinctly from exploding_reader (already defined for the propagation
    # test) to avoid silently redefining it in this same module.
    raise AssertionError("must not query a device that is in bootloader mode")


def test_device_matching_bootloader_id_reports_in_bootloader(tmp_path):
    results = run_check(
        devices=[device(pid=0x0577)],
        index=index_from(tmp_path, YAML_WITH_BOOTLOADER_ID),
        read_version=reader_must_not_run,
    )
    assert results[0].status is Status.IN_BOOTLOADER
    assert results[0].entry.name == "Razer Test Headset"


def test_generic_razer_bootloader_id_detected_without_index_entry(tmp_path):
    results = run_check(
        devices=[device(pid=0x110D)],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=reader_must_not_run,
    )
    assert results[0].status is Status.IN_BOOTLOADER


def test_vendor_declared_bootloader_id_110e_detected_without_index_entry(tmp_path):
    """A device stranded at `1532:110E` must report IN BOOTLOADER, not unknown.

    This is the end-to-end consequence of the PID in `GENERIC_BOOTLOADER_IDS`.
    `110E` is what Razer's own updaters declare for both of this project's
    flashable devices, and neither carries a `bootloader_usb_id` in the index
    (vendor-declared, never observed), so nothing else can identify it. Reporting
    `unknown device` here would be the worst possible message at the worst
    possible moment -- it is exactly the situation `recover` exists for.
    """
    results = run_check(
        devices=[device(pid=0x110E)],
        index=index_from(tmp_path, YAML_WITH_FIRMWARE),
        read_version=reader_must_not_run,
    )
    assert results[0].status is Status.IN_BOOTLOADER
    assert "bootloader" in results[0].detail


def test_layered_reader_prefers_openrazer_over_hidraw(monkeypatch, tmp_path):
    """When OpenRazer can supply the version, the layered reader uses it and does
    NOT fall through to a direct hidraw read."""
    from razerfw.core import session

    monkeypatch.setattr(session, "firmware_from_dbus", lambda dev: None)
    monkeypatch.setattr(session, "firmware_from_sysfs", lambda dev: Version.parse("3.01"))

    def hidraw_must_not_run(dev, ent):
        raise AssertionError("hidraw must not be reached when OpenRazer answered")

    monkeypatch.setattr(session, "read_version_over_hidraw", hidraw_must_not_run)
    assert session.read_version_layered(device(), ENTRY) == Version.parse("3.01")


def test_layered_reader_falls_back_to_hidraw_when_openrazer_silent(monkeypatch):
    """When OpenRazer can't help (returns None), fall through to the hidraw read."""
    from razerfw.core import session

    monkeypatch.setattr(session, "firmware_from_dbus", lambda dev: None)
    monkeypatch.setattr(session, "firmware_from_sysfs", lambda dev: None)
    monkeypatch.setattr(session, "read_version_over_hidraw", lambda dev, ent: Version.parse("1.00"))
    assert session.read_version_layered(device(), ENTRY) == Version.parse("1.00")


def test_read_version_over_hidraw_wires_driver_and_transport(tmp_path, monkeypatch):
    """The real production reader: index driver-name -> driver class -> transport
    -> parsed Version. Bypassed by every other test's injected reader, so pin it."""
    from razerfw.core.session import read_version_over_hidraw
    from razerfw.transport.base import FakeTransport

    response = bytes([0x04, 0x02, 0x05]) + bytes(34)  # Kraken input report: report_id, major=0x02, minor=0x05
    fake = FakeTransport(input_reports=[response])
    # HidrawTransport(path) is used as a context manager in read_version_over_hidraw;
    # FakeTransport already supports the context-manager protocol.
    monkeypatch.setattr("razerfw.core.session.HidrawTransport", lambda path: fake)

    index = index_from(tmp_path, YAML_NO_FIRMWARE)  # its device is 1532:0576, driver kraken
    entry = index.devices[0]
    version = read_version_over_hidraw(device(0x0576), entry)
    assert version == Version.parse("2.5")


def test_read_version_over_hidraw_raises_transport_error_with_no_hidraw_node(tmp_path):
    """A device with no hidraw node at all (e.g. the real BlackShark 1532:0577 on
    this machine, exposed only over its control endpoint) must raise
    TransportError -- which run_check already catches and turns into an
    UNREADABLE row -- rather than crashing with a bare TypeError from
    os.open(None, ...)."""
    from razerfw.core.session import read_version_over_hidraw
    from razerfw.transport.base import TransportError

    index = index_from(tmp_path, YAML_NO_FIRMWARE)
    entry = index.devices[0]
    no_hidraw = DetectedDevice(0x1532, 0x0576, "Razer", hidraw_path=None)
    with pytest.raises(TransportError):
        read_version_over_hidraw(no_hidraw, entry)


def test_run_check_reports_unreadable_not_crash_with_no_hidraw_node(tmp_path, monkeypatch):
    """End-to-end regression for the live crash: a device with hidraw_path=None
    and no OpenRazer source available must come back as UNREADABLE, not blow up
    run_check for every device behind it."""
    monkeypatch.setattr(session_module, "firmware_from_dbus", lambda dev: None)
    monkeypatch.setattr(session_module, "firmware_from_sysfs", lambda dev: None)
    no_hidraw = DetectedDevice(0x1532, 0x0576, "Razer", hidraw_path=None)
    results = run_check(
        devices=[no_hidraw],
        index=index_from(tmp_path, YAML_NO_FIRMWARE),
        read_version=session_module.read_version_layered,
    )
    assert results[0].status is Status.UNREADABLE


def test_hidraw_read_passes_the_entrys_transaction_id_to_the_driver(monkeypatch):
    """The transaction ID is index data; it must reach the driver constructor."""
    from razerfw.transport.base import FakeTransport

    seen = {}

    class RecordingDriver:
        def __init__(self, transport, transaction_id=None):
            seen["transaction_id"] = transaction_id

        def read_version(self):
            return Version.parse("1.0")

    monkeypatch.setattr(session_module, "driver_for", lambda _name: RecordingDriver)
    monkeypatch.setattr(session_module, "HidrawTransport", lambda _path: FakeTransport())

    entry = IndexEntry(
        name="Test Mouse",
        usb_id="1532:009c",
        driver="standard",
        trust=Trust.UNTESTED,
        bootloader_usb_id=None,
        notes="",
        firmware=(),
        transaction_id=0x1F,
    )
    assert session_module.read_version_over_hidraw(
        device(0x009C), entry
    ) == Version.parse("1.0")
    assert seen["transaction_id"] == 0x1F


def test_layered_reader_prefers_dbus(monkeypatch):
    monkeypatch.setattr(session_module, "firmware_from_dbus", lambda d: Version.parse("3.0"))
    monkeypatch.setattr(session_module, "firmware_from_sysfs", lambda d: Version.parse("2.0"))
    monkeypatch.setattr(session_module, "read_version_over_hidraw", lambda d, e: Version.parse("1.0"))
    assert session_module.read_version_layered(DEVICE, ENTRY) == Version.parse("3.0")


def test_layered_reader_falls_to_sysfs_when_dbus_absent(monkeypatch):
    monkeypatch.setattr(session_module, "firmware_from_dbus", lambda d: None)
    monkeypatch.setattr(session_module, "firmware_from_sysfs", lambda d: Version.parse("2.0"))
    monkeypatch.setattr(session_module, "read_version_over_hidraw", lambda d, e: Version.parse("1.0"))
    assert session_module.read_version_layered(DEVICE, ENTRY) == Version.parse("2.0")


def test_layered_reader_falls_to_direct_when_openrazer_absent(monkeypatch):
    monkeypatch.setattr(session_module, "firmware_from_dbus", lambda d: None)
    monkeypatch.setattr(session_module, "firmware_from_sysfs", lambda d: None)
    monkeypatch.setattr(session_module, "read_version_over_hidraw", lambda d, e: Version.parse("1.0"))
    assert session_module.read_version_layered(DEVICE, ENTRY) == Version.parse("1.0")


def test_run_extract_downloads_then_extracts(tmp_path):
    from razerfw.core.session import run_extract
    from razerfw.index.schema import Blob, FirmwareRelease

    release = FirmwareRelease(
        version=Version.parse("1.0.0"),
        url="https://x.invalid/a.exe",
        sha256="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        blobs=(Blob(role="headset", path="Resources/h.bin", sha256="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),),
    )
    calls = {}

    def fake_download(url, sha, cache_dir):
        calls["download"] = (url, sha)
        return tmp_path / "a.exe"

    def fake_extract(exe, dest, blobs):
        calls["extract"] = (exe, [b.role for b in blobs])
        return [(blobs[0], dest / "Resources/h.bin")]

    result = run_extract(
        release, cache_dir=tmp_path, download=fake_download, extract=fake_extract
    )
    assert calls["download"] == ("https://x.invalid/a.exe", "aa" * 32)
    assert calls["extract"][1] == ["headset"]
    assert result[0][0].role == "headset"


# The phase-2 `run_update` stub that used to be tested here is gone; the real
# one lives in `core/update.py` and is tested in tests/core/test_update.py.
