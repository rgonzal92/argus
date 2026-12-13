#!/bin/sh
# Pre-gate for every argus hook (spec 11.1): no .argus/ at or above $PWD or $CLAUDE_PROJECT_DIR exits 0 at once,
# except that a Jira publish or a path into .argus/vault or .argus/approvals is denied: it may name a workspace from
# outside it (`cd ~/qa && argus bug publish --mint ...`), where the guard cannot see that workspace's policy.
# guard.py is imported, not run as a script: Python caches an imported module's bytecode, and compiling the guard
# from source on every hook call costs more than the guard's own work.
case $0 in */*) here=${0%/*} ;; *) here=. ;; esac
ev=
while IFS= read -r line || [ -n "$line" ]; do ev="$ev$line
"; done # read, not cat: a builtin, so the gate runs with no PATH
for d in "$PWD" "${CLAUDE_PROJECT_DIR:-}"; do
  while [ -n "$d" ]; do
    if [ -d "$d/.argus" ]; then
      ARGUS_WS=$d && export ARGUS_WS
      printf '%s' "$ev" | exec python3 -I -S -c 'import sys; sys.path[:0] = [sys.argv[1]]; import guard; guard.main()' "$here"
      exit $?
    fi
    case $d in */*) ;; *) break ;; esac
    d=${d%/*}
  done
done
case $ev in *PreToolUse*) ;; *) exit 0 ;; esac
case $ev in
*argus*publish* | *argus*--mint* | *argus*--approve-token* | *.argus/vault* | *.argus/approvals*)
  printf '%s\n' '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "argus guard: run an argus publish, and reach .argus/vault or .argus/approvals, only from inside the argus workspace, where its policy applies"}}'
  ;;
esac
exit 0
