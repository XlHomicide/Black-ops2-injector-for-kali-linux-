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

**Requirements:** GoldHEN, plus ps4debug loaded through the app. The "payload" that does the work
on the console is ps4debug, sent over GoldHEN's BinLoader. For source files you also need the
[gsc-tool](https://github.com/xensik/gsc-tool) compiler on your PATH. Build it from source on Linux
(`premake5 gmake && make`) and set `[gsc] compiler` in the config if it isn't on PATH.

1. Load ps4debug and start BO2. Go to the **main menu or a pre-game lobby** (a multiplayer fastfile
   must be loaded so the script asset is in memory).
2. Open the **GSC injector** tab and browse to:
   * a **source** `.gsc`. It is compiled with `gsc-tool -m comp -g t6 -s pc <file>` (configurable),
     and the result is saved next to it as `.gscbin`; or
   * an already **compiled** T6 script (magic `80 47 53 43 0D 0A 00 06`). The header is parsed and
     checked (offsets, code segment, exports).
3. **Replace asset** defaults to `maps/mp/gametypes/_clientids.gsc`, the conventional BO2 MP target.
   Your script replaces it, so it must define the functions the game calls on it: `init()`.
4. Tick the offline box and click **Inject GSC**. Then start a private match or custom game. The
   script runs when the match loads it.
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
game profiles (Title IDs, `title_match` strings, supported versions) and `[[known_issues]]` hashes
to block. Logs are written to `~/.local/state/bo2-injector/injector.log` and history to
`~/.local/state/bo2-injector/history.jsonl`.

**Adding another game version or game later:** add or extend a `[games.<key>]` profile. Adding a new
payload format means adding a detector in `formats/binfmt.py`, a `Method` in `compat.py`, and a
verified workflow in `injector.py`.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| PS4 "Unreachable" | The jailbreak doesn't survive a reboot on 14.02, so re-run it. Check the IP, the same subnet/VLAN, and that AP/client isolation is off. |
| GoldHEN "Not detected" but FTP open | Another FTP payload is running, or GoldHEN failed to load. Re-run GoldHEN. |
| BinLoader port closed | Enable *BinLoader Server* in the GoldHEN menu. |
| ps4debug "never answered" | The ps4debug build doesn't match your firmware. Use a 14.02 build of ps4debug-NG. Some builds need a few seconds: raise `wait_seconds`. |
| Game "Mounted – probably running" | Without ps4debug the app can't confirm the process. Load ps4debug. |
| Version shows 01.00 | The update isn't installed, or the version was read from base-game metadata (check *Version source*). Install update 1.11. |
| Verify says "NOT mapped" | Restart the game after installing. Make sure plugin loading is enabled in GoldHEN. Check the Title ID section in `plugins.ini`. The plugin may also have failed to load (wrong version or SDK). |
| Game crashes on boot after install | The menu doesn't match your game version. Click **Unload / disable** (or delete the line from `/data/GoldHEN/plugins.ini` over FTP) and restart. A backup of `plugins.ini` is kept as `plugins.ini.bak-<timestamp>`. |
| GUI won't start: `libEGL`/`xcb` errors | Run `./install.sh` again (it installs the Qt libs), or `sudo apt install libegl1 libxcb-cursor0`. |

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
.venv/bin/python -m pytest -q          # 31 tests against the simulated console
.venv/bin/python tests/sim_console.py --dbg   # run a fake PS4 on localhost for UI work
```

```
ps4-bo2-injector/
├── bo2inject/
│   ├── __main__.py        entry point (GUI + status/analyze CLI)
│   ├── config.py          TOML config load/save
│   ├── compat.py          payload compatibility checker + manifests
│   ├── game.py            Title ID / version / process detection
│   ├── injector.py        verified workflows (probe, ps4debug, plugin, ELF, reboot)
│   ├── gsc_inject.py      GSC asset search, validation, inject/restore/dump
│   ├── gsc_compiler.py    gsc-tool wrapper for .gsc source
│   ├── formats/gsc.py     T6 gscobj header parser/validator
│   ├── history.py         JSONL injection history
│   ├── logsetup.py        rotating log + GUI log bridge
│   ├── formats/binfmt.py  PS4 ELF/SELF, PS3 SELF/ELF, T6 GSC identification
│   ├── formats/sfo.py     PARAM.SFO reader/writer
│   ├── net/goldhen.py     GoldHEN FTP, BinLoader, plugins.ini editor
│   ├── net/ps4debug.py    ps4debug protocol client
│   └── gui/               PySide6 window + dark theme
├── config/config.toml     default configuration
├── tests/                 simulated console + test suite
├── install.sh / run.sh
└── requirements*.txt
```

Sources: GoldHEN README and plugin repository (github.com/GoldHEN); ps4debug protocol
(github.com/jogolden/ps4debug, `protocol.h` and `libdebug/csharp`); scene reports on GoldHEN
2.4b18.14 / FW 14.02 and the Iron Galaxy BO2 port.

## License

MIT, see [LICENSE](LICENSE).
