import pytest

from importlib.resources import files

from razerfw.drivers.kraken import KrakenDriver
from razerfw.drivers.registry import (
    _DRIVERS,
    UnknownDriverError,
    driver_for,
    supports_bootloader_entry,
)
from razerfw.drivers.standard import StandardDriver
from razerfw.index.schema import _TRANSACTION_ID_REQUIRED, Index


def test_resolves_kraken_by_name():
    assert driver_for("kraken") is KrakenDriver


def test_unknown_driver_name_raises():
    with pytest.raises(UnknownDriverError, match="nosuchdriver"):
        driver_for("nosuchdriver")


def test_error_lists_available_drivers():
    with pytest.raises(UnknownDriverError, match="available drivers"):
        driver_for("nosuchdriver")


def test_standard_driver_is_registered():
    assert driver_for("standard") is StandardDriver


def test_drivers_requiring_a_transaction_id_are_all_registered():
    """The index names required-transaction-id drivers by string because it
    cannot import drivers/ (layering). This catches a rename drifting apart.

    Do not "fix" the duplication by importing drivers/ into index/ — the index
    must stay loadable without the driver layer. This test is the seam."""
    assert _TRANSACTION_ID_REQUIRED <= set(_DRIVERS)


def test_every_shipped_driver_name_resolves():
    """Every `driver:` in the shipped index must map to a real driver, or `check`
    would raise UnknownDriverError at runtime instead of at test time. Catches a
    typo like `driver: krakn` in devices.yaml."""
    index = Index.load(files("razerfw.index").joinpath("devices.yaml"))
    for entry in index.devices:
        assert driver_for(entry.driver) is not None


def test_ornata_driver_is_registered():
    """The index entry for 1532:02a2 names it, so an unregistered name would
    make `check` fail on a device that reads fine today."""
    from razerfw.drivers.ornata import OrnataDriver
    from razerfw.drivers.registry import driver_for

    assert driver_for("ornata") is OrnataDriver


def test_the_shipped_ornata_entry_uses_the_ornata_driver():
    """Recovery needs the DFU commands, and StandardDriver does not have them."""
    from razerfw.cli.main import load_shipped_index

    entry = [e for e in load_shipped_index().devices if e.usb_id == "1532:02a2"][0]
    assert entry.driver == "ornata"


# --- supports_bootloader_entry: the gate both write commands share ---


def test_only_ornata_and_basilisk_have_a_flash_path():
    """The whole safety claim in one line. If a future driver overrides
    `enter_bootloader` this test fails, which is correct: adding a write path
    for a family is a maintainer decision (CLAUDE.md constraint 7), not
    something that should land quietly on the back of a refactor."""
    flashable = {name for name in _DRIVERS if supports_bootloader_entry(name)}
    assert flashable == {"ornata", "basilisk"}


def test_an_unknown_driver_name_has_no_flash_path():
    """Fails closed. A name the registry cannot resolve is not a family with a
    reversed protocol, and both write paths must treat it as refused rather
    than propagate UnknownDriverError from a safety check."""
    assert supports_bootloader_entry("nosuchdriver") is False


def test_the_shipped_standard_and_kraken_entries_have_no_flash_path():
    """Read against the real shipped index rather than a fixture: this is the
    property that keeps `update` *and* `recover` off the DeathAdder receiver
    (`standard`) and the BlackShark (`kraken`), which share bootloader PID
    1532:110e with the one keyboard that does flash."""
    index = Index.load(files("razerfw.index").joinpath("devices.yaml"))
    unflashable = {
        entry.usb_id for entry in index.devices
        if not supports_bootloader_entry(entry.driver)
    }
    assert unflashable == {"1532:0576", "1532:0577", "1532:009c", "1532:00b3"}
