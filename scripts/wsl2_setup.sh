#!/bin/sh
# One-time setup of argus on WSL2 (or any Linux). Safe to run again.
# Syncs the Python environment with uv, links `argus` into ~/.local/bin and makes the private browsers folder.
# It never installs uv, never downloads a browser (argus drives the system Chrome or Edge channel) and never edits
# shell rc files. The doctor needs a workspace's .argus/, so it is a next step. ARGUS_REPO overrides the checkout.
set -eu

say() { printf 'argus setup: %s\n' "$*"; }
warn() { printf 'argus setup: warning: %s\n' "$*" >&2; }
die() {
  printf 'argus setup: %s\n' "$*" >&2
  exit 1
}

repo=${ARGUS_REPO:-$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)}
[ -f "$repo/pyproject.toml" ] || die "no pyproject.toml in $repo; set ARGUS_REPO to the argus checkout"
command -v uv >/dev/null 2>&1 || die "uv is not on PATH; install uv first (this script does not install it)"
command -v python3 >/dev/null 2>&1 || die "python3 is not on PATH; argus and its hooks need Python 3.12 or newer"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || die "python3 is older than 3.12"
case $repo in
/mnt/*) warn "$repo is on a Windows drive; clone argus under your Linux home for speed and file locking" ;;
esac

export UV_NATIVE_TLS=true PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
say "syncing the Python environment in $repo"
(cd "$repo" && uv sync --frozen --native-tls --no-build)

bin_dir=$HOME/.local/bin
mkdir -p "$bin_dir"
ln -sfn "$repo/.venv/bin/argus" "$bin_dir/argus"
say "linked $bin_dir/argus"
case ":$PATH:" in
*":$bin_dir:"*) ;;
*) warn "$bin_dir is not on your PATH; add it in your shell's rc file (this script does not edit it)" ;;
esac

browsers=$HOME/.local/share/argus/browsers
mkdir -p "$(dirname -- "$browsers")"
[ -d "$browsers" ] || mkdir -m 700 "$browsers"
chmod 700 "$browsers"
say "browsers folder $browsers (stays empty: argus uses the system browser channel)"

say "next steps:"
printf '  1. in your app workspace: argus admin setup   (prints the Claude Code permission rules to review)\n'
printf '  2. in the same workspace: argus admin doctor    (fix its FAIL lines, then run it again)\n'
printf '  3. sign in once per persona: argus auth login <persona>\n'
printf '  4. in Claude Code: /plugin marketplace add %s, then /plugin install argus@argus\n' "$repo"
