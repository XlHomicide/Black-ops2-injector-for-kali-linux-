# Changelog

Dated, newest first. This project is otherwise unversioned (no release tags yet); entries are
grouped by the work session that produced them.

## Fix: BinLoader "Connection refused" despite being enabled on the console

**Root cause (found by tracing UI → `Injector.load_ps4debug` → `net.goldhen.send_payload` →
socket):** `Injector.probe()` included BinLoader's port (9090) in the same set of ports it
health-checks with a plain connect-and-close (`net.goldhen.port_open`), identically to the
ordinary, persistent FTP/ps4debug/klog servers. `probe()` runs on every **Connect/Refresh** click
*and* automatically on every auto-refresh timer tick (default every 10s). But BinLoader's own
protocol, as this codebase's `net/goldhen.py` already documented, is one-shot with no
acknowledgement ("the client sends the whole payload and closes"), and GoldHEN marks it
"experimental" upstream. A bare connect-and-disconnect probe is indistinguishable, from the
console's side, from a real client that connected and sent nothing - so the app's own routine
background polling could consume or disrupt the single exchange GoldHEN expects, causing a
genuine **Send ps4debug via GoldHEN BinLoader** click (or the very next automatic poll) to find
nothing listening, i.e. exactly the reported "Connection refused", even with BinLoader enabled.

