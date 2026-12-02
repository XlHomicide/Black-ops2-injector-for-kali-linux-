# Changelog

Dated, newest first. This project is otherwise unversioned (no release tags yet); entries are
grouped by the work session that produced them.

## Fix: "Verify execution" (and Inject GSC) would not enable after compiling a source script

**Root cause**, traced through the full beacon lifecycle (compile -> `done()` callback ->
`_show_gsc()` -> button enable logic): compiling a source `.gsc` the normal way (select it in the
file table, which calls `on_gsc_load()` -> `gsc_collection.add()`, filing it under `Kind.SOURCE`)
never overwrites that source file on disk - the compiled bytes exist only in memory. But the
compile's `done()` callback looked the file back up from the collection with `.get(p)`, which
returned that same stale `Kind.SOURCE` entry. `_show_gsc()`'s validity check required
`gf.kind != Kind.SOURCE`, so even a fully successful compile was treated as invalid: `gsc_data`
was wiped back to empty, `gsc_name` was never set, and the beacon ended up filed under the wrong
(empty) name. That silently broke both **Inject GSC** (needs non-empty `gsc_data`) and **Verify
execution** (needs the beacon's name to match `gsc_name`) every time a script was compiled through
the GUI - while an existing test that called `on_gsc_compile()` directly, bypassing
`gsc_collection` entirely, had accidentally avoided the bug and didn't catch it.

**Fix** (`bo2inject/gsc_scripts.py`): added `ScriptCollection.update(path, data)`, which classifies
already-in-memory bytes (the compile result) without re-reading the file from disk, alongside a
shared `_classify()` helper. (`bo2inject/gui/app.py`): the compile callback now calls
`gsc_collection.update(p, r.data)` instead of `.get(p)`, and refreshes the file table so its
Format column shows the compiled result immediately.

**Also fixed**, reviewing the other GSC-tab buttons for the same class of bug:
- `btn_gsc_verify_exec`'s enable check only tested `gsc_beacon is not None`, not whether that
  beacon actually belongs to the *currently selected* script - a beacon armed for script A could
  make the button look available while script B was loaded. Now requires
  `gsc_beacon_name == gsc_name`, and the button's tooltip explains exactly which condition isn't
  met (not connected, ps4debug down, game not running, no beacon armed yet, or armed for a
  different file by name) instead of just appearing greyed out for no visible reason.
  `on_gsc_verify_beacon()` re-checks the same condition itself rather than trusting the button's
  enabled state alone, and reports "No result was returned" instead of a blank message if a
  verification call somehow returns nothing.
- `on_gsc_verify_beacon()`'s "no beacon" message still referenced a checkbox removed in an earlier
  session ("Add execution beacon" - the beacon has been automatic since then); corrected.
- `on_gsc_remove()` cleared `gsc_data` but left `gsc_name` pointing at the removed file, which
  could make an unrelated beacon look like it still matched after removal; now cleared too, as
  does loading an invalid file (same stale-name gap).

**Verified, not assumed:** confirmed with a standalone reproduction script that the bug is real
under the actual UI flow (select -> auto-compile) and that each symptom (`gsc_data` empty,
`gsc_name` unset, `gsc_beacon_name` wrong) matches the design trace above, then wrote 4 new
regression tests reflecting that same real flow - `tests/test_gui.py`
(`test_gsc_compile_via_real_selection_flow_enables_inject_and_verify`,
`test_gsc_verify_execution_disabled_when_beacon_belongs_to_other_script`,
`test_gsc_remove_clears_stale_name_for_beacon_matching`) and `tests/test_gsc_scripts.py`
(`test_script_collection_update_registers_compiled_bytes_without_disk_reread`). Confirmed each new
test fails against the pre-fix code (via `git stash`) and passes with the fix. Also ran the actual
app headlessly against the project's simulated console end-to-end (connect, compile from source,
inject button and verify button both enabled, file table shows the compiled format) and captured a
screenshot. 100 tests pass (96 existing + 4 new). Backups of every modified file were kept as
`<file>.bak` (untracked, not part of the commit - git history is the durable record).

**Still requires testing on real hardware**: whether the beacon is actually found in the game's
memory after injecting and loading a match on a real PS4 - that part of the lifecycle was already
flagged as unverified on real hardware before this fix, and remains so; this fix only addresses the
button-enabling/state bug that stopped you from reaching that step at all.

## Fix: install.sh's gsc-tool reminder didn't match README

