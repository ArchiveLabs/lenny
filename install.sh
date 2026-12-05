#!/bin/sh
set -e
echo "Welcome to Lenny Installer for Mac & Linux"

# ─── Argument & environment parsing ──────────────────────────────────
# -y / --yes / LENNY_DEFAULTS=1 skips all prompts and accepts all defaults
# (no preload, no lending, no OL indexing — matches `ia --configure` opt-in
# ethos). Set LENNY_PRELOAD=1, LENNY_LENDING=1, LENNY_INDEXED=1 individually
# to override any default from the environment.
LENNY_DEFAULTS="${LENNY_DEFAULTS:-0}"
for arg in "$@"; do
    case "$arg" in
        -y|--yes) LENNY_DEFAULTS=1 ;;
    esac
done

# POSIX sh only: `curl … | sudo sh` runs dash on Debian/Ubuntu, which has no [[ ]].
case "$(uname -s)" in
    Linux) OS="linux" ;;
    Darwin) OS="mac" ;;
    *)
        echo "[!] Only Mac & Linux supported, detected: $(uname -s)"
        exit 1
        ;;
esac

if [ "$OS" = "linux" ]; then
  echo "[+] Updating package index (apt)..."
  sudo apt update -y

  if ! command -v make >/dev/null 2>&1; then
    echo "[+] Installing build-essential (make, gcc, etc.)..."
    sudo apt install -y build-essential bc
  fi

  for pkg in curl git; do
    if ! command -v "$pkg" >/dev/null 2>&1; then
      echo "[+] Installing $pkg..."
      sudo apt install -y "$pkg"
    fi
  done
elif ! xcode-select -p >/dev/null 2>&1; then
  echo "[!] Lenny needs git. Install Apple's command line tools, then run this installer again:"
  echo "    xcode-select --install"
  exit 1
fi

# A git checkout, not a tarball: image tags and `make update` are computed with git.
LENNY_REPO="${LENNY_REPO:-https://github.com/ArchiveLabs/lenny.git}"  # override: forks, tests
if [ ! -d "lenny" ]; then
  echo "[+] Downloading Lenny source code..."
  git clone "$LENNY_REPO" lenny
  echo "[✓] Downloaded Lenny source code."
elif [ ! -e "lenny/.git" ] || [ -e "lenny/.git/lenny-converting" ] \
     || ! git -C lenny rev-parse -q --verify HEAD >/dev/null 2>&1; then
  # Older installers unpacked a tarball here. Turn it into a checkout in place;
  # the env files are ignored by git, so they are kept. Files that differ from
  # main (local edits, files main no longer has) go into a git stash, so nothing
  # is lost and `make update` finds a clean tree. Safe to re-run if an earlier
  # conversion stopped part-way.
  echo "[+] Converting ./lenny into a git checkout (your env files are kept)..."
  git -C lenny init -q
  touch lenny/.git/lenny-converting
  git -C lenny symbolic-ref HEAD refs/heads/main
  git -C lenny remote add origin "$LENNY_REPO" 2>/dev/null || git -C lenny remote set-url origin "$LENNY_REPO"
  git -C lenny fetch -q origin main
  git -C lenny reset -q origin/main
  git -C lenny branch -q -u origin/main
  # Ignore what main ignores even if the tarball's .gitignore was edited, and
  # never stash the env files, whatever any .gitignore says.
  git -C lenny show origin/main:.gitignore > lenny/.git/info/exclude
  git -C lenny -c user.name="Lenny installer" -c user.email=installer@localhost \
      stash push -q -u -m "Files from the tarball install that differ from main" \
      -- . ':(exclude)*.env'
  : > lenny/.git/info/exclude
  rm -f lenny/.git/lenny-converting
  if [ -n "$(git -C lenny stash list)" ]; then
    echo "[!] Files that differed from main were saved. To see them: cd lenny && git stash show -p --include-untracked"
  fi