**Fix** (`bo2inject/injector.py`, `probe()`): removed `binloader` from the set of ports checked by
routine/automatic polling. The port is now only ever connected to inside `send_payload()` itself,
at the single moment the user actually sends a payload - matching the protocol's one-shot nature.
Status reporting (`ConsoleStatus.goldhen_detail`, the GUI's port summary) no longer claims
BinLoader is "up" or "closed" from a probe it no longer performs. `net/goldhen.send_payload()`
itself was not changed - it was already correct.

**Confirmed by test, not by assumption:** a new regression test
(`test_probe_never_connects_to_binloader_port`) points the configured BinLoader port at a port
nothing is listening on and asserts `probe()` still succeeds (via FTP alone) with no error and no
`"binloader"` key in its result - proving probe() no longer touches that port at all. 74 tests
pass (73 + 1 new). The existing simulated BinLoader (`tests/sim_console.py`) loops `accept()`
forever, unlike real GoldHEN's documented one-shot behavior, which is exactly why this bug could
only surface against real hardware and not the test suite - the fix removes the unsafe probing
itself rather than depending on the simulator to reproduce the exact console-side quirk.

**What is still not confirmed from code alone, and the next non-destructive check:** whether your
specific GoldHEN 2.4b18.14 BinLoader needs to be re-armed (off/on in the GoldHEN menu) after a
single use/attempted use, or recovers on its own after a few seconds. With this fix, the app no
longer touches port 9090 until you click Send, so the next time you try: if it succeeds on the
first click, the probing was the entire cause. If it still refuses immediately, toggle *BinLoader
Server* off then on in the GoldHEN menu on the console (no re-jailbreak, no firmware/firewall
change) and click Send again within a few seconds - this is a read/observe step on the console's
own menu, not a network or code change, and will tell us whether BinLoader needs re-arming per
attempt on your build.

## GSC tab: removed manual confirmation checkboxes

- Removed the **"I will only use this offline / in private local matches"** checkbox from the GSC
  tab and the **"Add execution beacon when compiling"** checkbox. Injecting a compatible script no
  longer requires ticking anything first, and an execution beacon is now spliced into `init()`
  automatically every time a source script is compiled, so **Verify execution** is always ready to
  use after injecting. (The equivalent offline-use checkbox on the PRX/mod-menu tab is unchanged.)
- 3 new tests confirming the checkboxes are gone, that Inject is enabled without ticking anything,
  and that the beacon is armed automatically on every source compile (73 tests total).

## Code review, reliability and GUI improvements

A full read-through of the existing codebase (GUI, backend, networking, config, tests) to find
and fix concrete bugs, duplication and gaps, rather than a rewrite. Every item below was found by
reading the actual code, verified by a passing/failing test before and after the fix, and the full
suite (70 tests) still passes. Nothing described as "working" here has been verified on real PS4
hardware - see the Limitations sections in README.md for what that specifically means for the GSC
injector.

### Fixed
- **GSC file table lost its selection highlight after every load.** Rebuilding the file table (to
  show updated size/hash/format) always cleared Qt's row selection; the row is now restored after
  the rebuild. Covered by a new regression test (`test_gsc_file_table_selection_survives_refresh`).
- **Unhandled `OSError` could crash the GUI thread.** `on_load_dbg()` called `config_mod.save()`
  directly, with no exception handling, unlike every other call site. All four config-save call
  sites now go through one `_save_config()` helper that never raises.
- **ps4debug read/write/alloc had no upper bound on the requested size.** `read_memory`,
  `write_memory` and `alloc` would attempt to honor any length a caller (or a corrupted/hostile
  reply) asked for, including zero or multi-gigabyte requests. All three now reject anything
  outside `0 < length <= 128 MiB` before talking to the socket, consistent with the existing
  `MAX_LIST_ENTRIES`/`MAX_MAP_ENTRIES`/`MAX_VERSION_LEN` bounds already in that file.
- **Config strings containing control characters could corrupt the saved TOML file.** The TOML
  writer only escaped backslashes and double quotes; a literal newline/tab/carriage-return in a
  string field (e.g. pasted into a text box) would split a `key = "value"` line across multiple
  physical lines, breaking later reloads. `\n`/`\r`/`\t` are now escaped too.
- **Config field type mismatches were silently accepted.** If a TOML file had e.g. `ftp_port =
  "not-a-number"`, the loader stored the string as-is, letting it crash some later `socket.connect`
  call with a confusing low-level error. Type-mismatched fields are now rejected with a logged
  warning and the dataclass default is kept instead.

### Added
- **GSC compiler path is now editable in the GUI** (text field + Browse…), instead of only via
  `config.toml`. The resolved path is cached once instead of being re-probed (a PATH/filesystem
  lookup) on every button-state refresh, which used to run dozens of times per second during a
  long-running operation.
- **Resizable GSC tab layout**: the file table and the compatibility report/console are now in a
  vertical splitter instead of a fixed-height table, and the main window has a sane minimum size
  (880x620) so the layout stays usable on smaller screens instead of clipping widgets.
- **Status bar** showing the active config file path, and an **F5** shortcut for Connect/Refresh.
- **19 new automated tests**: `tests/test_gui.py` (new - application startup, window construction,
  connect/disconnect/unreachable-console handling, the table-selection regression test above, the
  compiler-caching behavior, an invalid-file-reported-not-crashed check) and
  `tests/test_ps4debug_protocol.py` (new - the ps4debug size bounds, and the config type-coercion
  and TOML-escaping fixes above). `tests/conftest.py` sets the offscreen Qt platform automatically
  when no display is present, so the GUI tests run headless in CI/sandboxes but still use your
  real display if you run them on the desktop.

### Reviewed, not changed
- **Dependencies**: current floors in `requirements.txt`/`requirements-dev.txt` (`PySide6>=6.6`,
  `pytest>=8`, `pyftpdlib>=1.5.9`) already resolve to recent versions (PySide6 6.12.1, pytest
  9.2.0, pyftpdlib 2.2.0 at the time of this review) and the full test suite passes against them.
  No breaking changes were found that would require code changes, so the floors were left as-is
  rather than pinned to exact versions without a concrete reason.
- **Core architecture** (GUI/backend separation via `Injector`/`GscInjector`/`DeadOpsTransfer`,
  `QThreadPool` workers, the compatibility-report pattern shared by `compat.py` and
  `gsc_scripts.py`) was already reasonably modular from the prior GSC-injector work and did not
  need restructuring.
- **GoldHEN/ps4debug/SPOMEN/DeadOps compatibility with FW 14.02, GoldHEN 2.4b18.14 and BO2 1.11**
  could not be newly verified in this pass either - that still requires real hardware. See
  README.md §8/§5b for exactly what is and isn't confirmed.

## GSC injector: multi-file manager, compatibility reports, execution beacon, DeadOps loader

Added a second, modular GSC transfer method (DeadOps SPRX file-drop loader, researched directly
from its source) alongside the existing ps4debug direct-memory-patch method; a multi-file manager
with per-file SHA-256/format/compatibility display; and an execution-beacon mechanism for
verifying a script actually ran, not just loaded. 20 new tests. See README.md §5b for details.

## PS4 Black Ops II GSC injector (initial)

Direct memory-patch GSC injection via ps4debug: locates the target script asset dynamically in
live process memory (no hard-coded addresses), validates its T6 header and byte order against the
game's own live script, writes and re-validates the patch, and supports restore/dump. 31 tests.

## PS4 Black Ops II GoldHEN mod menu injector (initial)

PySide6 GUI, GoldHEN FTP/BinLoader integration, ps4debug protocol client, PRX plugin
install/verify/uninstall, ps4debug ELF injection, and the payload compatibility checker.
