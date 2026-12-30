"""Model the wired mouse on the shared bootloader, including interrupted writes."""

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from razerfw.cli.main import load_shipped_index
from razerfw.core.bootloader import wait_for_bootloader
from razerfw.core.flash import FlashError
from razerfw.core.payload import PayloadError, select_usb_blob
from razerfw.core.recover import RecoverError, run_recover
from razerfw.core.update import UpdateError, run_update
from razerfw.drivers.base import DriverError
from razerfw.drivers.registry import driver_for
from razerfw.index.resolver import resolve_bootloader
from tests.core.test_flash_end_to_end import device, noop, wiring
from tests.fakes.fake_bootloader import FakeBootloader, Mode

MOUSE = "1532:00aa"


def target():
    index = load_shipped_index()
    return index, next(e for e in index.devices if e.usb_id == MOUSE)


def test_shared_pid_and_slot_one_are_not_mouse_identity():
    index, entry = target()
    assert resolve_bootloader(index, device(0x110E)) is None
    (blob,) = entry.latest.blobs
    for wrong in (replace(blob, line_key="Dev1FWLine"), replace(blob, start_address=0)):
        with pytest.raises(PayloadError):
            select_usb_blob(entry, (wrong,))


@pytest.mark.parametrize(
    "pid,expected", [(0x02A2, MOUSE), (0x00AB, MOUSE), (0x00AA, None)]
)
def test_wrong_or_missing_target_never_erases(tmp_path, pid, expected):
    fake = FakeBootloader(application_pid=pid, mode=Mode.BOOTLOADER)
    args = wiring(tmp_path, fake)
    args["index"], _ = target()
    with pytest.raises(RecoverError, match="expected|expect-device"):
        run_recover(
            **args,
            expected_usb_id=expected,
            allow_untested=True,
            confirm=True,
            open_driver=lambda d, e: driver_for(e.driver)(fake, sleep=noop),
        )
    assert fake.erased is None


@pytest.mark.parametrize("official", [False, True])
def test_interrupted_update_and_full_recovery(tmp_path, monkeypatch, official):
    index, entry = target()
    release = entry.latest
    (blob,) = release.blobs
    if official:
        path = (
            Path.home()
            / ".cache/razerfw"
            / f"{release.sha256}.extracted/razerfw-mouse.bin"
        )
        if not path.exists():
            pytest.skip("optional cached vendor image")
        image = path.read_bytes()
    else:
        image = bytes(i % 251 for i in range(151692))
        blob = replace(blob, sha256=hashlib.sha256(image).hexdigest())
        entry = replace(entry, firmware=(replace(release, blobs=(blob,)),))
        index = replace(
            index,
            devices=tuple(entry if e.usb_id == MOUSE else e for e in index.devices),
        )

    fake = FakeBootloader(application_pid=0xAA, version=(1, 1, 0))
    driver = driver_for(entry.driver)(
        fake, transaction_id=entry.transaction_id, sleep=noop
    )
    args = wiring(tmp_path, fake, image=image)
    args.update(
        index=index,
        confirm=True,
        allow_untested=True,
        detect=lambda: [device(0x110E if fake.mode is Mode.BOOTLOADER else 0xAA)],
        read_version=lambda d, e: driver.read_version(),
    )

    def recover(**kwargs):
        return run_recover(
            open_driver=lambda d, e: driver_for(e.driver)(fake, sleep=noop),
            wait_flashable=lambda *a, **k: device(0xAA),
            **kwargs,
        )

    def update(**overrides):
        return run_update(
            **(args | overrides),
            device=device(0xAA),
            entry=entry,
            enter=lambda d, e: driver.enter_bootloader(),
            wait_bootloader=lambda **kw: wait_for_bootloader(sleep=noop, **kw),
            recover=recover,
        )

    assert not update(confirm=False).flashed
    with pytest.raises(UpdateError, match="existing bootloader"):
        update(detect=lambda: [device(0xAA), device(0x110E)])
    assert not fake.entered

    cls = driver_for("ornata")
    program = cls.program

    def interrupt(self, address, chunk):
        if address == 0x27080:
            raise DriverError("link down")
        program(self, address, chunk)

    with monkeypatch.context() as patch:
        patch.setattr(cls, "program", interrupt)
        with pytest.raises(FlashError, match="link down"):
            update()
    assert fake.mode is Mode.BOOTLOADER and not fake.exited
    assert len(fake.memory) == 2
    fake.version = (2, 0, 3)
    assert recover(**args, expected_usb_id=MOUSE).flashed
    assert fake.erased == (0x27000, 0x4C08C)
    assert len(fake.memory) == 2371 and len(fake.memory[0x4C080]) == 12
    assert fake.image() == image and fake.exited

    # A verified transfer alone cannot confirm the running firmware.
    fake.version = (1, 1, 0)
    with pytest.raises(RecoverError, match="version unconfirmed"):
        update()
