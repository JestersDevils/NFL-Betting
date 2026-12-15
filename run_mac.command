#!/bin/bash
# NFL Lines Lab on macOS from source - double-click (or run ./run_mac.command [--no-trading]).
# Installs what it needs on first run: Python 3 (via Homebrew if you have it, otherwise the official
# python.org installer, which asks for your password), a private virtual environment, and the libraries.
# Prefer no installs at all? Download the self-contained Mac zip from the GitHub Releases page instead.
set -e
cd "$(dirname "$0")"
xattr -dr com.apple.quarantine . 2>/dev/null || true

PY_VERSION_FALLBACK="3.13.1"

find_python() {
  for c in python3.13 python3.12 python3.11 python3.10 python3 /usr/local/bin/python3 /opt/homebrew/bin/python3 \
           /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      command -v "$c"; return 0
    fi
  done
  return 1
}

install_python() {
  if command -v brew >/dev/null 2>&1; then
    echo "Installing Python with Homebrew..."
    brew install python@3.13
  else
    # latest 3.13.x macOS installer from python.org (universal: Apple Silicon + Intel)
    ver=$(curl -fsSL https://www.python.org/ftp/python/ | grep -oE '3\.13\.[0-9]+/' | tr -d / | sort -t. -k3 -n | tail -1)
    ver=${ver:-$PY_VERSION_FALLBACK}
    pkg="python-$ver-macos11.pkg"
    curl -fsI "https://www.python.org/ftp/python/$ver/$pkg" >/dev/null 2>&1 || { ver=$PY_VERSION_FALLBACK; pkg="python-$ver-macos11.pkg"; }
    echo "Downloading Python $ver from python.org..."
    curl -fL -o "/tmp/$pkg" "https://www.python.org/ftp/python/$ver/$pkg"
    echo "Installing Python $ver (macOS will ask for your password)..."
    sudo installer -pkg "/tmp/$pkg" -target /
    rm -f "/tmp/$pkg"
    # python.org builds need their certificate bundle installed for HTTPS
    cmd="/Applications/Python ${ver%.*}/Install Certificates.command"
    [ -f "$cmd" ] && "$cmd" >/dev/null 2>&1 || true
  fi
}

PY=$(find_python) || { install_python; PY=$(find_python) || { echo "Python 3.10+ could not be installed. Install it from https://www.python.org and run this again."; read -r; exit 1; }; }
echo "Using $($PY --version) at $PY"

if [ ! -x .venv/bin/python ]; then
  echo "Creating the virtual environment..."
  "$PY" -m venv .venv
fi
echo "Installing / updating libraries..."
.venv/bin/python -m pip install -q --disable-pip-version-check --upgrade pip
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt
# torch / scikit-learn: only for retraining the LSTM and the in-game models (torch has no Intel-Mac packages); the app runs without them
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements-train.txt 2>/dev/null || \
  .venv/bin/python -m pip install -q --disable-pip-version-check scikit-learn 2>/dev/null || echo "training libraries not installed: the models keep their shipped weights"

if [ ! -f .env ] && [ -f .env.example ]; then
  cp .env.example .env
  echo "Created .env from .env.example - add your Odds API key on the Settings page."
fi

echo "Starting NFL Lines Lab (close this window or press Ctrl+C to stop)..."
exec .venv/bin/python app_main.py "$@"
