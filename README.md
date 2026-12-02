# BO2 PS4 Injector (GoldHEN)

A desktop tool for Kali Linux that loads mod menu payloads into **Call of Duty: Black Ops II
on a jailbroken PS4** running GoldHEN. It uses only documented GoldHEN interfaces plus the
open-source ps4debug payload, and it **checks the result of every operation itself**
instead of trusting that a command worked.

> Offline / local use only. This tool has no anti-cheat bypass, no online features and
> no remote-console targeting. Do not use mod menus in public online matches: it ruins
> games for other players and gets accounts banned.

![screenshot](docs/screenshot.png)
*(Screenshot taken against the bundled simulated console, not real hardware.)*

---

## 1. Feasibility findings (researched December 2026)

| Question | Finding | Confidence |
|---|---|---|
| Is there a PS4 version of BO2? | Yes. A **native PS4/PS5 port** by Iron Galaxy shipped in July 2026. It is *not* PS3 emulation. | News reports and the PS Store listing |
| Do PS3 menus (SPRX/ELF) work? | **No.** The PS3 build is PowerPC64 (Cell); the PS4 port is x86-64. The checker rejects PS3 files outright. | Certain (architecture) |
| Does GoldHEN run on FW 14.02? | Yes. **GoldHEN v2.4b18.14** added 14.02. It is loaded through the browser (WebKit / "Afterglow") exploit and has to be re-run after **every reboot**. | Release post and multiple scene sites |
| What does GoldHEN itself provide? | FTP server (2121), BinLoader (9090, marked experimental upstream), klog (3232), and the **plugin system**: `.prx` files in `/data/GoldHEN/plugins/`, enabled per title in `/data/GoldHEN/plugins.ini`, and loaded **when the game starts**. | GoldHEN README and plugin repo README |
| Can GoldHEN read/write a running game's memory? | **No documented API.** GoldHEN's source is private and it publishes no remote process/memory protocol. | GoldHEN README |
| What provides live process access? | **ps4debug** (third-party, port 744). **ps4debug-NG 1.3.4** is reported to support 14.02. Its protocol is open source and is implemented here. | ps4debug source; scene reports for -NG |
| Is there a BO2 1.11 PS4 menu? | Community menus exist. One example is *R3D AC1D* v3.52, whose author says it is "Loaded using GoldHEN Plugin loading system" for 1.11. This tool **does not bundle or download** any menu; you supply your own. | Author's README (unverified by me) |
| BO2 PS4 Title ID | **CUSA57548** is community-reported (from a forum post about a 1.10 loader). Other regions are unconfirmed, so the app reads the real ID from your console. | Low; the app verifies it at runtime |
| Do other community GSC tools confirm this works? | **SPOMEN** (aban-waleed/SPOMEN) patches the same kind of script asset header (name/length/buffer pointers) this app patches, but uses hard-coded memory offsets for one specific game build, with no stated Title ID, firmware or GoldHEN version. **DeadOps** (ItsJokerZz/DeadOps, MIT) is a GoldHEN-loadable SPRX that detours `DB_FindXAssetHeader` and redirects script loads to files you drop in its folder, compiling plain `.gsc` source on console; its README states no firmware/Title ID/game-version support matrix either. Both confirm the PS4 port's script VM *is* reachable and scriptable, but **neither is confirmed for FW 14.02 / GoldHEN 2.4b18.14 / BO2 1.11** by its own authors. | Source read directly; both tools' own docs are silent on exact compatibility |

**Conclusion.** Injection is feasible through two real mechanisms:

1. **GoldHEN plugin (recommended).** Upload the `.prx`, register it in `plugins.ini` under the
   game's Title ID, and restart the game. GoldHEN loads it at boot. This is how the existing
   BO2 1.11 PS4 menus are distributed.
2. **ps4debug ELF load.** Load a plain x86-64 ELF into the *running* game with ps4debug's
   `CMD_PROC_ELF`. Only use this for payloads built for it.

