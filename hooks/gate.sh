#!/bin/sh
# Pre-gate for every argus hook (spec 11.1): no .argus/ at or above $PWD or $CLAUDE_PROJECT_DIR exits 0 at once.
# guard.py is imported, not run as a script: Python caches an imported module's bytecode, and compiling the guard
# from source on every hook call costs more than the guard's own work.
case $0 in */*) here=${0%/*} ;; *) here=. ;; esac
for d in "$PWD" "${CLAUDE_PROJECT_DIR:-}"; do
  while [ -n "$d" ]; do
    [ -d "$d/.argus" ] && ARGUS_WS=$d && export ARGUS_WS && exec python3 -I -S -c 'import sys; sys.path[:0] = [sys.argv[1]]; import guard; guard.main()' "$here"
    d=${d%/*}
  done
done
exit 0