else
  # An old checkout may predate the targets used below.
  echo "[+] Updating the existing checkout in ./lenny..."
  git -C lenny pull --ff-only || {
    echo "[!] 'git pull --ff-only' failed in ./lenny. Commit or discard your local changes there, then run this installer again."
    exit 1
  }
fi

# TODO: Switch to docker/utils/docker_helpers
wait_for_docker_ready() {
    echo "[+] Waiting up to 1 minute for Docker to start..."
    i=1
    # sudo -E: keeps DOCKER_HOST, and works when the installer is run without sudo.
    until sudo -E docker info >/dev/null 2>&1; do
        if [ "$i" -gt 10 ]; then
            echo "Error: Docker not ready after 1 minute."
            exit 1
        fi
        echo "Waiting for Docker ($i/10)..."
        sleep 6
        i=$((i + 1))
    done
    echo "[+] Docker ready, beginning Lenny install."
}

if ! command -v docker >/dev/null 2>&1; then
    if [ "$OS" = "mac" ]; then
        # Homebrew refuses to run as root, and this installer runs under sudo.
        echo "[!] Docker is not installed. Install Docker Desktop, start it, then run this installer again:"
        echo "    https://docs.docker.com/desktop/setup/install/mac-install/"
        exit 1
    fi
    echo "[+] Installing Docker..."
    curl -fsSL https://get.docker.com | sh && sudo usermod -aG docker "${SUDO_USER:-$USER}"
    sudo systemctl start docker
    sudo systemctl enable docker
fi
if [ "$OS" = "mac" ]; then
    open -a Docker || true
    # Under sudo, root does not see the user's Docker Desktop context. Without the
    # /var/run/docker.sock symlink, point root at the user's socket instead.
    if [ -z "${DOCKER_HOST:-}" ] && [ ! -S /var/run/docker.sock ] && [ -n "${SUDO_USER:-}" ]; then
        export DOCKER_HOST="unix://$(eval echo "~$SUDO_USER")/.docker/run/docker.sock"
    fi
fi
wait_for_docker_ready

# ─── Install prompts ──────────────────────────────────────────────────
# Ask three yes/no questions (preload / lending / OL indexing). `-y` or
# LENNY_DEFAULTS=1 skips prompts and answers "no" to all. Individual
# env overrides (LENNY_PRELOAD, LENNY_LENDING, LENNY_INDEXED) take
# precedence over both the default AND the prompt.
#
# Reads from /dev/tty so piped installs (`curl | sh`) that land at a
# TTY still work. When no TTY is available and LENNY_DEFAULTS is not
# set, we fall back to "no" rather than blocking the install.
ask_yes_no() {
    # $1: prompt, $2: default (y|n)
    local prompt="$1" default="$2" reply
    if [ "$LENNY_DEFAULTS" = "1" ]; then
        reply="$default"
    elif [ -r /dev/tty ]; then
        if [ "$default" = "y" ]; then
            printf '[?] %s [Y/n] ' "$prompt" >/dev/tty
        else
            printf '[?] %s [y/N] ' "$prompt" >/dev/tty
        fi
        IFS= read -r reply </dev/tty || reply="$default"
        reply="${reply:-$default}"
        reply="$(printf '%s' "$reply" | tr '[:upper:]' '[:lower:]')"
        case "$reply" in y|yes) reply=y ;; *) reply=n ;; esac
    else
        echo "[!] No TTY available — defaulting '${prompt}' to '${default}'. Re-run with -y to silence this."
        reply="$default"
    fi
    [ "$reply" = "y" ]
}

# Resolve each answer — honour explicit env overrides first.
if [ -n "${LENNY_PRELOAD:-}" ]; then
    [ "$LENNY_PRELOAD" = "1" ] && PRELOAD=1 || PRELOAD=0
elif ask_yes_no "Preload standard ebooks?" "n"; then
    PRELOAD=1
else
    PRELOAD=0
fi

if [ -n "${LENNY_LENDING:-}" ]; then
    [ "$LENNY_LENDING" = "1" ] && LENDING=1 || LENDING=0