`install.sh` does not build gsc-tool (deliberately - see README, "do not download or execute an
unverified binary automatically"), but its final printed reminder still quoted the old, broken
one-liner (`premake5 gmake && make`) from before the previous session's fix, not the corrected
`make -C build config=release_amd64 ...` command that was actually verified to work. Updated the
reminder to match the README exactly, including the correct binary output path
(`build/bin/amd64/release/gsc-tool`). Ran `install.sh` end to end to confirm it still completes
and prints the corrected text; `install.sh` only, no application code changed; 96 tests pass.

## Fix: README's gsc-tool build commands (verified by actually building it)

Actually ran the README's gsc-tool build steps end to end (premake5 download/install, clone,
submodules, `premake5 gmake`, `make`) rather than assuming they still worked, and found two real
inaccuracies:
- `make config=release -j"$(nproc)"` from the repo root fails with "Nothing to be done for 'all'":
  `premake5 gmake` writes the generated Makefiles under `build/`, not the repo root, and the
  config name needs gsc-tool's architecture suffix (`release_amd64` on x86-64, `release_arm64` on
  ARM) - a bare `release` matches nothing. Fixed to `make -C build config=release_amd64 ...`.
- The built binary is at `build/bin/amd64/release/gsc-tool`, not `build/bin/x64/Release/gsc-tool`
  as previously documented.

Confirmed the corrected commands produce a working `gsc-tool` (reports `GSC Tool 1.6.2.364-dev`),
and used that **real** binary (not a test stand-in) to compile a sample GSC source script through
the project's own `compile_source()`/`check_compiler()` - the output was found correctly despite
landing in an unpredictable `compiled/t6/` subdirectory, and parsed as a valid little-endian T6
GSC by `formats/gsc.py`. Also confirmed `-g t6 -s ps4` still reports `[ERROR] not implemented` in
this gsc-tool version, matching this project's existing documented limitation (no PS4 T6 target)
rather than contradicting it. README.md updated; no application code changed.

## Fix: BO2 reported "Not running" while genuinely running; GSC compiler validation; GSC confirmation dialog

### Root cause 1 (primary): detect_process() required an exact Title ID match with no fallback

`game.py`'s `detect_process()` only accepted a running `eboot.bin` process as "Black Ops II" if
its live Title ID exactly matched `profile.title_ids` (a static, community-sourced, single-entry
config list the README itself already called "not confirmed for all regions") OR a title string
the caller happened to already have - and **3 of its 4 call sites** (`verify_plugin_loaded()`,
`inject_elf()`, `GscInjector._game()`) passed a blank `GameState()`, so for those, only the exact
ID-list match could ever succeed. A genuinely-running BO2 whose real Title ID isn't in that list
(exactly the scenario the README already flags as possible) was silently reported as "Not
running", with no information about what was actually found.

**Fix** (`bo2inject/game.py`, `bo2inject/injector.py`, `bo2inject/gsc_inject.py`): when the static
list doesn't match, `detect_process()` now performs one targeted, on-demand PARAM.SFO lookup for
the *specific* Title ID the live process reported - reusing the exact same paths
`detect_via_ftp()` already uses, not a new endpoint - and confirms via title text
(`profile.title_match`) instead of giving up. The 3 call sites that passed a blank state now seed
it via a new `Injector._seed_game_state()`/`GscInjector._seed_game_state()` helper that runs the
existing `detect_via_ftp()` first. When nothing can confirm the process, `GameState` now carries
`unconfirmed_pid`/`unconfirmed_title_id` and a `title_mismatch` property, and `status_text` reports
a distinct `"Title/version mismatch (PID X, Title ID Y)"` instead of a plain, uninformative "Not
running" - these are also logged via the existing `notes` mechanism (already surfaced in the GUI's
Console tab). The Title ID equality check used while confirming is now case/whitespace-normalized.
**Verified by test, not assumption**: `tests/test_game_detection.py` reproduces the exact bug
(wrong `title_ids` config + no FTP = reported mismatch) and the fix (same wrong config + FTP
available = confirmed running) against the real `detect_via_ftp()`/`detect_process()` code and the
project's simulated console - 11 new tests. A full `Injector.probe()` run and a real (offscreen)
GUI run were also used to confirm the Title ID card and "Running" status update correctly end to
end with a deliberately wrong `title_ids` config.

### Root cause 2 (contributing): every ps4debug/FTP operation opened and silently dropped a second connection

