#!/bin/sh
# SPDX-FileCopyrightText: 2026 Lenik <lenik@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Install debug symlinks under /usr pointing at the Meson build tree so the
# system ``chaddr`` command runs the local sources without packaging.
#
# Usage (from builddir or via ``ninja -C build install-debug``):
#   sudo scripts/install-debug.sh <source_root> <build_root>
set -e

SOURCE_ROOT=${1:?source root required}
BUILD_ROOT=${2:?build root required}

if [ "$(id -u)" -ne 0 ]; then
    echo "install-debug: must run as root (sudo ninja -C build install-debug)" >&2
    exit 1
fi

SOURCE_ROOT=$(readlink -f "$SOURCE_ROOT")
BUILD_ROOT=$(readlink -f "$BUILD_ROOT")

LAUNCHER="$BUILD_ROOT/chaddr"
PY_LINK="$BUILD_ROOT/pythonpath/chaddr"
BASH_COMPLETION="$BUILD_ROOT/chaddr.bash"

if [ ! -x "$LAUNCHER" ]; then
    echo "install-debug: missing launcher $LAUNCHER (run ninja -C build first)" >&2
    exit 1
fi
if [ ! -e "$PY_LINK" ]; then
    echo "install-debug: missing $PY_LINK" >&2
    exit 1
fi

# Debian system package path (matches packaged chaddr).
if [ -d /usr/lib/python3/dist-packages ] || [ -e /usr/lib/python3/dist-packages/chaddr ]; then
    PY_DEST=/usr/lib/python3/dist-packages/chaddr
else
    PY_DEST=$(/usr/bin/python3 -c 'import sysconfig; from pathlib import Path; print(Path(sysconfig.get_path("purelib"))/"chaddr")')
fi

BIN_DEST=/usr/bin/chaddr
COMPLETION_DEST=/usr/share/bash-completion/completions/chaddr

_backup_once() {
    path=$1
    if [ -e "$path" ] && [ ! -L "$path" ]; then
        backup=${path}.dist-backup
        if [ ! -e "$backup" ]; then
            echo "install-debug: backing up $path -> $backup"
            mv "$path" "$backup"
        else
            echo "install-debug: removing non-symlink $path (backup already exists)"
            rm -rf "$path"
        fi
    fi
}

_backup_once "$BIN_DEST"
_backup_once "$PY_DEST"
if [ -e "$COMPLETION_DEST" ] || [ -L "$COMPLETION_DEST" ]; then
    _backup_once "$COMPLETION_DEST"
fi

ln -sfn "$LAUNCHER" "$BIN_DEST"
ln -sfn "$PY_LINK" "$PY_DEST"
if [ -f "$BASH_COMPLETION" ]; then
    mkdir -p "$(dirname "$COMPLETION_DEST")"
    ln -sfn "$BASH_COMPLETION" "$COMPLETION_DEST"
fi

echo "install-debug: $BIN_DEST -> $LAUNCHER"
echo "install-debug: $PY_DEST -> $PY_LINK"
if [ -f "$BASH_COMPLETION" ]; then
    echo "install-debug: $COMPLETION_DEST -> $BASH_COMPLETION"
fi
echo "install-debug: done (system chaddr now uses $SOURCE_ROOT)"
