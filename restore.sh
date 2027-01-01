#!/bin/bash
set -eu
umask 077
root="$(cd -P -- "$(dirname -- "$0")" && pwd)"
exec /usr/bin/python3 -I -B "$root/scripts/snapshots.py" restore "$@"
