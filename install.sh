#!/usr/bin/env bash
# Installer for Kali Linux (also works on Debian/Ubuntu).
# Creates a private virtualenv in ./.venv (Kali's system Python is
# "externally managed", so we never pip-install into it), installs PySide6,
# copies the default config to ~/.config/bo2-injector/ and adds a menu entry.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

echo "[*] Installing system packages (needs sudo)"
PKGS=(python3 python3-venv python3-pip libegl1 libgl1 libxkbcommon-x11-0 libxcb-cursor0
      libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 libfontconfig1 libdbus-1-3)
if command -v apt-get >/dev/null 2>&1; then
    SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
    $SUDO apt-get update -q
    $SUDO apt-get install -y -q "${PKGS[@]}"
else
    echo "[!] apt-get not found; install these manually: ${PKGS[*]}"
fi

PYV=$(python3 -c 'import sys; print("%d%02d" % sys.version_info[:2])')
if [ "$PYV" -lt 311 ]; then
    echo "[!] Python 3.11+ is required (found $(python3 --version))"; exit 1
fi

echo "[*] Creating virtualenv in $HERE/.venv"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
if [ "${1:-}" = "--dev" ]; then
    .venv/bin/pip install -q -r requirements-dev.txt
fi

CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/bo2-injector"
mkdir -p "$CFG_DIR" "$HOME/bo2-payloads"
if [ ! -f "$CFG_DIR/config.toml" ]; then
    cp config/config.toml "$CFG_DIR/config.toml"
    echo "[*] Config written to $CFG_DIR/config.toml"
fi

chmod +x run.sh
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$APPS"
cat > "$APPS/bo2-injector.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=BO2 PS4 Injector
Comment=GoldHEN plugin / ps4debug loader for Black Ops II (PS4)
Exec=$HERE/run.sh
Terminal=false
Categories=Development;
EOF

echo "[*] Self-test"
.venv/bin/python -c "import PySide6, bo2inject; print('PySide6', PySide6.__version__, '- bo2inject', bo2inject.__version__)"
echo
echo "[+] Done. Start it from the application menu ('BO2 PS4 Injector') or with: $HERE/run.sh"
echo "[*] GSC injector: compiling .gsc SOURCE files needs gsc-tool on your PATH."
echo "    Already-compiled .gscbin/.gsc scripts work without it. This script does"
echo "    NOT build it for you - see README.md 'Building gsc-tool on Kali Linux'"
echo "    for the full, verified steps. Summary (premake5 is not an apt package -"
echo "    get the real binary from premake's GitHub releases first):"
echo "      git clone https://github.com/xensik/gsc-tool.git && cd gsc-tool"
echo "      git submodule update --init --recursive"
echo "      premake5 gmake"
echo "      make -C build config=release_amd64 -j\"\$(nproc)\"   # release_arm64 on ARM"
echo "    Binary ends up at build/bin/amd64/release/gsc-tool."
echo "    The optional DeadOps transfer method needs a separately-built DeadOps.sprx"
echo "    (github.com/ItsJokerZz/DeadOps) you load on the console yourself - this"
echo "    script does not install that either."