3. **GSC script injection** (see §5b). ps4debug finds the target script asset in the running
   game's memory, then swaps its compiled buffer for yours. No addresses are hard-coded: the asset,
   its layout and the game's byte order are all worked out from live memory and checked before
   anything is written.

## 2. Architecture

```
┌──────────────── Kali Linux ────────────────┐            ┌──────── PS4 (FW 14.02 + GoldHEN) ────────┐
│ GUI (PySide6, worker threads)              │            │                                           │
│   │                                        │   TCP 2121 │ GoldHEN FTP ── /data/GoldHEN/plugins/*.prx│
│   ├─ injector.py  (verified workflows) ────┼───────────▶│              ── /data/GoldHEN/plugins.ini │
│   │    ├─ net/goldhen.py  FTP, BinLoader,  │            │              ── /mnt/sandbox/pfsmnt/...   │
│   │    │                  plugins.ini edit │   TCP 9090 │ GoldHEN BinLoader ── runs ps4debug.bin    │
│   │    ├─ net/ps4debug.py ps4debug proto ──┼───────────▶│                                           │
│   │    └─ game.py  Title ID / version / PID│   TCP 744  │ ps4debug(-NG) ── process list/info/maps,  │
│   ├─ compat.py  format+arch+manifest checks│───────────▶│                  ELF load, notify, reboot │
│   ├─ formats/   ELF/SELF/PS3/GSC, PARAM.SFO│            │                                           │
│   ├─ history.py JSONL history              │            │ Black Ops II (eboot.bin) ◀── plugin loaded│
│   └─ config.py  TOML config                │            │                               at game boot│
└────────────────────────────────────────────┘            └───────────────────────────────────────────┘
```

How each status in the UI is determined:

| UI item | How it is established |
|---|---|
| PS4 connection | TCP connect to 2121 / 9090 / 744 / 3232. ICMP ping is not used because it needs root. |
| GoldHEN | FTP on 2121 answers **and** `/data/GoldHEN` exists. Other homebrew FTP servers also use 2121, so the port alone is not enough. |
| ps4debug | Answers `CMD_VERSION` on port 744. |
| Black Ops II running | With ps4debug: an `eboot.bin` process whose `CMD_PROC_INFO` Title ID is BO2's. Without ps4debug: `/mnt/sandbox/pfsmnt/<TID>-app0` is mounted, shown as "probably running". |
| Title ID | From the running process (ps4debug), else from the mounted or installed `param.sfo` whose `TITLE` contains "Black Ops II". |
| Game version | `APP_VER` from `/mnt/sandbox/pfsmnt/<TID>-patch0/sce_sys/param.sfo` (the update), falling back to `-app0` and then `/system_data/priv/appmeta/<TID>/param.sfo`. The source path is shown in the UI. |

How each operation is verified:

| Operation | Verification |
|---|---|
| Load ps4debug | After sending via BinLoader, poll port 744 until `CMD_VERSION` answers. A timeout is reported as failure. |
| Install plugin | Upload, **read back and compare SHA-256**. Back up `plugins.ini`, edit it while preserving your existing content, then re-read it and confirm the entry. |
| Verify loaded | ps4debug `CMD_PROC_MAPS` on the game PID. The plugin counts as loaded only if its module name appears in the map list. |
| Inject ELF | `CMD_PROC_ELF` must return `CMD_SUCCESS` twice, **and** a new executable region must appear in the memory maps. |
| Unload plugin | Remove the `plugins.ini` entry and re-read to confirm it is gone. The plugin stays in memory until the game restarts. |

## 3. Install on Kali Linux

```bash
git clone https://github.com/XlHomicide/Black-ops2-injector-for-kali-linux-.git
cd Black-ops2-injector-for-kali-linux-
./install.sh          # add --dev to also install the test tools
./run.sh              # or open "BO2 PS4 Injector" from the application menu
```

The installer installs the Qt runtime libraries with apt, creates a private `.venv` (Kali's
system Python is externally managed), copies the config to
`~/.config/bo2-injector/config.toml` and creates `~/bo2-payloads/`.

