#!/usr/bin/env bash
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ ! -x "$HERE/.venv/bin/python" ]; then
    echo "Not installed yet. Run: $HERE/install.sh" >&2
    exit 1
fi
cd "$HERE" && exec "$HERE/.venv/bin/python" -m bo2inject "$@"
