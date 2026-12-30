"""Razer's DFU (bootloader-mode) protocol, as spoken by the Ornata V3 X.

Reversed statically from `FWUpdaterDLL.dll`; see
`docs/re/ornata-v3-x-updater.md`, "The flash protocol". **No byte here has been
observed on a wire.** The flash core is byte-identical between Razer's 2022 and
2025 builds, so `docs/re/razer-mouse-flash-protocol.md` is the reference for
anything this module does not restate.

Application mode and bootloader mode share the same 91-byte feature-report
framing and differ only in `command_class` (`0x00` vs `0x10`) and in the USB
PID. That is why this subclasses `StandardDriver` rather than replacing it: the
version read is unchanged, and only the flash commands are new.

⚠ **This module can now enter the bootloader** (phase 3b stage 2). Stage 1
deliberately shipped without `enter_bootloader` so that recovery existed before
the irreversible command did; that ordering is spent, and `command_class 0x00 /
command_id 0x04` lives here. It is still the most dangerous four bytes in the
project -- read `_BOOTLOADER_MODE` and CLAUDE.md constraint 7 before touching
it. Implementing it does **not** authorise running it: constraint 7 forbids
sending it to any device until the maintainer says otherwise.
"""

from __future__ import annotations

from razerfw.core.version import Version
from razerfw.drivers.base import DriverError
from razerfw.drivers.standard import StandardDriver
from razerfw.transport.base import TransportError
from razerfw.transport.report import RazerReport, describe_status

#: Bootloader/DFU command class. Application commands are `0x00`.
COMMAND_CLASS_DFU = 0x10

COMMAND_ID_ERASE = 0x01
COMMAND_ID_PROGRAM = 0x02
COMMAND_ID_VERIFY = 0x83
COMMAND_ID_EXIT = 0x05
COMMAND_ID_IDENTIFY = 0x80

#: `EnterDeviceMode` is an *application*-mode command, so it carries class
#: `0x00`, not the DFU class above. It is the only command in this module the
#: device answers before it is in the bootloader.
COMMAND_CLASS_APPLICATION = 0x00
COMMAND_ID_ENTER_BOOTLOADER = 0x04

#: `GetFWVersion` -- Razer's own keyboard updater's version read for devtype 2,
#: also application-class. Probed read-only on this exact device, 2026-08-07,
#: 60/60 deterministic (`tools/ornata_version_probe.py`): it returns 8 argument
#: bytes where `StandardDriver`'s `0x81` returns 2, and `arguments[0:2]` are
#: byte-identical between the two -- same field, with the patch byte `0x81`
#: drops. The updater renders `arguments[0..2]` as zero-padded `M.NN.PP`,
#: exactly the index's format.
COMMAND_ID_READ_VERSION = 0x87
_READ_VERSION_DATA_SIZE = 8

#: ⚠ **The single most dangerous byte in razerfw.** It is a module constant, and
#: `enter_bootloader` takes no parameter, on purpose: OpenRazer's
#: `set_device_mode` is the *same* `0x00`/`0x04` command with its mode argument
#: clamped to `0x00`/`0x03`, so this byte is most of what separates a routine
#: call from an irreversible one (CLAUDE.md constraint 7). It must never become
#: a parameter, an index field, a config value, or CLI input -- there is a test
#: that fails if any call site passes a variable. Value confirmed from
#: `FormFWUStep1.EnterBLMode()` calling `EnterDevMode(handle, 1)`.
_BOOTLOADER_MODE = 0x01

#: The vendor's `getrepretry`: how many times to poll for a reply before
#: re-sending. Every command uses 5 except `DFUExit`, which uses 1 because the
#: device reboots and cannot answer.
_POLL_ATTEMPTS = 5
_EXIT_POLL_ATTEMPTS = 1

#: The vendor transact helper's outer loop: the whole command is re-sent this
#: many times before it is called a failure.
#:
#: ⚠ **`enter_bootloader` deliberately does not use it.** It sends the
#: irreversible command exactly once. We cannot tell "the device ignored it"
#: from "the device entered and is no longer answering", and re-sending on that
#: guess is not a decision to make automatically -- the 50-second
#: re-enumeration wait is the real detector. This is a knowing divergence from
#: the DLL, which sends up to three times.
_SEND_ATTEMPTS = 3