Command-line helpers (no GUI needed):
```bash
./run.sh status --host 192.168.1.50
./run.sh analyze ~/bo2-payloads/menu.prx --host 192.168.1.50
```

## 4. Connecting to the PS4

1. On the PS4, run the 14.02 exploit host in the web browser and load **GoldHEN 2.4b18.14 or newer**.
   Repeat this after every reboot.
2. In the GoldHEN menu (hold the **Options** button → *GoldHEN*): enable **FTP Server**, **BinLoader Server**,
   and under *Plugins* enable **plugin loading**.
3. Find the console IP: *Settings ▸ Network ▸ View Connection Status*. Put the PC on the same LAN
   (wired is best). Open TCP 2121, 9090 and 744 if your Kali firewall blocks outbound traffic to the LAN.
4. In the app, enter the IP and click **Connect / Refresh**. The GoldHEN card should turn green.
5. *(Recommended)* Get a **ps4debug-NG** build for 14.02 from its official release page, select the
   `.bin` under *ps4debug*, and click **Send ps4debug via GoldHEN BinLoader**. The ps4debug card turns green
   only after the payload actually answers. ps4debug is required for: confirming the game process and
   PID, *Verify loaded*, ELF injection, PS4 notifications, and reboot.

   **BinLoader (port 9090) is not shown as a status card/port check, and this is deliberate, not a
   gap.** GoldHEN marks BinLoader "experimental" and its protocol is one-shot with no
   acknowledgement: a client connects, sends the payload, and disconnects. Routinely testing that
   port with a plain connect-and-close (the same way FTP/ps4debug/klog are checked on every
   **Connect/Refresh** and on every auto-refresh tick) is indistinguishable, from the console's
   side, from a real client that connected and sent nothing - so it can consume or disrupt the one
   exchange GoldHEN is waiting for, and a genuine send immediately afterward (or the very next
   automatic refresh) can then fail with "Connection refused" even though BinLoader is enabled.
   The app only ever opens a connection to this port when you click **Send ps4debug via GoldHEN
   BinLoader**, never as a background health check.

## 5. Loading a payload

1. Start Black Ops II on the PS4 (or at least have it installed), then click **Connect / Refresh**.
   Check the **Title ID** and **Version** shown. The profile targets **01.11**.
2. Put your menu file in `~/bo2-payloads/` and **Browse** to it. The compatibility report appears at once.
3. Read the report:
   * **FAIL** blocks injection, always. Examples: a PS3 file, wrong architecture, Title ID or version
     mismatch, SHA-256 mismatch, or a known-bad hash.
   * **UNKNOWN** means the file carries no machine-readable targeting info (no manifest). If you have
     confirmed from the menu author that it targets your Title ID and version, tick *"I have verified…"*,
     or click **Save manifest…** to record that once.
4. Tick the offline-use box and click **Install plugin** (or **Inject ELF** for ps4debug ELFs).
5. Plugins: close BO2 on the PS4 (*Options ▸ Close Application*), launch it again, then click
   **Verify loaded**.
6. To remove a plugin, click **Unload / disable** and restart the game. ELF injections cannot be unloaded
   live; close the game instead.

## 5b. GSC injector

![GSC tab](docs/gsc_screenshot.png)

The GSC tab manages a **list** of `.gsc`/`.gscbin`/`.csc` files: **Add files…** accepts a
multi-select, and each row shows its filename, size, SHA-256 and detected format. Selecting a row
runs the compatibility check for it. Two transfer methods are supported, chosen from the
**Transfer method** dropdown; both are modular (`gsc_inject.py` and `gsc_loaders.py`) so another
method can be added later without touching either.

### Method 1: Direct memory patch (ps4debug) - recommended