elif ask_yes_no "Enable lending (use openlibrary.org for OTP auth)?" "n"; then
    LENDING=1
else
    LENDING=0
fi

if [ -n "${LENNY_INDEXED:-}" ]; then
    [ "$LENNY_INDEXED" = "1" ] && INDEXED=1 || INDEXED=0
elif ask_yes_no "Index your borrowable books in Open Library?" "n"; then
    INDEXED=1
else
    INDEXED=0
fi

# These env vars flow through to configure.sh's heredoc so they end up in ol.env.
# LENNY_LENDING_MODE=ol means OL lending is active; none means credentials stored but inactive.
if [ "$LENDING" = "1" ]; then LENDING_MODE_ENV=ol; else LENDING_MODE_ENV=none; fi
if [ "$INDEXED" = "1" ]; then INDEXED_ENV=true; else INDEXED_ENV=false; fi
export LENNY_LENDING_MODE="$LENDING_MODE_ENV"
export LENNY_OL_INDEXED="$INDEXED_ENV"

cd lenny

# An existing install needs `make update`: it runs the env sync and data
# migrations (e.g. MinIO -> Garage) that a plain start skips. Not `configure`
# first: new env files must be bootstrapped from the old .env by update.
if [ -f .env ]; then
    LENNY_MAKE_TARGETS="update start"
else
    LENNY_MAKE_TARGETS="start"
fi

# Preserve the env vars through sudo so configure.sh picks them up.
# `make start` configures, pulls the prebaked images and starts the stack. No
# tunnel: a quick tunnel lasts at most about a day and changes its address on
# restart, so a public address is the operator's choice (`make tunnel`, or a domain).
# No `make rebuild`: it wipes the database, so re-running the installer lost data.
# A nested sudo resets SUDO_USER/SUDO_UID to root; git needs SUDO_UID to trust a
# user-owned checkout.
# shellcheck disable=SC2086 # LENNY_MAKE_TARGETS is a list of make targets
sudo -E env SUDO_USER="${SUDO_USER:-$(id -un)}" SUDO_UID="${SUDO_UID:-$(id -u)}" \
     LENNY_LENDING_MODE="$LENNY_LENDING_MODE" LENNY_OL_INDEXED="$LENNY_OL_INDEXED" \
     make -j1 $LENNY_MAKE_TARGETS  # -j1: update must finish before start

# ─── Post-rebuild: Open Library auth (if lending enabled) ────────────
# The ol_configure script authenticates against archive.org, writes the
# returned IA S3 keys into .env, and restarts lenny_api so they're picked
# up. It's idempotent and supports re-running via `make ol-login`.
if [ "$LENDING" = "1" ]; then
    echo "[+] Lending enabled — configuring Open Library authentication..."
    if [ "$LENNY_DEFAULTS" = "1" ]; then
        echo "[!] Lending was enabled via LENNY_LENDING=1 but -y / LENNY_DEFAULTS=1 suppresses"
        echo "    interactive prompts. Run 'make ol-login' after installation to log in."
    else
        sudo bash docker/utils/ol_configure.sh || {
            echo "[!] Open Library login failed or was cancelled."
            echo "    Lenny is still installed — run 'make ol-login' to retry."
        }
    fi
fi

if [ "$PRELOAD" = "1" ]; then
    echo "[+] Starting preload step (with allocated TTY)..."
    sudo script -q -c "make preload" /dev/null
else
    echo "[+] Skipping preload (not requested). Run 'make preload' later if you change your mind."
fi

echo "[✓] Lenny installation complete!"
echo "    Admin: open /admin and sign in as 'admin' with ADMIN_PASSWORD from auth.env."
echo "    Then set your name, email and password under My account; add people under Team."
echo "    No ADMIN_PASSWORD? Run: lenny admin-create NAME=\"Your Name\" EMAIL=you@example.org"
echo "    Lenny is on port 8080 of this machine. For a temporary public address run"
echo "    'make tunnel' in ./lenny; for a library's own domain see docs/install.md."
