#!/bin/sh
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
extras="${1:-}"
case "$extras" in
    *[!a-z,]*) echo "Use a comma-separated extras list." >&2; exit 1 ;;
esac
python3 -c "import sys; assert sys.version_info >= (3, 10), 'Python 3.10+ is required'"
python3 -m venv .venv
target="."
if [ -n "$extras" ]; then target=".[$extras]"; fi
.venv/bin/python -m pip install "$target"
.venv/bin/python -c "from super_agent.web_api.host import WebServer"
.venv/bin/python scripts/install_push_guard.py --auto --repo .
printf '%s\n' 'Installed. Start with .venv/bin/python -m super_agent, then open the printed Dashboard link.'
