#!/usr/bin/env bash
# OpenSquad CLI installer for Linux / macOS.
#
#   curl -fsSL https://opensquad-ai.github.io/opensquad/install.sh | bash
#   curl -fsSL https://opensquad-ai.github.io/opensquad/install.sh | bash -s -- --version 0.9.0
#
# Installs the `opensquad` command into an isolated uv-managed environment
# under your home directory. No sudo, no changes to any system Python.

set -euo pipefail

PACKAGE="opensquad"
CLI="opensquad"
VERSION="${OPENSQUAD_VERSION:-}"
PYTHON="${OPENSQUAD_PYTHON:-3.12}"
UV_INSTALL_URL="${OPENSQUAD_UV_INSTALL_URL:-https://astral.sh/uv/install.sh}"
DRY_RUN=0
UNINSTALL=0

if [ -t 1 ]; then
  RED=$'\033[31m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; BOLD=$'\033[1m'; NC=$'\033[0m'
else
  RED=''; GREEN=''; YELLOW=''; BOLD=''; NC=''
fi

info() { printf '%s[OK]%s %s\n' "$GREEN" "$NC" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$YELLOW" "$NC" "$*"; }
step() { printf '\n%s%s%s\n' "$BOLD" "$*" "$NC"; }
die()  { printf '%s[ERROR]%s %s\n' "$RED" "$NC" "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
OpenSquad CLI installer (Linux / macOS)

Usage:
  curl -fsSL https://opensquad-ai.github.io/opensquad/install.sh | bash
  curl -fsSL .../install.sh | bash -s -- [options]

Options:
  --version <x.y.z>   Install a specific version (default: latest stable)
  --python <x.y>      Python used for the tool environment (default: 3.12)
  --dry-run           Print what would run, change nothing
  --uninstall         Remove the opensquad CLI
  -h, --help          Show this help

Environment:
  OPENSQUAD_VERSION            Same as --version
  OPENSQUAD_PYTHON             Same as --python
  OPENSQUAD_UV_INSTALL_URL     uv installer URL (mirror)
  UV_DEFAULT_INDEX             Package index, e.g. a PyPI mirror
  UV_PYTHON_INSTALL_MIRROR     Python download mirror used by uv

The CLI is installed with `uv tool install`, which keeps its own Python
environment. Nothing is written outside your home directory.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version)
      [ $# -ge 2 ] || die "--version requires a value"
      VERSION="$2"; shift 2 ;;
    --version=*) VERSION="${1#*=}"; shift ;;
    --python)
      [ $# -ge 2 ] || die "--python requires a value"
      PYTHON="$2"; shift 2 ;;
    --python=*) PYTHON="${1#*=}"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown option: $1 (try --help)" ;;
  esac
done

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  for candidate in "${UV_INSTALL_DIR:-}" "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

install_uv() {
  command -v curl >/dev/null 2>&1 || die "curl is required to install uv."
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '  would run: curl -LsSf %s | sh\n' "$UV_INSTALL_URL"
    return 0
  fi
  curl -LsSf "$UV_INSTALL_URL" | sh
}

SPEC="$PACKAGE"
if [ -n "$VERSION" ]; then
  SPEC="$PACKAGE==$VERSION"
fi

if [ "$UNINSTALL" -eq 1 ]; then
  UV="$(find_uv)" || die "uv is not installed; nothing to uninstall."
  step "Removing $PACKAGE"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '  would run: %s tool uninstall %s\n' "$UV" "$PACKAGE"
  else
    "$UV" tool uninstall "$PACKAGE"
    info "Removed the $CLI CLI."
  fi
  exit 0
fi

step "[1/3] Locating uv"
if ! UV="$(find_uv)"; then
  warn "uv not found; installing it first (https://docs.astral.sh/uv/)"
  install_uv
  UV="$(find_uv)" || {
    if [ "$DRY_RUN" -eq 1 ]; then
      printf '  would run: uv tool install --upgrade %s --python %s\n' "$SPEC" "$PYTHON"
      exit 0
    fi
    die "uv was installed but cannot be found. Open a new terminal and re-run the installer."
  }
fi
info "uv: $UV"

if [ "$DRY_RUN" -eq 0 ]; then
  "$UV" tool --help >/dev/null 2>&1 || die "This uv is too old for 'uv tool'. Run: $UV self update"
fi

step "[2/3] Installing $PACKAGE"
if [ "$DRY_RUN" -eq 1 ]; then
  printf '  would run: %s tool install --upgrade %s --python %s\n' "$UV" "$SPEC" "$PYTHON"
else
  if ! "$UV" tool install --upgrade "$SPEC" --python "$PYTHON"; then
    die "Install failed. On a slow network retry with a mirror, e.g. UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple"
  fi
fi

BIN_DIR="$("$UV" tool dir --bin 2>/dev/null || true)"
if [ -z "$BIN_DIR" ]; then
  BIN_DIR="$HOME/.local/bin"
fi
# uv prints a native path; MSYS (Git Bash) needs the POSIX spelling to compare
# against $PATH and to emit a usable `export` line.
BIN_DIR_POSIX="$BIN_DIR"
if command -v cygpath >/dev/null 2>&1; then
  BIN_DIR_POSIX="$(cygpath -u "$BIN_DIR")"
fi
CLI_PATH="$BIN_DIR_POSIX/$CLI"

step "[3/3] Verifying"
if [ "$DRY_RUN" -eq 1 ]; then
  printf '  would run: %s --version\n' "$CLI_PATH"
else
  if "$CLI_PATH" --version >/dev/null 2>&1; then
    info "$("$CLI_PATH" --version 2>&1 | head -n 1)"
  else
    warn "Installed, but '$CLI_PATH --version' did not run. Try '$CLI_PATH doctor'."
  fi
fi

case ":$PATH:" in
  *":$BIN_DIR_POSIX:"*) ;;
  *)
    warn "$BIN_DIR_POSIX is not on your PATH yet."
    printf '  Add this to your shell profile and open a new terminal:\n'
    printf '    export PATH="%s:$PATH"\n' "$BIN_DIR_POSIX"
    ;;
esac

cat <<EOF

Next steps:
  $CLI init      # create a workspace (default: ~/.opensquad/workspace)
  $CLI web       # start services and open the Web UI
  $CLI doctor    # diagnose the local install

Upgrade later:  $CLI update   (or: uv tool upgrade $PACKAGE)
Uninstall:      curl -fsSL https://opensquad-ai.github.io/opensquad/install.sh | bash -s -- --uninstall
EOF
