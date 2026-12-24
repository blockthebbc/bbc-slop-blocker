#!/bin/sh
set -eu

source=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
home="${XDG_DATA_HOME:-$HOME/.local/share}/bbc-slop-blocker"

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
	echo "Python 3.10 or newer is needed. Get it from https://www.python.org/downloads/ and run this again."
	exit 1
fi
if ! python3 -m venv "$home"; then
	echo "Python's venv module is missing. On Debian or Ubuntu run: sudo apt install python3-venv"
	exit 1
fi
"$home/bin/python" -m pip install --upgrade "$source"
mkdir -p "$HOME/.local/bin"
ln -sf "$home/bin/bbc-slop-blocker" "$HOME/.local/bin/bbc-slop-blocker"
cd "$HOME"
exec "$home/bin/bbc-slop-blocker" "$@"
