#!/usr/bin/env bash
# Legt .venv mit System-Python an und baut notmuch2 gegen die installierte
# libnotmuch5. Header kommen ohne Root aus dem Debian-Paket libnotmuch-dev.
set -euo pipefail
cd "$(dirname "$0")/../.."
D=$PWD/.build-deps
if [ ! -f "$D/root/usr/include/notmuch.h" ]; then
  mkdir -p "$D/pkg" && (cd "$D/pkg" && apt download libnotmuch-dev)
  dpkg-deb -x "$D"/pkg/libnotmuch-dev_*.deb "$D/root"
fi
L=$D/root/usr/lib/$(gcc -dumpmachine)
ln -sf "/usr/lib/$(gcc -dumpmachine)/libnotmuch.so.5" "$L/libnotmuch.so"
[ -d .venv ] || uv venv -q .venv -p /usr/bin/python3
CFLAGS="-I$D/root/usr/include" LDFLAGS="-L$L" \
  uv pip install -q --python .venv/bin/python -r server/requirements.txt
.venv/bin/python -c "import notmuch2; print('notmuch2 ok')"