`PS4Debug.__enter__`/`GoldHENFTP.__enter__` unconditionally called `connect()`, but every call site
in the app already obtained an already-connected object from `Injector._dbg()`/`_ftp()` before
using it in a `with` block - so **every single `with self._dbg() as d:` or `with self._ftp() as
f:` in the entire codebase (14 call sites) opened a second TCP/FTP session and overwrote the
reference to the first, without ever sending ps4debug's own polite `CMD_CONSOLE_END` disconnect**.
This is unnecessary connection churn and an ungraceful first disconnect on every single ps4debug
or FTP operation the app performs, including the probe that runs via the auto-refresh timer every
~10 seconds - a plausible aggravating factor behind this session's and the previous session's
reported connection flakiness (`net/ps4debug.py`, `net/goldhen.py`).

**Fix**: `__enter__` on both classes is now idempotent - it only connects if not already connected
- fixing all 14 call sites at once with no change needed at any of them. 2 new regression tests
confirm a `with` block on an already-connected object reuses the same socket/FTP session.

### GSC compiler setup (Task 2): validated execution, not just file existence

`find_compiler()` only checked that a file existed at the configured path - a file that exists but
isn't executable, is built for the wrong architecture, or is missing a runtime shared library
would be reported as "Found" and only fail later, confusingly, during an actual compile.

**Fix** (`bo2inject/gsc_compiler.py`): new `check_compiler()` actually executes the resolved binary
with `--version` (gsc-tool's own documented flag) in an isolated temp directory (so a
misbehaving/misconfigured binary can't write stray files into the app's working directory - this
was caught by this session's own test run leaving a `compiled/` directory in the repo, now fixed)
and classifies the result: not found / not executable (`chmod +x` command given verbatim) / a
parsed, real "missing shared library" linker error / an OS-level exec failure (wrong
architecture, broken shebang) / runs. No exit code or output format beyond "the OS could execute
it" is assumed, since gsc-tool's argument-parsing internals aren't part of what this project has
verified. The GUI's Compiler field now calls this (cached, so `_update_buttons()` - called many
times per second during an operation - still never re-executes anything) instead of a bare
file-exists check. README's build section is completed with the full, individually-verified Kali
build steps (confirmed `premake5` is **not** an apt package on Debian/Kali - only the incompatible
older `premake4` is - so the real premake5 release binary URL is used instead; both that URL and a
gsc-tool release asset were verified to actually resolve before being written down). 11 new tests
cover discovery, each classified failure mode (including a real glibc "error while loading shared
libraries" string), and paths containing spaces for both `check_compiler()` and `compile_source()`
(`tests/test_gsc_compiler.py`) - argv has always been passed as a list, never a concatenated shell
string, so this was mostly a verification of existing behavior.

### GSC safety (Task 3): explicit Title ID/version confirmation before injection

The GSC inject/transfer confirmation dialogs asked the user to confirm the script and target
*asset name*, but never showed the console's actual detected Title ID/version - so confirming
could not actually mean "I've checked this matches my game," and gave no warning at all when
detection hadn't found anything. A new `_detected_game_line()` is included in both the direct-patch
and DeadOps confirmation dialogs, showing the live detected Title ID/version or an explicit "⚠ NOT
DETECTED" warning, and flagging a title/version mismatch distinctly. DeadOps' progress/result
message no longer says bare `"VERIFIED:"` for a transfer - that word is reserved in this codebase
for independently-confirmed facts (a re-read memory write, a found execution beacon); DeadOps'
result is *its own* self-reported log line, which this project cannot independently confirm (its
compatibility with this firmware/GoldHEN/game version is undocumented upstream), so it's now
worded `"DeadOps reported success: ..."` / `"NOT CONFIRMED: ..."` instead. Audited every other
`"VERIFIED"` string in the codebase: each already refers to an independently re-checked fact (a
memory re-read, a new executable region, a found beacon, a mapped module) rather than "compiled" or
"a button was clicked" - no changes needed there. Confirmed (by reading the code, not assuming):
GSC injection is never auto-triggered after a compile or transfer completes (`on_gsc_inject()` is
only ever called from its own button's `clicked` signal); dependency checks (`goldhen_ok`/
`ps4debug_ok`/`deadops_ok`) are always sourced from live `ConsoleStatus`, never hardcoded to bypass
a check.

**Note on a requirement conflict, not silently resolved either way:** this task's brief says "Keep
the existing offline/private-match warning and confirmation", but a previous session explicitly
removed that exact GSC-tab checkbox at this project's owner's own direct request (replacing it with
an always-on note, so there is nothing left to "keep" there specifically). It has **not** been
reinstated here, to avoid silently reversing an explicit prior decision; see this session's final
report for the owner to decide explicitly.

### Tests

96 tests pass (85 existing + 11 new in `tests/test_game_detection.py` + 11 new in
`tests/test_gsc_compiler.py`, with one existing GUI test updated for the `find_compiler` ->
`check_compiler` rename). No changes were committed or pushed as part of this session.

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