#: Every DFU command in the vendor DLL is sent at transaction id `0x00` -- left
#: there by its `memset`, never written. This is NOT the index's
#: `transaction_id`, which describes the *version read* and is `0xff` for this
#: family. Conflating the two would put the wrong byte on the wire.
DFU_TRANSACTION_ID = 0x00

_STATUS_SUCCESSFUL = 0x02
#: The two statuses the vendor's transact helper polls *past* rather than
#: reporting: "not ready" and "busy". Everything else ends the poll.
_STATUS_NOT_READY = 0x00
_STATUS_BUSY = 0x01

#: `DFUProgram` may be answered with this id instead of its own, provided no
#: packets remain. New in the 2025 transport helper -- 2022 rejected any
#: mismatch -- so some device answers a programmed packet this way and Razer
#: added a workaround. Which device, and what `0x06` means, is unknown. Matching
#: strictly on command_id would poll until the retry budget ran out.
_COMMAND_ID_PROGRAM_ACK = 0x06

#: The vendor's `PACKLEN`. Chunks larger than this have no defined encoding --
#: `arguments[0]` is a single length byte and the 91-byte report has room for
#: 5 + 64 argument bytes with the framing intact.
PACKET_LENGTH = 64

#: Wall-clock ceiling for a single `DFUErase`, in seconds.
#:
#: ⚠ **A deliberate divergence from the vendor**, which gives every command the
#: same ~36 ms (3 sends x (2 ms + 5 polls x 2 ms)). Two reasons. First, the
#: conformance argument -- "Razer ships 36 ms and it works" -- was measured on
#: Windows' HID stack; on ours a `DFUExit` blocked EP0 for ~378 ms
#: (`docs/hardware-notes.md`, "The usbfs round-trip"). Second, the costs are not
#: symmetric:
#:
#:     too generous -> a progress bar stalls for a second
#:     too small    -> the erase fails, the device has no image, the tool stops
#:
#: 5.0 s is ~13x the worst DFU-command duration ever observed and ~140x the
#: assumed one -- uncomfortably generous on purpose, because the number it
#: hedges against does not exist yet. The first flash MEASURES it (every command
#: duration goes into the observation record) and that measurement replaces this
#: guess. Erase only: `DFUProgram` and `DFUVerify` keep the vendor's attempt
#: count, because 618 commands on a generous timeout is a slower flash for no
#: evidenced benefit.
#:
#: ⚠ **Any test that drives `erase()` against a transport which never answers
#: within a poll or two must inject `monotonic`.** Left at its real default,
#: the poll spins on `time.monotonic()` for the full 5 s wall-clock -- measured
#: at 1,386,235 iterations in 5.000 s with `sleep` faked to a no-op. This is not
#: hypothetical: it is exactly the mistake commit `119f6d2` exists to undo, in
#: this project's own test suite. See `_dfu_transact` for what `budget_s` does
#: to the send/poll accounting.
_ERASE_BUDGET_S = 5.0


def _echoes_request(response: RazerReport, command_id: int) -> bool:
    """Does this reply answer the command we sent?

    Mirrors the vendor transact helper's matcher, including its one escape
    hatch. Everything must echo exactly, except that a `DFUProgram` (`0x02`) may
    be answered `0x06` when `remaining_packets == 0`.

    The transaction id is part of the match, as it is in the DLL. It costs
    nothing here -- every DFU command goes out at `0x00`, which is also what a
    device that never populates the field would return -- and it is what stops a
    reply meant for something else being read as ours.
    """
    if response.transaction_id != DFU_TRANSACTION_ID:
        return False
    if response.command_class != COMMAND_CLASS_DFU:
        return False
    if response.command_id == command_id:
        return True
    return (
        command_id == COMMAND_ID_PROGRAM
        and response.command_id == _COMMAND_ID_PROGRAM_ACK
        and response.remaining_packets == 0
    )