**Requirements:** GoldHEN, plus ps4debug loaded through the app. The "payload" that does the work
on the console is ps4debug, sent over GoldHEN's BinLoader. For source `.gsc` files you also need
the [gsc-tool](https://github.com/xensik/gsc-tool) compiler; an already-compiled `.gscbin`/`.gsc`
doesn't need it at all.

#### Building gsc-tool on Kali Linux

gsc-tool ships no Linux binaries; its own documented build is from source via
[premake5](https://premake.github.io). **premake5 is not a Debian/Kali apt package** (only the
incompatible, older `premake4` is, which cannot generate gsc-tool's build - confirmed by checking
package availability directly rather than assuming apt has it); get the real premake5 binary from
its official downloads page:

```bash
sudo apt install -y build-essential git unzip
curl -LO https://github.com/premake/premake-core/releases/download/v5.0.0-beta2/premake-5.0.0-beta2-linux.tar.gz
tar xf premake-5.0.0-beta2-linux.tar.gz
sudo install -m 755 premake5 /usr/local/bin/premake5

git clone https://github.com/xensik/gsc-tool.git
cd gsc-tool
git submodule update --init --recursive
premake5 gmake
make -C build config=release_amd64 -j"$(nproc)"
```

(`premake5 gmake` writes the generated Makefiles under `build/`, not the repo root, so `make`
must be pointed there with `-C build`; the config name needs gsc-tool's architecture suffix -
`release_amd64` for an ordinary x86-64 Kali install, `release_arm64` on ARM - a bare `config=release`
with no suffix gives "Nothing to be done for 'all'". Both of these were verified by actually
building gsc-tool with these exact commands, not assumed.)

Check [premake.github.io/download](https://premake.github.io/download) for the current release
version/filename if the URL above has moved - do not substitute an unrelated build tool for
premake5, and do not run a downloaded script/installer from a source other than premake's own
GitHub releases. The resulting gsc-tool binary is at `build/bin/amd64/release/gsc-tool` (the exact
subpath can vary by premake5/toolchain version - check `build/bin/` if that path isn't there).

#### Setting the compiler path in the app

In the GSC tab's **Compiler** field, either type a bare command (resolved via `PATH`, e.g. if you
put `gsc-tool` somewhere on it) or paste/**Browse…** to the full binary path above. The app does
not just check that the file exists - every time you change this field it actually **executes the
binary with `--version`** and reports exactly one of:
* `Found: <path> [runs: <first line of output>]` - it works.
* `<path> exists but is not executable (run: chmod +x '<path>')` - fix the permission with the
  exact command shown.
* `<path> is missing a shared library it needs: <libname.so>` - a real, parsed linker error (not
  guessed); rebuild gsc-tool's dependencies or install that library.
* `<path> could not be executed by the OS: ...` - e.g. a binary built for the wrong CPU
  architecture, or a script with a broken `#!` line.
* not found at all - check the path, or that the build above actually produced a binary.

The path you set is saved to `~/.config/bo2-injector/config.toml`'s `[gsc] compiler` as soon as you
change it, exactly like every other setting in this app. Paths containing spaces work correctly:
the app never builds a shell command by concatenating paths together - the compiler and your
script's path are always passed as separate argument list entries to the OS, never through a
shell, so spaces or unusual characters in either path cannot break or inject into the command.

1. Load ps4debug and start BO2. Go to the **main menu or a pre-game lobby** (a multiplayer fastfile
   must be loaded so the script asset is in memory).
2. Add a **source** `.gsc` (compiled with `gsc-tool -m comp -g t6 -s pc <file>`, configurable, and
   saved next to it as `.gscbin`) or an already-**compiled** T6 script (magic
   `80 47 53 43 0D 0A 00 06`; the header is parsed and checked).
3. **Replace asset** defaults to `maps/mp/gametypes/_clientids.gsc`, the conventional BO2 MP target
   carried over from the PC/PS3/Xbox 360 modding scene. This exact path is **not independently
   confirmed for the PS4 port** - the only evidence this app can produce either way is whether a
   scan actually finds that name string in the running game's memory (see the troubleshooting
   table below for what a failed scan does and doesn't tell you). Your script replaces whatever
   asset you point this at, so it must define the functions the game calls on it: `init()` for
   `_clientids.gsc`.
4. Click **Inject GSC**. Then start a private match or custom game. The script runs when the match
   loads it.
5. **Restore original** puts the game's original pointer back (verified by reading it back).
   **Dump current…** saves the buffer the asset currently points to. Use it to back up the game's
   own script, or to inspect it with `gsc-tool -m decomp`.

What happens on Inject, and what is verified:

| Step | Check |
|---|---|
| Read the readable memory regions of the game PID in 1 MiB chunks and find `"<asset name>\0"` | — |
| Find 8-byte-aligned pointers to that string | — |
| Accept a candidate only if, within 64 bytes, there is **exactly one** pointer to memory starting with the T6 magic **and** a 32-bit length for which that buffer's header is fully valid | Rejects string tables and other decoys. Gives the struct layout from live data (e.g. `name+0 len+8 buf+16`). |
| Parse the game's own script header in both byte orders | Learns the port's byte order. Your script must match, so a PS3 (big-endian) script is refused. |
| `CMD_PROC_ALLOC`, write the script, **read back and compare SHA-256** | |
| Rewrite length + pointer in **one** write, re-read the struct and re-validate it | Rolls back automatically if validation fails |
| Save a restore record (`~/.local/state/bo2-injector/gsc_restore.json`) | Restore checks the game PID, so records from an earlier game session are discarded, not applied |

Notes:
* **The memory search takes time.** It runs over the network at whatever speed ps4debug manages
  (often a few MB/s to tens of MB/s on a LAN), and it may read hundreds of MB. Progress is shown and
  **Cancel** works. Limit it with `max_scan_mb` / `max_region_mb`. If you get the asset header address
  from a verified source, put it in `[gsc] asset_address` to skip the search. It is still validated
  before use.
* ps4debug's own `CMD_PROC_SCAN` is **not used**. Upstream, it re-reads the first page of each region
  and its exact-compare loop skips the last byte. The search is done client-side with `CMD_PROC_READ`.
* If automatic layout detection fails on the real console, set `name_offset` / `buffer_offset` /
  `len_offset` in `[gsc]`.
* The allocation is not freed on restore, because the script VM may still reference code it already
  linked. Freeing it could crash the game. It is a few KB and disappears when the game closes.

### Method 2: DeadOps SPRX loader (file drop, third-party, unverified)

[DeadOps](https://github.com/ItsJokerZz/DeadOps) (MIT) is a **separate, third-party GoldHEN
plugin that this project does not write, build, or ship**. Per its public source: it detours
`DB_FindXAssetHeader` and, for BO2 multiplayer, redirects any `maps/mp/.../<name>.gsc` asset load
to a file you drop at `/data/DeadOps/t6_mp/<same path>`; if that file isn't already compiled it
compiles it on console from plain GSC source; it logs what happened to `/data/DeadOps/log.txt`
("`[T6] loaded %s from %s (%zu bytes)`" or "`[T6] compile FAILED %s: %s`"). **DeadOps' own README
names no firmware, Title ID or game-version support matrix**, so this tool cannot confirm it is
compatible with FW 14.02 / GoldHEN 2.4b18.14 / BO2 1.11 - you take on that risk yourself.

To use it: build or obtain `DeadOps.sprx` yourself, load it (as a GoldHEN plugin via the existing
PRX tab, or via NexusFramework), select **DeadOps SPRX loader** as the transfer method, and click
**Transfer to DeadOps**. The app will:
1. Check `/data/DeadOps` exists over FTP (only evidence the plugin is *installed*, not that it is
   *loaded*).
2. Upload your file to `/data/DeadOps/<game_folder>/<name>`, read it back, and compare SHA-256.
3. Poll `log.txt` for up to `poll_seconds` for a line naming your file. A "loaded" line is reported
   **verified**; a "compile FAILED" line is reported as a failure; a timeout is reported as **not
   verified** (not necessarily failed - DeadOps only (re)loads a path when the game next requests
   it, so nothing happens until you load a map that uses it).

### Execution beacon (either method)

Compiling a **source** script always splices an execution beacon in automatically - there is
nothing to tick. It adds one line into `init()`:
```
level.bo2ix_beacon = "BO2IX" + getTime() + "_<16-hex-nonce>";
```
The two halves are literal strings in the compiled bytecode; the joined value can only exist in
memory if the VM executed that line. After injecting, click **Verify execution**: it searches the
game's memory (over ps4debug) for the joined marker. A hit is strong evidence the script ran; a
miss is reported as "not observed" (never as proof of failure), because whether the PS4 port keeps
script strings as plain readable bytes is not documented.

### Menu library (SPOMEN, optional)

The **Menu library** tab browses menu packs from [`library/`](library/), a bundled copy of
[SPOMEN](https://github.com/aban-waleed/SPOMEN) (github.com/aban-waleed/SPOMEN)'s own menu-pack
library, included in this repository with permission from SPOMEN's author. SPOMEN is a separate BO2
PS4 injector that collected these 128 packs (162 scripts) from the wider community and converted them
to PS4-format compiled GSC; see [`library/README.md`](library/README.md) for SPOMEN's own notes on
where they came from and how they were converted.

The tab lists every pack under `library/{mp,zm,gm}/<name>/`, grouped by mode (Multiplayer / Zombies /
Game Modes); selecting one shows its `NOTES.txt` and every `.gsc` file inside it with the exact asset
slot it replaces (e.g. `maps/mp/gametypes/_clientids.gsc`) and whether this project's own parser accepts
it as valid compiled T6 GSC - a pack is never reported as available, and no file is ever reported as
usable, unless it is actually present and parses correctly. Double-click a file (or select it and click
**Load selected file into GSC tab**) to load it straight into the existing GSC tab, with **Replace
asset** set to that file's own target slot - from there, injection works exactly as described above
(direct memory patch or DeadOps), with every existing check still applied. **Library root** can be
pointed at a different checkout instead (e.g. a newer SPOMEN clone) if you want one.

### Payload manifest (optional, recommended)
Put a `<file>.manifest.json` next to the payload:
```json
{
  "name": "My Menu", "version": "1.0",
  "method": "goldhen_plugin",
  "platform": "PS4",
  "title_ids": ["CUSA57548"],
  "game_versions": ["01.11"],
  "sha256": "<sha256 of the payload file>",
  "dependencies": ["goldhen"],
  "known_issues": []
}
```

## 6. Configuration

`~/.config/bo2-injector/config.toml` holds the ports, GoldHEN paths, the ps4debug payload path,
the `[gsc]` asset-search/compiler settings, the `[deadops]` folder/log/timeout settings, game
profiles (Title IDs, `title_match` strings, supported versions) and `[[known_issues]]` hashes to
block. Logs are written to `~/.local/state/bo2-injector/injector.log` and history to
`~/.local/state/bo2-injector/history.jsonl`.

**Adding another game version or game later:** add or extend a `[games.<key>]` profile. Adding a new
payload format means adding a detector in `formats/binfmt.py`, a `Method` in `compat.py`, and a
verified workflow in `injector.py`.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| PS4 "Unreachable" | The jailbreak doesn't survive a reboot on 14.02, so re-run it. Check the IP, the same subnet/VLAN, and that AP/client isolation is off. |
| GoldHEN "Not detected" but FTP open | Another FTP payload is running, or GoldHEN failed to load. Re-run GoldHEN. |
| "BinLoader at ip:9090 not reachable (Connection refused)" | Enable *BinLoader Server* in the GoldHEN menu if you haven't. If it's already enabled: this is a one-shot, unacknowledged service (see §4) - it isn't probed in the background, so "refused" means the console genuinely wasn't listening at the exact moment you clicked **Send**. Wait a few seconds and click it again; if it still refuses every time, re-toggle *BinLoader Server* off/on in the GoldHEN menu on the console (its listener may need re-arming), then retry. |
| ps4debug "never answered" | The ps4debug build doesn't match your firmware. Use a 14.02 build of ps4debug-NG. Some builds need a few seconds: raise `wait_seconds`. |
| Game "Mounted – probably running" | Without ps4debug the app can't confirm the process. Load ps4debug. |
| Version shows 01.00 | The update isn't installed, or the version was read from base-game metadata (check *Version source*). Install update 1.11. |
| Verify says "NOT mapped" | Restart the game after installing. Make sure plugin loading is enabled in GoldHEN. Check the Title ID section in `plugins.ini`. The plugin may also have failed to load (wrong version or SDK). |
| Game crashes on boot after install | The menu doesn't match your game version. Click **Unload / disable** (or delete the line from `/data/GoldHEN/plugins.ini` over FTP) and restart. A backup of `plugins.ini` is kept as `plugins.ini.bak-<timestamp>`. |
| GUI won't start: `libEGL`/`xcb` errors | Run `./install.sh` again (it installs the Qt libs), or `sudo apt install libegl1 libxcb-cursor0`. |
| GSC "not found in game memory" | Read the message itself first: it now states whether `max_scan_mb` was actually the limit (only then does raising it help), how much memory was excluded by `scan_exec`/`max_region_mb` and - since it tests this, not guesses - whether the asset name was actually found in that excluded memory (enable `scan_exec`/raise `max_region_mb` in the GSC tab only if so). If none of that explains it, the remaining, unconfirmed possibility is that a multiplayer map/lobby isn't currently loaded (the asset only exists in memory while its fastfile is mapped in) - this app has no way to check that directly. |
| GSC "byte-order mismatch" | Your script was compiled `-s ps3` (or another big-endian target). Recompile `-s pc`. |
| DeadOps "does not exist on the console" | `/data/DeadOps` wasn't found over FTP: DeadOps isn't installed, or hasn't been loaded yet this boot. |
| DeadOps transfer "not verified" after a timeout | The upload itself still succeeded (verified by hash); DeadOps only logs a load when the game next requests that script path - load a map that uses it, or raise `[deadops] poll_seconds`. |
| "Verify execution" says beacon not observed | Not proof the script didn't run - the function containing it may not have executed yet, or string storage on this build may differ from what was assumed. |

## 8. Limitations (be aware)

* **I could not test against real hardware.** The protocol code follows the ps4debug sources and
  the GoldHEN documentation, and the whole workflow passes a test suite against a **simulated** console
  (`tests/sim_console.py`). That simulator was written from the same documentation, so it proves the
  logic and error handling, not bit-exact compatibility with ps4debug-NG. Please report anything that
  differs on a real console.
* **No live plugin injection.** GoldHEN loads plugins only at game start; it has no documented way to
  load one into a running game. A game restart is always required.
* **No remote game close/launch.** Neither GoldHEN nor ps4debug documents one. Restart the game from the
  PS4 UI. The only remote control is a full console *reboot* (via ps4debug), after which you must
  re-jailbreak.
* **GSC injection is unverified on the real PS4 port.** It assumes the port keeps T6's
  ScriptParseTree design: a name pointer, a length and a buffer pointer in one struct, with the buffer
  being a T6 gscobj. Every one of those assumptions is checked against live memory and nothing is
  written if they don't hold, but I could not confirm them on hardware. Also unconfirmed: whether
  gsc-tool's `-s pc` output is accepted by the port's script VM. The byte-order check is a necessary
  condition, not a guarantee. A broken script can crash the game when the match loads.
* **Injected GSC takes effect when the script is next loaded** (match or map load), not instantly.
* **No GSC execution has been verified on real hardware, by either method.** The direct-patch method's
  own result checks (SHA-256 read-back, struct re-validation after write) only prove the *write*
  succeeded, not that the game's script VM subsequently executed the new bytecode; the execution
  beacon is the closest thing to real proof this app can produce, and it still has not been run
  against a real PS4. The simulated-console tests in `tests/test_gsc.py` and `tests/test_gsc_scripts.py`
  prove the injector's own logic (memory scanning, struct validation, SHA-256 checks, FTP upload +
  log-line parsing, timeout/error handling) against a hand-built fixture, not against real firmware,
  GoldHEN or ps4debug-NG - never read a passing test here as evidence that a script executed on
  hardware.
* **The DeadOps method depends entirely on a third-party plugin** (github.com/ItsJokerZz/DeadOps,
  MIT) this project does not write, build, audit, or ship. Its own documentation gives no
  firmware/Title ID/game-version compatibility list, so this app's "verified" result for that method
  means only "DeadOps' own log said it loaded the file" - not that this project has confirmed DeadOps
  itself works on FW 14.02 / GoldHEN 2.4b18.14 / BO2 1.11.
* **ELF injection** depends on ps4debug's in-process loader. Code loaded this way cannot be unloaded live.
* **Raw `.bin` payloads** have no header, so their architecture can't be verified. They're only accepted
  for BinLoader (ps4debug), never as game menus.
* **Version detection** depends on the PS4 filesystem layout (`pfsmnt`, `appmeta`). The source path is
  always shown so you can judge it.
* The **Title ID** `CUSA57548` is community-reported, not confirmed for all regions. The app always
  shows the ID read from your console.

## 9. Development

```bash
./install.sh --dev
.venv/bin/python -m pytest -q          # 70 tests against the simulated console (incl. GUI tests)
.venv/bin/python tests/sim_console.py --dbg   # run a fake PS4 on localhost for UI work
```

Verified-working dependency versions (resolved by `./install.sh`/pip at the time of the last
dependency review, within the existing `>=` floors in `requirements*.txt` - not blindly bumped,
just confirmed against the full test suite): PySide6 6.12.1, pytest 9.2.0, pyftpdlib 2.2.0.

```
ps4-bo2-injector/
├── bo2inject/
│   ├── __main__.py        entry point (GUI + status/analyze CLI)
│   ├── config.py          TOML config load/save, with type-checked field assignment
│   ├── compat.py          payload compatibility checker + manifests
│   ├── game.py            Title ID / version / process detection
│   ├── injector.py        verified workflows (probe, ps4debug, plugin, ELF, reboot)
│   ├── gsc_inject.py      GSC asset search, validation, inject/restore/dump, execution beacon scan
│   ├── gsc_compiler.py    gsc-tool wrapper for .gsc source
│   ├── gsc_scripts.py     multi-file manager, per-file compatibility report, beacon builder
│   ├── gsc_loaders.py     DeadOps file-drop + log-verified transfer (third-party plugin)
│   ├── menu_library.py    reads library/ (bundled SPOMEN menu packs) or another checkout
│   ├── formats/gsc.py     T6 gscobj header parser/validator
│   ├── history.py         JSONL injection history
│   ├── logsetup.py        rotating log + GUI log bridge
│   ├── formats/binfmt.py  PS4 ELF/SELF, PS3 SELF/ELF, T6 GSC identification
│   ├── formats/sfo.py     PARAM.SFO reader/writer
│   ├── net/goldhen.py     GoldHEN FTP, BinLoader, plugins.ini editor
│   ├── net/ps4debug.py    ps4debug protocol client (bounded read/write/alloc sizes)
│   └── gui/               PySide6 window + dark theme (resizable GSC panel, status bar)
├── config/config.toml     default configuration
├── library/               bundled SPOMEN (github.com/aban-waleed/SPOMEN) menu packs, see Menu library below
├── tests/                 simulated console + test suite, including test_gui.py (offscreen Qt)
├── install.sh / run.sh
├── CHANGELOG.md           dated list of changes, newest first
└── requirements*.txt
```

Sources: GoldHEN README and plugin repository (github.com/GoldHEN); ps4debug protocol
(github.com/jogolden/ps4debug, `protocol.h` and `libdebug/csharp`); scene reports on GoldHEN
2.4b18.14 / FW 14.02 and the Iron Galaxy BO2 port; gsc-tool (github.com/xensik/gsc-tool);
SPOMEN (github.com/aban-waleed/SPOMEN) and DeadOps (github.com/ItsJokerZz/DeadOps) source, read
directly to determine the actual script-asset layout and loader mechanisms described above.

See [CHANGELOG.md](CHANGELOG.md) for the dated history of fixes and improvements.

## License

MIT, see [LICENSE](LICENSE).
