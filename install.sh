#!/bin/sh
# Make this machine an agentcall node. Unprivileged by default; --system uses sudo apt-get.
#   ./install.sh [--system] [--dot-url https://chatgpt.com/dots/...] [--language ru] [--no-service] [--autostart-login] [--check]
# Python: $AGENTCALL_PYTHON, else /usr/bin/python3, else python3 on PATH; the first that is 3.12+ (the
# service and scripts/agent-call use the same rule).
set -eu
cd "$(dirname "$0")"
for py in "${AGENTCALL_PYTHON:-}" /usr/bin/python3 python3; do
  if [ -n "$py" ] && command -v "$py" >/dev/null 2>&1 \
     && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
    exec "$py" -m agentcall install "$@"
  fi
done
echo "agentcall: Python 3.12 or later is needed (or set AGENTCALL_PYTHON)"
exit 1