class OrnataDriver(StandardDriver):
    #: Vendor `delaytime` for the DFU commands, in seconds (2 ms).
    _DFU_DELAY_S = 0.002

    def read_version(self) -> Version:
        """Read the version with `GetFWVersion` (`0x87`), not the base class's
        OpenRazer-compatible `0x81`.

        Overridden here rather than on `StandardDriver` because `0x87` has only
        been observed on this device family -- inventing it elsewhere is exactly
        what this project doesn't do. Rendering all three bytes (`M.NN.PP`) is
        what lets `check` show `2.01.00` instead of `2.0`, and it is genuinely
        more precise: two devices differing only in the patch byte both read as
        `2.0` through `0x81` and would silently compare equal.

        Validation mirrors `StandardDriver.read_version` -- status, command
        echo, and a floor on `data_size` -- with the floor raised from 2 to 3,
        so a short or zero-padded ACK still cannot read as a plausible version.
        """
        request = RazerReport(
            command_class=COMMAND_CLASS_APPLICATION,
            command_id=COMMAND_ID_READ_VERSION,
            data_size=_READ_VERSION_DATA_SIZE,
            # This is a version *read*, like the base class's 0x81 -- not a
            # flash command -- so it carries the index's read transaction id
            # (self.transaction_id), not DFU_TRANSACTION_ID (0x00), which that
            # constant's own comment reserves for the flash path. The probe
            # found this firmware ignores the transaction id on reads (0x87
            # answered identically at 0x00 and 0xff), so either byte works on
            # the wire; this one keeps the read path consistent about which id
            # means what.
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

        if response.status != _STATUS_SUCCESSFUL:
            raise DriverError(
                f"device returned status {response.status:#04x} "
                f"({describe_status(response.status)}), "
                f"expected {_STATUS_SUCCESSFUL:#04x}"
            )
        if (response.command_class, response.command_id) != (
            COMMAND_CLASS_APPLICATION,
            COMMAND_ID_READ_VERSION,
        ):
            raise DriverError(
                "response does not echo the request command "
                f"({response.command_class:#04x}/{response.command_id:#04x})"
            )
        # Raised from 2 (the base class's floor) to 3: an ACK carrying no real
        # payload must not read as a plausible three-part version any more than
        # a two-part one.
        if response.data_size < 3:
            raise DriverError(f"response carried {response.data_size} argument bytes, need 3")

        major, minor, patch = response.arguments[0], response.arguments[1], response.arguments[2]
        parsed = Version.parse(f"{major}.{minor:02d}.{patch:02d}")
        if parsed is None:
            # Unreachable: three ints always parse this way. Kept for symmetry
            # with the base class -- see its comment.
            raise DriverError(f"could not parse version from bytes {major}, {minor}, {patch}")
        return parsed

    def _poll_slots(self, poll_attempts: int, deadline: float | None):
        """Yield once per poll, bounded by an attempt count or a wall clock.

        Two bounding modes rather than one because they answer different
        questions. Ordinary commands keep the vendor's `getrepretry`, which is
        what conformance means here. `DFUErase` is bounded by time, because what
        we actually need to say about it is "wait long enough", and an attempt
        count only says that if you already know how long a poll takes.
        """
        poll = 0
        while True:
            if deadline is None:
                if poll >= poll_attempts:
                    return
            elif self._monotonic() >= deadline:
                return
            yield poll
            poll += 1

    def _dfu_transact(
        self,
        command_id: int,
        data_size: int,
        arguments: bytes = b"",
        poll_attempts: int = _POLL_ATTEMPTS,
        budget_s: float | None = None,
    ) -> RazerReport:
        """Send one DFU command, poll for its reply, and validate it.

        This is the vendor's transact helper, and its shape is load-bearing
        rather than defensive padding. Three things it does that a one-shot
        send/read does not:

        - **`RAZER_CMD_BUSY` means "ask again", not "failed".** The device
          answers `0x01` while it is still working, and a flash erase is not a
          register read -- there is no reason to think it completes inside the
          2 ms delay. This keyboard is already known to answer BUSY to a wait
          that is merely slightly too short (`docs/known-issues.md`), and a
          spurious erase failure would strand a device that was working.
        - **A reply that does not echo the request is ignored, not fatal.** That
          is how the vendor resynchronises when something else is in flight.
        - **The whole command is re-sent up to three times** before it is called
          a failure.

        `poll_attempts` is the vendor's per-command `getrepretry`.

        `budget_s`, set only by `erase`, replaces `poll_attempts` with a
        wall-clock deadline -- see `_ERASE_BUDGET_S`. ⚠ **That deadline is
        computed once and shared across all `_SEND_ATTEMPTS` sends, not reset
        per send.** In practice this means a device that stays BUSY spends the
        whole budget inside the *first* send's poll loop; the second and third
        sends still go out on the wire (each pays its own `_DFU_DELAY_S`
        beforehand) but `_poll_slots` returns immediately for them, so nothing
        ever reads a reply to them. The raised message's "failed after
        `_SEND_ATTEMPTS` attempts" is therefore a count of sends transmitted,
        not of sends that had any chance to be observed -- do not read it as
        three genuine, independent tries.
        """
        request = RazerReport(
            command_class=COMMAND_CLASS_DFU,
            command_id=command_id,
            data_size=data_size,
            arguments=arguments,
            transaction_id=DFU_TRANSACTION_ID,
        )
        packed = request.pack()
        problem = "the device never answered"
        deadline = None if budget_s is None else self._monotonic() + budget_s

        for _send in range(_SEND_ATTEMPTS):
            # The vendor delays *before* the send and before each poll, never
            # after. Reproduced rather than tidied: on a device this fussy about
            # timing, where the wait sits is not a detail.
            self._sleep(self._DFU_DELAY_S)
            try:
                self.transport.send_feature_report(packed)
            except TransportError as exc:
                # Unlike Windows' HidD_SetFeature, a failed HIDIOCSFEATURE is a
                # real error -- no permission, or no device -- and retrying it
                # only delays the report.
                raise DriverError(str(exc)) from exc

            for _poll in self._poll_slots(poll_attempts, deadline):
                self._sleep(self._DFU_DELAY_S)
                try:
                    response = RazerReport.unpack(self.transport.get_feature_report())
                except (TransportError, ValueError):
                    problem = "the device never answered"
                    continue
                if not _echoes_request(response, command_id):
                    continue
                if response.status in (_STATUS_NOT_READY, _STATUS_BUSY):
                    problem = (
                        f"the device stayed busy (status {response.status:#04x}, "
                        f"{describe_status(response.status)})"
                    )
                    continue
                if response.status == _STATUS_SUCCESSFUL:
                    return response
                problem = (
                    f"the device returned status {response.status:#04x} "
                    f"({describe_status(response.status)})"
                )
                break  # any other status ends the poll and re-sends

        raise DriverError(
            f"command {COMMAND_CLASS_DFU:#04x}/{command_id:#04x} failed after "
            f"{_SEND_ATTEMPTS} attempts: {problem}"
        )

    def enter_bootloader(self) -> RazerReport | None:
        """Tell the running firmware to restart in bootloader mode.

        ⚠ **This is the irreversible one.** After it lands the device stops
        being a keyboard, re-enumerates on a different USB PID, and the only way
        back is a completed flash or `DFUExit`. CLAUDE.md constraint 7 forbids
        sending it to any device without the maintainer's explicit say-so;
        nothing about this method existing changes that.

        Takes no argument. The mode byte is `_BOOTLOADER_MODE`, a module
        constant -- see its comment for why that is a safety property rather
        than a style choice.

        **Returns the device's reply, or `None` if it never answered, and never
        raises on either.** A device that has already rebooted into its
        bootloader cannot answer, so silence is the *expected* outcome of a
        successful entry, exactly as with `exit_bootloader`. Razer's own
        `EnterBLMode()` discards the return value entirely and waits on a
        50-second device-arrival timer instead. Success is judged by
        re-enumeration, in `core/bootloader.py` -- never here. The reply is
        returned rather than dropped only so stage 4 can record whether one
        arrived, which is one of the questions the round-trip exists to answer.

        A failure to *send*, on the other hand, is a real error and does raise:
        nothing reached the device, so there is no transition to wait for.
        """
        request = RazerReport(
            command_class=COMMAND_CLASS_APPLICATION,
            command_id=COMMAND_ID_ENTER_BOOTLOADER,
            data_size=2,
            arguments=bytes([_BOOTLOADER_MODE, 0x00]),
            transaction_id=DFU_TRANSACTION_ID,
        )
        try:
            self.transport.send_feature_report(request.pack())
        except TransportError as exc:
            raise DriverError(
                f"could not send the bootloader-entry command: {exc}"
            ) from exc

        # The vendor's `getrepretry` poll, including its habit of ignoring a
        # reply that does not echo the request rather than failing on it: on a
        # device with other traffic in flight that is how it resynchronises.
        for _attempt in range(_POLL_ATTEMPTS):
            self._sleep(self._DFU_DELAY_S)
            try:
                response = RazerReport.unpack(self.transport.get_feature_report())
            except (TransportError, ValueError):
                return None
            if (response.transaction_id, response.command_class, response.command_id) != (
                DFU_TRANSACTION_ID,
                COMMAND_CLASS_APPLICATION,
                COMMAND_ID_ENTER_BOOTLOADER,
            ):
                continue
            if response.status in (_STATUS_NOT_READY, _STATUS_BUSY):
                continue
            return response
        return None

    def erase(self, start: int, end: int) -> None:
        """Erase the flash region [start, end). Addresses are big-endian 32-bit.

        ⚠ Polls against a wall clock (`_ERASE_BUDGET_S`), not an attempt count.
        A test that calls this against a transport which never (or rarely)
        answers must inject `monotonic` -- with the real one, a non-answering
        transport burns a genuine 5 real seconds. See `_ERASE_BUDGET_S`'s
        comment for the measurement and the precedent.
        """
        arguments = start.to_bytes(4, "big") + end.to_bytes(4, "big")
        self._dfu_transact(
            COMMAND_ID_ERASE, data_size=8, arguments=arguments,
            budget_s=_ERASE_BUDGET_S,
        )

    def identify_bootloader(self) -> int:
        """Return the *application* PID this bootloader reports for itself.

        The only identification a `blver 2.0` bootloader offers: there is no
        version to read, because `GetBLFWVERInBootloader` sends nothing on this
        path and can never satisfy its own caller. A flasher must check this
        against the index entry before writing anything.
        """
        response = self._dfu_transact(COMMAND_ID_IDENTIFY, data_size=9)
        if response.data_size < 9:
            raise DriverError("short DFU Identify response")
        return (response.arguments[7] << 8) | response.arguments[8]

    def program(self, address: int, chunk: bytes) -> None:
        """Program one chunk at `address`.

        `data_size` is the literal `8` the vendor sends, not the true argument
        count -- see the module docs and the test for why that is deliberate.
        """
        if len(chunk) > PACKET_LENGTH:
            raise ValueError(
                f"chunk is {len(chunk)} bytes, above the vendor packet length "
                f"of {PACKET_LENGTH}"
            )
        arguments = bytes([len(chunk)]) + address.to_bytes(4, "big") + chunk
        self._dfu_transact(COMMAND_ID_PROGRAM, data_size=8, arguments=arguments)

    def verify_region(self, address: int, length: int) -> bytes:
        """Read back `length` bytes from `address`.

        Named `verify_region` rather than `verify` because `RazerDriver.verify`
        is the whole-image predicate; this is the single-chunk read-back it will
        be built from.

        ⚠ The read-back length is **ours**, not the device's. Razer's DLL copies
        `arguments[0]` bytes -- a device-supplied byte, so up to 255 -- out of a
        91-byte stack frame and into a buffer its managed caller sized at 64.
        That overruns both. We ignore the echoed length entirely.
        """
        if length > PACKET_LENGTH:
            raise ValueError(
                f"length is {length} bytes, above the vendor packet length "
                f"of {PACKET_LENGTH}"
            )
        arguments = bytes([length]) + address.to_bytes(4, "big")
        response = self._dfu_transact(COMMAND_ID_VERIFY, data_size=5, arguments=arguments)
        return response.arguments[5 : 5 + length]

    def exit_bootloader(self) -> RazerReport | None:
        """Leave bootloader mode and jump to the application firmware.

        **Never raises.** The device reboots as it processes this and cannot
        answer -- which is why the vendor polls exactly once here. Treating the
        silence, or a garbage reply from a half-rebooted device, as a failure
        would report a successful flash as failed and invite a retry that erases
        working firmware. Success is judged by re-enumeration, in
        `core/bootloader.py`, never by this call.

        It does not go through `_dfu_transact` because that polls, re-sends and
        raises -- all three wrong here. `getrepretry = 1` is the vendor's own
        statement that it does not expect an answer.

        Returns the reply if one arrived, or `None`, symmetrically with
        `enter_bootloader` and for the same reason: **whether `DFUExit` answers
        at all is one of the things the round-trip exists to find out**, and it
        has never been observed. It is never a gate.
        """
        request = RazerReport(
            command_class=COMMAND_CLASS_DFU,
            command_id=COMMAND_ID_EXIT,
            data_size=0,
            transaction_id=DFU_TRANSACTION_ID,
        )
        try:
            self._sleep(self._DFU_DELAY_S)
            self.transport.send_feature_report(request.pack())
            for _poll in range(_EXIT_POLL_ATTEMPTS):
                self._sleep(self._DFU_DELAY_S)
                return RazerReport.unpack(self.transport.get_feature_report())
        except (TransportError, ValueError):
            return None
        return None
