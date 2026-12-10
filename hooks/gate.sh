#!/bin/sh
# Pre-gate for every argus hook (spec 11.1): no .argus/ at or above $PWD or $CLAUDE_PROJECT_DIR exits 0 at once.
case $0 in */*) here=${0%/*} ;; *) here=. ;; esac
for d in "$PWD" "${CLAUDE_PROJECT_DIR:-}"; do
  while [ -n "$d" ]; do
    [ -d "$d/.argus" ] && ARGUS_WS=$d && export ARGUS_WS && exec python3 -I -S "$here/guard.py"
    d=${d%/*}
  done
done
exit 0
