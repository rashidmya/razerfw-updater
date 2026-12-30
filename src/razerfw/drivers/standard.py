"""Driver for device families that speak Razer's standard 90-byte report.

Mice, keyboards, and most non-Kraken devices answer command_class 0x00 /
command_id 0x81 with the running firmware version in the first two argument
bytes. Families differ in two things: the transaction ID they expect (0x1f /
0x3f / 0xff) and the delay they need between the two halves of the exchange.
Only the transaction ID is index-driven today, so a new device on the same
delay tier is an index entry with no code change, while one on another tier
also needs `_DELAY_S` to become per-device. See OpenRazer's
`driver/razermouse_driver.c` and
`docs/superpowers/specs/2026-08-06-razerfw-phase3a-mouse-static-re-design.md`.
"""

from __future__ import annotations

from razerfw.core.version import Version
from razerfw.drivers.base import DriverError, RazerDriver
from razerfw.transport.base import TransportError
from razerfw.transport.report import RazerReport, describe_status

_COMMAND_CLASS = 0x00
_COMMAND_ID = 0x81
_DATA_SIZE = 0x02
#: OpenRazer's RAZER_CMD_SUCCESSFUL.
_STATUS_SUCCESSFUL = 0x02


class StandardDriver(RazerDriver):
    #: Wait between the SET_FEATURE and the GET_FEATURE. OpenRazer's
    #: razermouse_driver.h defines four tiers, not two:
    #:
    #:     RAZER_MOUSE_WAIT_MIN_US                   600  wired / default
    #:     RAZER_NEW_MOUSE_RECEIVER_WAIT_MIN_US    31000  our 1532:009c target
    #:     RAZER_VIPER_MOUSE_RECEIVER_WAIT_MIN_US  59900  Viper Ultimate etc.
    #:     RAZER_ATHERIS_RECEIVER_WAIT_MIN_US     400000  Atheris, Orochi V2
    #:
    #: 31 ms is the tier of the device this driver was written against -- the
    #: DeathAdder V2 X HyperSpeed receiver, 1532:009c. It is emphatically not
    #: an upper bound: the Viper tier needs ~2x it and Atheris ~13x. A slower
    #: device on this delay fails safe rather than silently -- reading too
    #: early returns a stale buffer, which the status/echo checks below reject
    #: as a DriverError instead of reporting a wrong version.
    _DELAY_S = 0.031

    def _query_version(self, command: int, size: int) -> RazerReport:
        request = RazerReport(
            command_class=_COMMAND_CLASS,
            command_id=command,
            data_size=size,
            transaction_id=self.transaction_id,
        )
        try:
            self.transport.send_feature_report(request.pack())
            self._sleep(self._DELAY_S)
            raw = self.transport.get_feature_report()
        except TransportError as exc:
            raise DriverError(str(exc)) from exc

        try:
            response = RazerReport.unpack(raw)
        except ValueError as exc:
            raise DriverError(str(exc)) from exc

        # We deliberately do not verify the response checksum or
        # remaining_packets. OpenRazer's razer_get_report() validates only
        # command_class, command_id and status on the way back, and we have no
        # hardware evidence that Razer devices populate the response CRC
        # correctly -- a check we cannot validate risks rejecting good reads.
        # Revisit if a device is ever seen returning a sane one.
        if response.status != _STATUS_SUCCESSFUL:
            raise DriverError(
                f"device returned status {response.status:#04x} "
                f"({describe_status(response.status)}), "
                f"expected {_STATUS_SUCCESSFUL:#04x}"
            )
        if (response.command_class, response.command_id) != (_COMMAND_CLASS, command):
            raise DriverError(
                "response does not echo the request command "
                f"({response.command_class:#04x}/{response.command_id:#04x})"
            )
        return response

    def read_version(self) -> Version:
        response = self._query_version(_COMMAND_ID, _DATA_SIZE)
        # unpack() zero-pads arguments to 80 bytes, so without this an ACK
        # carrying no payload would read as firmware "0.0" -- a device error
        # dressed up as a plausible version that `check` would call outdated.
        if response.data_size < 2:
            raise DriverError(f"response carried {response.data_size} argument bytes, need 2")

        major, minor = response.arguments[0], response.arguments[1]
        parsed = Version.parse(f"{major}.{minor}")
        if parsed is None:
            # Unreachable: two ints always parse. Kept for symmetry with
            # kraken.py and to keep parse()'s Version|None honest without a
            # cast -- do not burn time trying to cover it.
            raise DriverError(f"could not parse version from bytes {major}, {minor}")
        return parsed


class ExtendedMouseDriver(StandardDriver):
    """Three-component GetFWVersion on the two verified mouse-family targets."""

    def read_version(self) -> Version:
        response = self._query_version(0x87, 8)
        if response.transaction_id != self.transaction_id:
            raise DriverError("version response addressed a different firmware target")
        if response.data_size < 3:
            raise DriverError(f"response carried {response.data_size} argument bytes, need 3")
        major, minor, patch = response.arguments[:3]
        parsed = Version.parse(f"{major}.{minor:02d}.{patch:02d}")
        assert parsed is not None
        return parsed
