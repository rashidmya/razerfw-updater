"""razerfw command line interface.

`check` is read-only and does no network I/O. `extract` downloads and
unpacks a firmware blob (network, no device I/O). `index verify`
re-checks the shipped device index and writes to nothing; it reaches
the network only with --network and a device only with --device.
`contribute` generates an index entry for a device razerfw does not
know: it reads one firmware version off the device to verify the
driver and transaction id you supply, and writes nothing to it.
`update` and `recover` are the write path: both are dry runs by
default and write only behind `--confirm-flash`.

WARNING: flashing firmware can permanently brick a device. Exactly one
device has a flash proven on real hardware -- the Razer Ornata V3 X
(1532:02a2). Every other indexed device is marked untested and is
refused unless you pass --allow-untested. On those you are the first
person to run a reverse-engineered protocol against that hardware, and
recovery from a failed flash has never been exercised.
"""

# ⚠ The docstring above IS the top-level `--help` text, and it is printed
# verbatim -- `main` sets `RawDescriptionHelpFormatter` on every parser. Keep
# every line of it, and of every `description=` below, under 76 columns, and
# keep the blank lines between paragraphs. Under argparse's default formatter
# all of that whitespace was collapsed into one block and the WARNING sentence
# landed mid-paragraph, which is where safety text goes to be skimmed past.

from __future__ import annotations

import argparse
import functools
import os
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version
from importlib.resources import files
from pathlib import Path

from razerfw.core.detect import detect_devices
from razerfw.core.lock import LockError
from razerfw.core.select import SELECTOR_FORMS, SelectionError, select_device
from razerfw.core.session import CheckResult, Status, read_version_over_hidraw, run_check
from razerfw.index.schema import Index, IndexError_

EXIT_OK = 0
EXIT_OUTDATED = 1
EXIT_NO_DEVICES = 2
EXIT_ERROR = 3
EXIT_ATTENTION = 4  # a device is unreadable or stranded in bootloader mode


def _version_string() -> str:
    # An uninstalled tree (running from a checkout without `pip install -e .`)
    # has no distribution metadata; say so rather than crash.
    try:
        return f"razerfw {_package_version('razerfw')}"
    except PackageNotFoundError:
        return "razerfw (not installed)"


_HEADERS = ("DEVICE", "USB ID", "CURRENT", "LATEST", "STATUS")


def load_shipped_index() -> Index:
    return Index.load(files("razerfw.index").joinpath("devices.yaml"))


