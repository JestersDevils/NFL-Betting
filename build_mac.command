#!/bin/bash
# Build the self-contained macOS binary on a Mac (the same thing GitHub Actions builds): dist/NFLLinesLab
# plus a ready-to-share zip in dist/. Needs Python 3.10+ (run_mac.command installs it).
set -e
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { echo "Run run_mac.command once first."; exit 1; }
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt pyinstaller
.venv/bin/python packaging/build.py
arch=$(uname -m); name="NFLLinesLab-macOS-$([ "$arch" = arm64 ] && echo AppleSilicon || echo Intel)"
rm -rf "dist/$name" && mkdir -p "dist/$name"
cp dist/NFLLinesLab "packaging/mac/Start NFL Lines Lab.command" packaging/mac/README-mac.txt "dist/$name/"
chmod +x "dist/$name/NFLLinesLab" "dist/$name/Start NFL Lines Lab.command"
codesign --force --sign - "dist/$name/NFLLinesLab"
(cd dist && ditto -c -k --keepParent "$name" "$name.zip")
echo "Built dist/$name.zip"