def format_table(results: list[CheckResult]) -> str:
    if not results:
        return "No Razer devices found."

    rows = [
        (
            result.device.name,
            result.device.usb_id,
            str(result.current) if result.current else "-",
            str(result.latest) if result.latest else "-",
            result.status.value,
        )
        for result in results
    ]

    widths = [max(len(row[i]) for row in (_HEADERS, *rows)) for i in range(len(_HEADERS))]
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(_HEADERS)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    lines.extend("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows)

    notes = [
        f"\n{r.device.usb_id}: {r.detail}" for r in results if r.status is Status.UNREADABLE and r.detail
    ]
    return "\n".join(lines) + "".join(notes)


#: Tail of every "you are stranded, here is the way out" hint.
#:
#: `recover` refuses any family whose flash protocol razerfw has not reversed
#: (`drivers/registry.supports_bootloader_entry`), and **nothing available at
#: hint time can tell which family this is**: bootloader PIDs are shared --
#: `1532:110e` is the Ornata's *and* the DeathAdder receiver's -- and only the
#: bootloader's `identify` reply resolves it, which is device I/O `check` is
#: forbidden to do (constraint 5). So the hint must offer the route without
#: promising it: the alternative, staying silent about the refusal, is telling
#: someone whose keyboard has stopped being a keyboard to run a command that
#: then declines. One constant, shared by all three hint sites (`check`, the
#: `update`-on-a-bootloader redirect, and `index verify --device`), so they
#: cannot drift into making different promises about the same command.
_RECOVER_MAY_REFUSE = (
    " razerfw only drives bootloaders for families whose flash protocol it has "
    "reversed, so `recover` may refuse -- it writes nothing if it does."
)


def _recover_selector(device) -> str:
    """The selector to hand `recover` for a device stranded in its bootloader.

    A device *path* wherever one exists, never the USB id. A bootloader-mode
    device has no hidraw node, and the Ornata and the DeathAdder receiver both
    declare bootloader PID `1532:110e` -- so with two stranded devices the id
    matches both, and `recover` refuses rather than guessing (`core/select.py`
    says exactly this, and README.md tells people to use the usbfs form for
    this case). This hint used to print the id and contradict both.

    `getattr` because `DetectedDevice.usbfs` is deliberately typed `object` to
    keep `core/device.py` free of transport imports. The id remains the last
    resort: a hint naming no device at all would be worse than an ambiguous
    one, and detection can in principle produce a device with neither node.
    """
    node = getattr(device.usbfs, "node", None)
    if node is not None:
        return str(node)
    if device.hidraw_path is not None:
        return str(device.hidraw_path)
    return device.usb_id


def _check() -> int:
    try:
        index = load_shipped_index()
    except IndexError_ as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    results = run_check(devices=detect_devices(), index=index)
    print(format_table(results))

    if not results:
        return EXIT_NO_DEVICES
    stranded = [r for r in results if r.status is Status.IN_BOOTLOADER]
    if stranded:
        print(
            "\nA device is in bootloader mode — a previous flash may have been "
            "interrupted. It may be recoverable: try `razerfw recover "
            f"{_recover_selector(stranded[0].device)}`.{_RECOVER_MAY_REFUSE}",
            file=sys.stderr,
        )
    unknown = [r for r in results if r.status is Status.UNKNOWN_DEVICE]
    if unknown:
        # Unlike the bootloader hint above, which only ever names the first
        # stranded device (`_recover_selector`'s docstring explains why: shared
        # bootloader PIDs make a selector genuinely ambiguous across more than
        # one device), each `contribute` command here is fully self-contained
        # per device -- there is no ambiguity to hide behind, so every unknown
        # device is named. Capped so a machine with many unindexed devices
        # doesn't dump a wall of near-identical command lines.
        _MAX_UNKNOWN_HINTS = 5
        for r in unknown[:_MAX_UNKNOWN_HINTS]:
            device = r.device
            print(
                f"\n{device.usb_id} is not in the device index. Run `razerfw "
                f"contribute --device {device.usb_id} --driver <name> "
                "--transaction-id 0xNN` to generate a verified entry for it — "
                "see CONTRIBUTING.md.",
                file=sys.stderr,
            )
        if len(unknown) > _MAX_UNKNOWN_HINTS:
            print(
                f"\n...and {len(unknown) - _MAX_UNKNOWN_HINTS} more unknown device(s).",
                file=sys.stderr,
            )
    if any(r.status is Status.OUTDATED for r in results):
        return EXIT_OUTDATED
    if any(r.status in (Status.UNREADABLE, Status.IN_BOOTLOADER) for r in results):
        return EXIT_ATTENTION
    return EXIT_OK


def _extract(selector: str | None) -> int:
    from razerfw.core.session import run_extract
    from razerfw.index.resolver import resolve

    index = load_shipped_index()
    devices = detect_devices()
    if not devices:
        print("No Razer devices found.")
        return EXIT_NO_DEVICES
    try:
        device = select_device(devices, selector)
    except SelectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    entry = resolve(index, device)
    if entry is None or entry.latest is None:
        print(f"{device.usb_id}: no firmware known in the index; nothing to extract.")
        return EXIT_ERROR
    results = run_extract(entry.latest)
    print(f"Extracted {len(results)} blob(s) for {entry.name}:")
    for blob, path in results:
        print(f"  {blob.role}: {path}")
    return EXIT_OK


def _progress_printer():
    def show(done: int, total: int) -> None:
        print(f"\r  writing chunk {done}/{total}", end="", flush=True)
        if done == total:
            print()

    return show


def _report_failure(prefix: str, exc: Exception) -> None:
    """Print a write-command failure and, if the failing exception carries
    one, the path to the observation record.

    A `FlashError`/`DriverError` raised from inside `write_image` reaches here
    without ever producing a `RecoverResult`/`UpdateResult` -- the write
    sequence failed before there was a result to return -- so the record path
    travels as an attribute on the exception itself (set in
    `core/recover.py`'s failure handler) rather than through a return value.
    `getattr(..., None)` because most failures (a bad index entry, a locked
    device, a preflight refusal) happen before any `Recorder` exists at all,
    and for those there really is nothing to point at.
    """
    print(f"{prefix}: {exc}", file=sys.stderr)
    record_path = getattr(exc, "record_path", None)
    if record_path is not None:
        print(f"\nObservations: {record_path}", file=sys.stderr)


def _update(args) -> int:
    """Enter the bootloader and flash. Writes only behind `--confirm-flash`.

    ⚠ This path has run successfully against exactly one device, the Ornata V3 X
    (2026-08-08). CLAUDE.md constraint 7 still forbids running it against the
    DeathAdder receiver (`1532:009c`) or the BlackShark without a fresh
    maintainer decision. `--confirm-flash` guards against accident; the trust
    tier and `--allow-untested` are what encode "has anyone proven this device".
    """
    from razerfw.core import update as update_module
    from razerfw.core.flash import FlashError
    from razerfw.core.recover import RecoverError
    from razerfw.drivers.base import DriverError
    from razerfw.index.resolver import is_bootloader_id, resolve, resolve_bootloader
    from razerfw.openrazer.sysfs import battery_from_sysfs

    index = load_shipped_index()
    devices = detect_devices()
    if not devices:
        print("No Razer devices found.")
        return EXIT_NO_DEVICES
    try:
        device = select_device(devices, args.selector)
    except SelectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    # Checked here as well as in run_update, because a bootloader-mode device
    # does not resolve to an index entry and would otherwise be reported as
    # "no firmware known" -- the least useful thing to say to someone whose
    # keyboard has stopped being a keyboard.
    if is_bootloader_id(device.usb_id) or resolve_bootloader(index, device) is not None:
        print(
            f"{device.usb_id}: this device is already in bootloader mode. "
            "Try `razerfw recover` — `update` cannot enter a bootloader from a "
            f"bootloader.{_RECOVER_MAY_REFUSE}",
            file=sys.stderr,
        )
        return EXIT_ATTENTION

    entry = resolve(index, device)
    if entry is None or entry.latest is None:
        print(f"{device.usb_id}: no firmware known in the index; nothing to flash.")
        return EXIT_ERROR

    if args.confirm_flash:
        print("WARNING: flashing firmware can brick your device.")

    try:
        result = update_module.run_update(
            index, device, entry,
            allow_untested=args.allow_untested,
            confirm=args.confirm_flash,
            battery_percent=battery_from_sysfs(device),
            progress=_progress_printer() if args.confirm_flash else None,
        )
    except (update_module.UpdateError, RecoverError, LockError) as exc:
        print(f"update: {exc}", file=sys.stderr)
        return EXIT_ATTENTION
    except (FlashError, DriverError) as exc:
        # `update` delegates the actual write to `recover` (see
        # core/update.py's module docstring), so a write-sequence failure
        # surfaces here as the same exception `recover` would raise -- and
        # `update` is the natural entry point for a *first* real flash, since
        # the device starts in application mode. Without this the operator is
        # never told where the observation record went on exactly the run
        # where it matters most.
        _report_failure("update", exc)
        return EXIT_ATTENTION

    if result.blocks:
        print("Preflight blocked the update:")
        for reason in result.blocks:
            print(f"  - {reason}")
        return EXIT_ATTENTION
    print(result.message)
    # `None` on a dry run -- no `Recorder` is opened until `--confirm-flash`,
    # so there is nothing to point at.
    if result.record_path is not None:
        print(f"\nObservations: {result.record_path}")
    return EXIT_OK


def _recover(args) -> int:
    """Re-drive a flash on a device already in bootloader mode.

    Recovery ships before flashing (phase 3b), so this is the first razerfw
    command that can write to a device -- and only behind `--confirm-flash`.
    Without it, every step runs except the write.
    """
    from razerfw.core import recover as recover_module
    from razerfw.core.flash import FlashError
    from razerfw.drivers.base import DriverError

    index = load_shipped_index()

    try:
        result = recover_module.run_recover(
            expected_usb_id=args.expect_device,
            index=index,
            allow_untested=args.allow_untested,
            confirm=args.confirm_flash,
            selector=args.selector,
            progress=_progress_printer() if args.confirm_flash else None,
        )
    except (recover_module.RecoverError, LockError) as exc:
        print(f"recover: {exc}", file=sys.stderr)
        return EXIT_ATTENTION
    except (FlashError, DriverError) as exc:
        # Unlike RecoverError/LockError (a refusal before anything is
        # written), this is a write sequence that actually started and then
        # failed -- exactly the run where the observation record matters
        # most, and the exception carries its path (see
        # core/recover.py's failure handler).
        _report_failure("recover", exc)
        return EXIT_ATTENTION

    print(result.message)
    # `None` on a dry run -- no `Recorder` is opened until `--confirm-flash`,
    # so there is nothing to point at.
    if result.record_path is not None:
        print(f"\nObservations: {result.record_path}")
    return EXIT_OK


def _roundtrip(args) -> int:
    """Enter the bootloader, identify, and come back out. Erases nothing.

    ⚠ Requires the maintainer's D2. The flag is spelled out in full, distinct
    from `update`/`recover`'s `--confirm-flash` past the shared `--confirm-`
    stem, so it cannot be reached by fat-fingering the flash path or by shell
    history. ⚠ Each subcommand's parser only ever offering one flag beginning
    with `--confirm` is NOT what keeps a short typo from reaching it -- an
    abbreviation like `--confirm-b` or even `--c` would still resolve to it
    unambiguously under argparse's default `allow_abbrev=True`, which is
    exactly the hole a previous version of this comment missed for
    `--confirm-flash`. What actually closes it is `allow_abbrev=False`, set on
    every parser and subparser in `main()`.
    """
    from razerfw.core import roundtrip as roundtrip_module

    # `--pause-in-bootloader` without `--confirm-bootloader-entry` is a dry
    # run that enters nothing -- there is nothing to pause *in*. Accepting it
    # silently would teach the operator a flag that does nothing on exactly
    # the kind of rehearsal run this tool otherwise goes out of its way to
    # make trustworthy; reject it before anything else runs.
    if args.pause_in_bootloader and not args.confirm_bootloader_entry:
        print(
            "error: --pause-in-bootloader requires --confirm-bootloader-entry "
            "-- a dry run enters nothing, so there is nothing to pause in.",
            file=sys.stderr,
        )
        return EXIT_ERROR

    if args.confirm_bootloader_entry:
        print(
            "WARNING: this sends the irreversible bootloader-entry command.\n"
            "It erases nothing, but a device that will not come back out can "
            "only be recovered by a full flash.\n"
            "Read docs/ornata-abort-plan.md first — including the part about "
            "having a second keyboard plugged in.",
            file=sys.stderr,
        )

    try:
        result = roundtrip_module.run_roundtrip(
            index=load_shipped_index(),
            confirm=args.confirm_bootloader_entry,
            selector=args.selector,
            pause=roundtrip_module._pause_for_operator if args.pause_in_bootloader else None,
        )
    except (roundtrip_module.RoundTripError, LockError) as exc:
        print(f"roundtrip: {exc}", file=sys.stderr)
        return EXIT_ATTENTION

    print(f"\nObservations: {result.record_path}")
    if result.entered and not result.returned:
        return EXIT_ATTENTION
    return EXIT_OK


def _parse_transaction_id(text: str) -> int:
    """Parse `--transaction-id`, requiring the `0x` prefix.

    The same rule `devices.yaml` enforces (`schema._transaction_id`) and for
    the same reason: a bare `80` reads as hex 0x80 or as the decimal 80
    depending on who is guessing, and guessing wrong puts a wrong byte on the
    wire, where the only symptom is a device that never answers. Accepting a
    bare `1f` here would also mean the CLI and the file it writes disagreed
    about their own format.

    The message is the whole point of this function existing rather than an
    inline `int(text, 16)`: the person reading it is contributing their first
    device and has no other source for what shape this argument takes.
    """
    hint = (
        "--transaction-id must be a 0x-prefixed hex byte like 0x1f; got "
        f"{text!r}. The 0x is required so the base is unambiguous -- a bare "
        "'80' could be 0x80 or the decimal 80, and the wrong byte means the "
        "device never answers. Take the value from OpenRazer's driver for "
        "your device's family (0x1f and 0xff are the common ones); "
        "CONTRIBUTING.md says where to look."
    )
    if not text.lower().startswith("0x"):
        raise ValueError(hint)
    try:
        value = int(text, 16)
    except ValueError:
        raise ValueError(hint) from None
    # Separate from the parse so an in-band-but-too-big `0x1ff` is told it is
    # out of range rather than lumped in with garbage -- same split as the
    # index parser makes.
    if not 0x00 <= value <= 0xFF:
        raise ValueError(
            f"--transaction-id {text!r} (= {value}) is out of range: it is a "
            "single byte, 0x00 to 0xff, like 0x1f."
        )
    return value


def _run_contribute(args, devices):
    """Seam for tests; builds run_contribute's inputs from parsed args."""
    from razerfw.core.contribute import run_contribute
    from razerfw.fetch.cache import cache_root

    return run_contribute(
        devices=devices, index=load_shipped_index(), selector=args.device,
        driver=args.driver, transaction_id=_parse_transaction_id(args.transaction_id),
        name=args.name, updater_url=args.updater_url,
        updater_version=args.updater_version, draft=args.draft_blobs,
        cache_dir=cache_root(),
    )


def _write_entry(out: Path, entry_yaml: str) -> bool:
    """Write the entry to `-o`, or say why not. True when it landed.

    A failed write must not destroy the entry, which is the whole product of a
    run that may have included a large download: the caller falls back to
    stdout, and the exit code stays EXIT_OK because the contribution succeeded
    and only the filing failed. `-o ~/entries/new.yaml` with no `entries/`
    directory is an ordinary typo, and the top-level guard used to render it as
    `error: [Errno 2] ...`, which reads as a razerfw bug rather than a bad path.
    """
    from razerfw.fetch.cache import restore_owner

    existed = out.exists()
    try:
        out.write_text(entry_yaml)
    except OSError as exc:
        print(
            f"contribute: could not write the entry to {out}: {exc}. "
            "Printing it below instead -- nothing has been lost.",
            file=sys.stderr,
        )
        return False
    # Reading a hidraw node usually needs sudo, so this file is written by root
    # into a directory the contributor owns. Hand it back, or the one file they
    # have to paste from is one they cannot edit.
    restore_owner(out)
    # Overwriting silently is defensible for a CLI, but saying so costs one
    # word and this is the only copy of a previous run's entry.
    note = " (overwrote the existing file)" if existed else ""
    print(f"# entry written to {out}{note}")
    return True


def _contribute(args) -> int:
    """Emit a ready-to-PR index entry for a device the index does not know.

    Read-only on the device: the one exchange it performs is the version read
    that *is* the verification. Every refusal below is the first thing a
    stranger sees of this project, so it is printed as prose and never as a
    traceback.
    """
    from razerfw.core.contribute import ContributeError

    devices = detect_devices()
    if not devices:
        print("No Razer devices found.")
        return EXIT_NO_DEVICES
    try:
        result = _run_contribute(args, devices)
    # `ValueError` is `_parse_transaction_id`'s refusal, raised inside the seam
    # so a monkeypatched `_run_contribute` replaces the argument handling too.
    # It is as much a user-facing refusal as a `ContributeError` and gets the
    # same prose treatment; anything genuinely unexpected still reaches
    # `main`'s top-level guard, which also prints prose rather than a traceback.
    except (ContributeError, ValueError) as exc:
        print(f"contribute: {exc}", file=sys.stderr)
        return EXIT_ERROR

    for message in result.messages:
        print(f"# {message}")
    for warning in result.warnings:
        print(f"contribute: {warning}", file=sys.stderr)
    if not args.output or not _write_entry(Path(args.output), result.entry_yaml):
        print(result.entry_yaml, end="")
    if result.report_path is not None:
        print(f"# inventory report: {result.report_path}")
    print(
        "# Next: paste the entry into src/razerfw/index/devices.yaml, run\n"
        "#   razerfw index verify --network\n"
        "# and open a PR (see CONTRIBUTING.md). Leave trust: untested --\n"
        "# nobody has flashed this device with razerfw yet, and that is what\n"
        "# the tier means."
    )
    return EXIT_OK


#: Where `devices.yaml` lives *in the repository*, for `git show REF:path`.
#: Not derivable from `load_shipped_index()`, which reads the installed
#: package -- and `--changed-since` compares against a commit, not a file.
_INDEX_IN_REPO = "src/razerfw/index/devices.yaml"


def _network_findings(entries):
    """Seam for tests: network-verify these entries against the live CDN.

    The one function in this module that downloads anything, kept separate so
    the whole of `index verify` can be exercised without a network.
    """
    from razerfw.fetch.cache import cache_root
    from razerfw.index.verify import verify_network_entry

    findings = []
    for entry in entries:
        findings.extend(verify_network_entry(entry, cache_dir=cache_root()))
    return findings


def _entries_word(count: int) -> str:
    return "entry" if count == 1 else "entries"


def _summarise(findings, checked: int | None) -> str:
    """One line: how many findings, of what kinds, over how many entries.

    Counted by kind because "6 finding(s)" tells a contributor nothing about
    what to do next, while "2 mismatch, 1 unavailable, 3 not_checked" says
    which of the three it is: fix your pin, re-run, or ignore. The kind is
    printed as its bare `FindingKind` value so a CI job can grep a stable
    token rather than prose. The `0 finding(s)` prefix survives a clean run
    -- that substring is what tells a reader the command ran at all.

    `checked` is None when no entry-scoped pass ran, and the clause is then
    omitted entirely rather than printed as zero. `--device --changed-since`
    on an unchanged index used to end "0 finding(s) in 0 entries checked"
    immediately after reporting a successful live read -- a summary that
    contradicted the line above it, in the direction of claiming less was
    verified than really was.
    """
    from razerfw.index.verify import FindingKind

    line = f"{len(findings)} finding(s)"
    if checked is not None:
        line += f" in {checked} {_entries_word(checked)} checked"
    counts = {kind: sum(1 for f in findings if f.kind is kind) for kind in FindingKind}
    breakdown = ", ".join(f"{n} {kind.value}" for kind, n in counts.items() if n)
    return f"{line}: {breakdown}" if breakdown else line


def _live_read_finding(device, entry):
    """Read the device's version and print it, or return one Finding.

    The kinds differ on purpose. `UnknownDriverError` means the entry names a
    driver that does not exist -- deterministic, always the index's fault, and
    re-running will never help, so `MISMATCH`. A device that did not answer is
    not evidence that anything in the index is wrong: it may be asleep,
    unplugged mid-run, or a node this user may not open, so `UNAVAILABLE`.
    Both fail the run; only the wording and the CI mapping differ.
    """
    from razerfw.drivers.base import DriverError
    from razerfw.drivers.registry import UnknownDriverError
    from razerfw.index.verify import Finding, FindingKind
    from razerfw.transport.base import TransportError

    if device.hidraw_path is None:
        # Checked rather than attempted: `HidrawTransport` would call
        # `os.open(None)` and raise `TypeError`, which the top-level guard
        # renders as a baffling `error:` line. This is not the bootloader
        # case -- `_index_verify` diverts a stranded device before ever
        # getting here -- it is a device Linux `usbhid` never bound, like the
        # BlackShark on this machine, observed 2026-08-09. Not the entry's
        # fault, so UNAVAILABLE.
        return Finding(
            device.usb_id,
            "live read failed: no hidraw node to read from — Linux exposes "
            "this device over its control endpoint only",
            FindingKind.UNAVAILABLE,
        )
    try:
        version = read_version_over_hidraw(device, entry)
    except UnknownDriverError as exc:
        return Finding(device.usb_id, f"live read failed: {exc}", FindingKind.MISMATCH)
    except (DriverError, TransportError) as exc:
        return Finding(device.usb_id, f"live read failed: {exc}", FindingKind.UNAVAILABLE)
    print(f"{device.usb_id}: live read OK, version {version}")
    return None


def _index_verify(args) -> int:
    """Verify index entries: schema always, device/network on request.

    Schema validity is free -- `load_shipped_index()` either parses or raises.
    `--changed-since REF` reads the index as of REF via `git show` and
    restricts device/network checks to entries that differ; CI uses it so an
    unrelated PR never touches Razer's CDN.

    Every expected failure that is *about an entry* becomes a Finding rather
    than an early return, so one bad entry cannot hide the others. Failures
    that are about the invocation itself (an unusable selector, a ref that is
    not there) end the run -- there is nothing left to verify.

    ⚠ A clean run grants nothing. It says the index still matches the vendor's
    bytes; the authorization to write remains the sha256 `core/payload.py`
    checks immediately before device I/O.
    """
    import subprocess
    import tempfile

    from razerfw.index.verify import FindingKind, changed_entries

    try:
        index = load_shipped_index()
    except IndexError_ as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    entries = list(index.devices)
    # `is not None`, never truthiness. An empty `--changed-since` used to fall
    # through to "verify everything", and Task 12's workflow interpolates
    # `origin/${{ github.base_ref }}`, which is empty on any non-pull_request
    # trigger -- so one refactor into an unset shell variable turns the flag
    # that exists to keep CI off Razer's CDN into a full-index sweep that
    # passes green. Same reasoning for `--device` below, where an empty
    # selector reported success having read no device at all.
    if args.changed_since is not None:
        ref = args.changed_since
        if not ref:
            # Rejected here rather than left to git, which does NOT fail on
            # it: `git show :path` is git's own syntax for the *staging area*,
            # so an empty ref quietly diffs against whatever happens to be
            # staged instead of against a commit. Verified 2026-08-09.
            print("error: --changed-since needs a git ref; got an empty string",
                  file=sys.stderr)
            return EXIT_ERROR
        try:
            # Bytes, not `text=True`: this output is written back out as a
            # file and re-parsed, and a decode/encode round-trip through
            # whatever locale the CI runner happens to have is a way for the
            # old index to differ from what was committed.
            #
            # `stdin=DEVNULL` and a timeout because `git show REF:path` is not
            # always local: in a blobless or partial clone (`--filter=blob:none`,
            # which CI checkouts increasingly use) it lazily fetches the blob
            # from the promisor remote, which can hit the network and can
            # prompt for credentials. Inheriting the terminal, such a prompt
            # blocks forever with no output -- on GitHub Actions that burns the
            # 6-hour job timeout instead of failing in seconds. 60s rather than
            # something tighter: a cold-cache `git show` on a slow disk can
            # legitimately take a few seconds.
            show = subprocess.run(
                ["git", "show", f"{ref}:{_INDEX_IN_REPO}"],
                capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
            )
        except subprocess.TimeoutExpired:
            print(f"error: git show {ref!r} timed out after 60s", file=sys.stderr)
            return EXIT_ERROR
        except OSError as exc:  # no git on the machine at all
            print(f"error: could not run git: {exc}", file=sys.stderr)
            return EXIT_ERROR
        if show.returncode != 0:
            # Covers a bad ref, a path absent from that commit, and "not a git
            # repository" -- git's own message says which, and is worth more
            # than anything we could infer.
            detail = show.stderr.decode(errors="replace").strip()
            print(f"error: git show {ref!r} failed: {detail}", file=sys.stderr)
            return EXIT_ERROR
        # A directory that removes itself: `Index.load` wants a real path, and
        # a verify run that litters /tmp with copies of the index every time
        # CI invokes it is a leak, not a temp file.
        with tempfile.TemporaryDirectory() as tmpdir:
            old_yaml = Path(tmpdir) / "devices.yaml"
            old_yaml.write_bytes(show.stdout)
            try:
                old = Index.load(old_yaml)
            except IndexError_ as exc:
                # The *old* index is the one that will not parse. Without this
                # the contributor gets a traceback about a commit they may not
                # have written, on a PR that may be fixing exactly that.
                # `Index.load` prefixes its messages with the file it read,
                # which here is a temp copy that is deleted before the message
                # is even printed -- strip it and name the ref instead.
                detail = str(exc).removeprefix(f"{old_yaml}: ")
                print(f"error: the index at {ref} does not parse: {detail}", file=sys.stderr)
                return EXIT_ERROR
        entries = changed_entries(list(old.devices), entries)
        print(f"{len(entries)} {_entries_word(len(entries))} changed since {ref}")

    findings = []
    if args.device is not None:
        from razerfw.index.resolver import is_bootloader_id, resolve, resolve_bootloader
        from razerfw.index.verify import Finding

        try:
            device = select_device(detect_devices(), args.device)
        except SelectionError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_ERROR

        # Before `resolve`, which matches `usb_id` only and never
        # `bootloader_usb_id`: a stranded Ornata presents `1532:110e`, so
        # without this it is turned away as "not in the index" -- false, and
        # the least useful thing to say to someone whose keyboard has stopped
        # being a keyboard. `_check` and `_update` already get this right;
        # this is the same diversion and the same hint.
        if is_bootloader_id(device.usb_id) or resolve_bootloader(index, device) is not None:
            print(
                f"\n{device.usb_id}: this device is in bootloader mode — a "
                "previous flash may have been interrupted. It may be "
                f"recoverable: try `razerfw recover {_recover_selector(device)}`."
                f"{_RECOVER_MAY_REFUSE}",
                file=sys.stderr,
            )
            # A Finding rather than an early return: this is a fact about the
            # device, not about the invocation, so it must not cancel the
            # `--network` half of a run that asked for both. UNAVAILABLE
            # because a bootloader answers no version query -- nothing here
            # says the entry is wrong.
            findings.append(Finding(
                device.usb_id,
                "live read failed: the device is in bootloader mode, which "
                "answers no version query",
                FindingKind.UNAVAILABLE,
            ))
        else:
            entry = resolve(index, device)
            if entry is None:
                print(f"error: {device.usb_id} is not in the index", file=sys.stderr)
                return EXIT_ERROR
            finding = _live_read_finding(device, entry)
            if finding is not None:
                findings.append(finding)

    if args.network:
        findings.extend(_network_findings(entries))

    for finding in findings:
        print(f"{finding.usb_id} [{finding.kind.value}]: {finding.message}")
    # The entry count is claimed only when a pass actually ran over the
    # entries. Without `--network` nothing did, and printing "in 0 entries
    # checked" under a successful live read said the opposite of the truth.
    print(_summarise(findings, len(entries) if args.network else None))

    # NOT_CHECKED is not a verdict -- it says nothing was examined (no cached
    # updater carries that blob's keys), which is the oracle's own skip. Exiting
    # non-zero on it would put a red X on a PR that broke nothing, and a CI job
    # that cries wolf is one people learn to ignore.
    return EXIT_ERROR if any(f.kind is not FindingKind.NOT_CHECKED for f in findings) else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    # Resolved up front (rather than left as `None` for argparse to read
    # `sys.argv[1:]` itself) because the rejection below has to inspect the
    # same list argparse would have parsed, and a real command-line invocation
    # always calls `main()` with no argument.
    argv = sys.argv[1:] if argv is None else argv

    # Removed, not aliased. The flag for an irreversible act must be impossible
    # to reach by fat-fingering a shorter one, and a stale invocation from
    # muscle memory or a copy-pasted note has to fail loudly rather than erase
    # something. This check has to run *before* `parse_args` and exists purely
    # for a friendlier message than argparse's generic "unrecognized
    # arguments" -- what actually *closes the hole* is `allow_abbrev=False` on
    # every parser and subparser below.
    #
    # ⚠ A literal `"--confirm"` check alone does NOT close this. It was
    # believed to, and that belief was wrong: with argparse's default
    # `allow_abbrev=True`, `--conf`, `--c` and `--confirm-f` all resolve to
    # `--confirm-flash` too, none of them equal the literal string
    # `"--confirm"`, and this check does not fire for any of them -- so the
    # rename from `--confirm` to `--confirm-flash` made the destructive flag
    # *easier* to fat-finger, not harder. Verified empirically with a bare
    # argparse reproduction, both before and after `allow_abbrev=False` was
    # added; see the CLI abbreviation tests in tests/cli/test_main.py.
    #
    # `roundtrip`'s `--confirm-bootloader-entry` also starts with `--confirm`,
    # and it guards a reversible operation, not an erase -- so the message is
    # scoped to the subcommand rather than assuming every caller meant the
    # flash path.
    if "--confirm" in argv:
        if argv and argv[0] == "roundtrip":
            print(
                "error: unrecognized argument '--confirm'.\n"
                "  Did you mean --confirm-bootloader-entry? It does not erase "
                "anything.",
                file=sys.stderr,
            )
        else:
            print(
                "error: unrecognized argument '--confirm'.\n"
                "  Did you mean --confirm-flash? It erases the device.",
                file=sys.stderr,
            )
        return 2

    # `allow_abbrev=False` on the top-level parser AND on every subparser --
    # subparsers do not inherit it from their parent, so it has to be passed to
    # each one individually. This is what actually closes the abbreviation
    # hole described above: without it, argparse resolves `--conf`, `--c` and
    # `--confirm-f` to `--confirm-flash` (or `--confirm-b` to
    # `--confirm-bootloader-entry`) all on its own, before the literal-string
    # check above ever gets a look. `parser_class` makes every subparser
    # `add_subparsers` creates share this setting, so a future subcommand gets
    # it for free.
    #
    # `RawDescriptionHelpFormatter` is here for the safety text, not for
    # tidiness: the default formatter reflows a description into a single
    # justified block, which took this module's docstring and buried its
    # WARNING sentence mid-paragraph. Every description in this function is
    # hand-wrapped under 76 columns to suit it (see the note at the top of the
    # file). It affects descriptions and epilogs only -- per-argument `help=`
    # strings are still wrapped to the terminal, which is what we want.
    parser = argparse.ArgumentParser(
        prog="razerfw", description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=_version_string())
    subparsers = parser.add_subparsers(
        dest="command", required=True,
        parser_class=functools.partial(
            argparse.ArgumentParser, allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        ),
    )
    subparsers.add_parser("check", help="list Razer devices and their firmware status")

    extract_parser = subparsers.add_parser(
        "extract", help="download and unpack a device's firmware blob (no device I/O)"
    )
    extract_parser.add_argument("selector", nargs="?", help=f"device to target: {SELECTOR_FORMS}")

    # Both write commands take `--confirm-flash`, not `--dry-run`: a dry run is
    # the default and writing is the thing you have to ask for, so that no
    # argument can be *omitted* into a write. They used to disagree on this,
    # which is exactly the kind of difference that gets a device bricked by
    # muscle memory. `--dry-run` is gone rather than accepted-and-ignored, so a
    # script carrying it fails loudly instead of silently meaning something new.
    #
    # The flag itself used to be plain `--confirm` -- the least distinctive
    # name in the CLI for the one command that erases the device. Renamed
    # (not aliased) to `--confirm-flash`, spelled out fully so it reads like
    # what it does. The old name is rejected explicitly in `main`, before
    # `parse_args` ever runs, purely for a friendlier message -- what actually
    # stops argparse from treating `--confirm`, or any other abbreviation like
    # `--conf`/`--c`, as an unambiguous short form of `--confirm-flash` is
    # `allow_abbrev=False`, passed to this subparser above.
    #
    # The `description=` is not decoration. `--help` on a destructive
    # subcommand is where a cautious user looks *before* running it, and until
    # this was added it printed a bare usage block -- the strong safety text
    # existed only in the module docstring (top-level `--help`) and the README,
    # neither of which is on the path from "I typed the command" to "I pressed
    # enter".
    update_parser = subparsers.add_parser(
        "update", help="enter the bootloader and flash a device's firmware",
        description="""\
Enter the bootloader and write new firmware to a device.

WARNING: flashing firmware can permanently brick a device. A dry run
is the default: nothing is entered and nothing is written without
--confirm-flash.

The flash protocol was reverse-engineered from Razer's Windows
updater. It has been proven on real hardware on exactly one device,
the Razer Ornata V3 X (1532:02a2). Every other indexed device is
marked 'untested' and is refused unless you pass --allow-untested.

A failed flash may leave the device in bootloader mode; `razerfw
recover` exists for that, but recovery from a genuinely failed flash
has never been exercised.
""",
    )
    update_parser.add_argument("selector", nargs="?", help=f"device to target: {SELECTOR_FORMS}")
    update_parser.add_argument(
        "--confirm-flash", action="store_true",
        help="actually write firmware. Without this the command is a dry run.",
    )
    update_parser.add_argument(
        "--allow-untested", action="store_true",
        help="permit a device the index marks 'untested' -- nobody has ever "
             "completed a flash of it with razerfw, so you would be the first "
             "person to run this reverse-engineered protocol against that "
             "hardware. A bricked device is a real possibility.",
    )

    # `recover` selects like every other device-touching command (strict rule:
    # 2+ detected devices need an explicit selector), but selection never
    # substitutes for its own contract -- the chosen device must already be in
    # bootloader mode, checked in `run_recover`. A stranded device answers no
    # version queries, which is why the selector matches ids and node paths,
    # never anything read off the device.
    recover_parser = subparsers.add_parser(
        "recover", help="re-drive a flash on a device already in bootloader mode",
        description="""\
Re-drive a flash on a device already stranded in bootloader mode.

WARNING: this erases and rewrites the device's firmware, exactly as
`update` does. A dry run is the default: nothing is written without
--confirm-flash.

This is the way back for a device an interrupted flash left in its
bootloader -- `razerfw check` flags such a device and prints the
command. It has been proven against a healthy bootloader, but
recovery from a genuinely failed flash has never been exercised, so
this is a real attempt at a rescue and not a guaranteed one.

Only for device families razerfw has a flash protocol for, which
today means keyboards. Bootloader PIDs are shared across families, so
`check` cannot tell in advance; recover asks the bootloader which
device it is and refuses if the answer is a family it cannot drive.
""",
    )
    recover_parser.add_argument(
        "--expect-device", type=str.lower, metavar="VID:PID",
        help="require this application ID from DFU Identify (mandatory for Basilisk writes)",
    )
    recover_parser.add_argument("selector", nargs="?", help=f"device to target: {SELECTOR_FORMS}")
    recover_parser.add_argument(
        "--confirm-flash", action="store_true",
        help="actually write firmware. Without this the command is a dry run.",
    )
    recover_parser.add_argument(
        "--allow-untested", action="store_true",
        help="permit a device the index marks 'untested' -- nobody has ever "
             "completed a flash of it with razerfw, so you would be the first "
             "person to run this reverse-engineered protocol against that "
             "hardware. You could end up with a bricked device.",
    )

    # A separate command rather than a flag on `update`, so the flash path can
    # never be reached by fat-fingering this one -- and the opt-in is spelled
    # out in full, sharing no prefix with `--confirm`, so shell history and
    # muscle memory cannot carry you from one to the other.
    roundtrip_parser = subparsers.add_parser(
        "roundtrip",
        help="enter the bootloader, identify the device, and exit — erases nothing",
        description="""\
Enter the bootloader, identify the device, and exit again. Writes no
firmware and erases nothing -- that guarantee is structural, enforced
by a test over this module's syntax tree.

WARNING: the entry command itself is irreversible. Once sent, only
the device can decide to come back out, and it stops being a usable
keyboard/mouse while it is in there. It normally returns within
seconds, but one that will not can be rescued only by a full flash
(`razerfw recover`). Nothing is entered without
--confirm-bootloader-entry.

Read docs/ornata-abort-plan.md before using this, including the part
about having a second keyboard plugged in.
""",
    )
    roundtrip_parser.add_argument("selector", nargs="?", help=f"device to target: {SELECTOR_FORMS}")
    roundtrip_parser.add_argument(
        "--confirm-bootloader-entry", action="store_true",
        help="actually send the irreversible entry command; without this every "
             "precondition is checked and nothing is entered",
    )
    # Opens a window between `identify` and `DFUExit` for a second terminal to
    # run `recover --allow-untested` (a dry run) against a real bootloader-mode
    # device -- the plain round-trip offers no such window, it exits before a
    # second terminal could act at all. Requires `--confirm-bootloader-entry`
    # (checked in `_roundtrip`, not by argparse itself): a dry run enters
    # nothing, so pausing "in the bootloader" would be pausing nowhere.
    roundtrip_parser.add_argument(
        "--pause-in-bootloader", action="store_true",
        help="after identify, wait for the operator before sending DFUExit "
             "(requires --confirm-bootloader-entry); Ctrl-C releases the pause "
             "safely and proceeds to DFUExit, it does not abandon the device",
    )

    # Read-only on the device, like `check` -- but unlike `check` it is the
    # entry point for someone whose device razerfw has never heard of, so its
    # description has to say what the command actually proves. The one device
    # exchange it performs is a version read, and that read IS the
    # verification: it is the only thing that exercises the driver and
    # transaction id the contributor supplied.
    contribute_parser = subparsers.add_parser(
        "contribute",
        help="generate a verified index entry for an unindexed device",
        description="""\
Generate a ready-to-PR index entry for a device razerfw does not
know yet.

Reads the connected device with the driver and transaction id you
supply -- that read is the verification, and it is the only thing
razerfw sends. Nothing is written to the device, ever.

With --updater-url it also downloads Razer's updater for the device,
pins its sha256, and writes a markdown inventory report for a later
reverse-engineering pass. --draft-blobs additionally drafts blob
entries, but only when the updater's own metadata makes that
deterministic; when it does not, it says so and the entry is still
worth opening a PR with.

Drafted blobs have never been flash-tested and their role names are
placeholders. Leave trust: untested.
""",
    )
    contribute_parser.add_argument(
        "--device", required=True, help=f"device to describe: {SELECTOR_FORMS}"
    )
    contribute_parser.add_argument(
        "--driver", required=True,
        help="family driver name (basilisk, kraken, mouse87, ornata, standard); see CONTRIBUTING.md",
    )
    contribute_parser.add_argument(
        "--transaction-id", required=True, metavar="0xNN",
        help="the family's transaction id, from OpenRazer's source; see CONTRIBUTING.md",
    )
    contribute_parser.add_argument(
        "--name", default=None, help="override the USB product string"
    )
    contribute_parser.add_argument(
        "--updater-url", default=None, help="Razer's updater .exe for this device"
    )
    contribute_parser.add_argument(
        "--updater-version", default=None, metavar="X.YY.ZZ",
        help="release version; only needed when the updater's metadata cannot declare it",
    )
    contribute_parser.add_argument(
        "--draft-blobs", action="store_true",
        help="draft blob entries when the updater family makes it deterministic (opt-in)",
    )
    contribute_parser.add_argument(
        "-o", "--output", default=None,
        help="write the entry YAML here instead of stdout",
    )

    # A subcommand group rather than a top-level `verify`, because "verify"
    # alone would not say verify *what* -- the device, the download, or the
    # YAML -- and because the index is a thing with more than one operation
    # that could be asked of it.
    index_parser = subparsers.add_parser(
        "index", help="work with the device index (verify entries)"
    )
    index_sub = index_parser.add_subparsers(
        dest="index_command", required=True,
        parser_class=functools.partial(
            argparse.ArgumentParser, allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        ),
    )
    verify_parser = index_sub.add_parser(
        "verify", help="verify index entries (schema; optionally network hashes)",
        description="""\
Re-check that the shipped device index still describes reality.

The schema is checked always and for free -- the index either parses
or it does not. --network additionally downloads each pinned vendor
updater, re-checks its sha256, and rebuilds every firmware image from
it to compare against the indexed hash. --device additionally reads
the firmware version off a connected device.

Nothing is written to any device and nothing is redistributed:
downloads stay in the local cache, exactly as `extract` leaves them.

A clean run says the index still matches the vendor's bytes. It is
not an authorization to flash anything.
""",
    )
    verify_parser.add_argument(
        "--network", action="store_true",
        help="download each pinned updater and re-check every hash "
             "(nothing is redistributed; downloads stay in the local cache)",
    )
    verify_parser.add_argument(
        "--changed-since", metavar="REF", default=None,
        help="only verify entries that differ from REF's devices.yaml (used by CI)",
    )
    verify_parser.add_argument(
        "--device", default=None, metavar="SELECTOR",
        help=f"also live-read a connected device against its entry: {SELECTOR_FORMS}",
    )

    args = parser.parse_args(argv)  # argparse exits on bad args; let that through
    try:
        if args.command == "check":
            return _check()
        if args.command == "contribute":
            return _contribute(args)
        if args.command == "extract":
            return _extract(args.selector)
        # Branching on the *sub*command too, so a future `index <something>`
        # cannot silently route to verify and report a clean index having run
        # nothing of what was asked. Unreachable today -- argparse allows only
        # `verify` -- which is exactly when a wrong default gets installed.
        if args.command == "index" and args.index_command == "verify":
            return _index_verify(args)
        if args.command == "recover":
            return _recover(args)
        if args.command == "roundtrip":
            return _roundtrip(args)
        if args.command == "update":
            return _update(args)
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 - top-level guard: never dump a traceback at a user
        # run_check deliberately lets unexpected exceptions propagate; this is
        # where they stop. Set RAZERFW_DEBUG=1 to get the traceback for a bug report.
        if os.environ.get("RAZERFW_DEBUG"):
            raise
        # Belt and braces alongside `_update`/`_recover`'s own
        # `(FlashError, DriverError)` handling: `core/recover.py` attaches
        # `record_path` to *any* exception it re-raises out of a failed write,
        # not just those two types, so a truly unexpected exception from that
        # path still carries it here -- and it must not be silently dropped on
        # exactly the run (an unanticipated failure mid-flash) where it matters
        # most.
        record_path = getattr(exc, "record_path", None)
        print(f"error: {exc}", file=sys.stderr)
        if record_path is not None:
            print(f"\nObservations: {record_path}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
