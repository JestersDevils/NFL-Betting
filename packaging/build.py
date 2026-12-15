"""Build the self-contained NFL Lines Lab executable with PyInstaller (Windows .exe or macOS binary).

    python packaging/build.py            -> dist/NFLLinesLab(.exe)

The same command runs locally (build_exe.bat) and in GitHub Actions (.github/workflows/build.yml).
User files (.env, data/, keys) are never bundled: they are created next to the executable on first run.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEP = os.pathsep   # PyInstaller --add-data separator: ';' on Windows, ':' on macOS/Linux


def version():
    """The release tag this build is for: APP_VERSION (set by the GitHub workflow), else the newest tag here."""
    v = os.environ.get("APP_VERSION", "").strip()
    if not v:
        try:
            v = subprocess.check_output(["git", "describe", "--tags", "--abbrev=0"], cwd=ROOT, text=True).strip()
        except Exception:  # noqa: BLE001
            v = ""
    return v or "dev"


def main():
    stamp = ROOT / "nflbet" / "_build.py"      # read by nflbet/updates.py; only packaged builds have it
    ver = version()
    stamp.write_text(f'VERSION = "{ver}"\n', encoding="utf-8")
    print(f"Building version {ver}", flush=True)
    try:
        build()
    finally:
        stamp.unlink(missing_ok=True)          # a source checkout never checks for updates


def build():
    data = [("nflbet/web/templates", "nflbet/web/templates"),
            ("nflbet/web/static", "nflbet/web/static"),
            ("nflbet/model/weights", "nflbet/model/weights"),     # trained LSTM (numpy only at run time)
            ("expert_sources.json", ".")]
    args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console",
            "--name", "NFLLinesLab", "--distpath", str(ROOT / "dist"), "--workpath", str(ROOT / "build"),
            "--specpath", str(ROOT / "build")]
    for src, dst in data:
        args += ["--add-data", f"{ROOT / src}{SEP}{dst}"]
    args += ["--collect-submodules", "nflbet", "--collect-submodules", "apscheduler", "--copy-metadata", "apscheduler",
             "--collect-data", "tzdata", "--collect-data", "certifi", "--exclude-module", "tkinter",
             "--exclude-module", "torch", "--exclude-module", "sklearn"]   # training only; the app runs the models in numpy
    if sys.platform == "darwin":
        args += ["--osx-bundle-identifier", "com.nfllineslab.app"]
    args.append(str(ROOT / "app_main.py"))
    print(" ".join(args), flush=True)
    subprocess.check_call(args, cwd=ROOT)
    out = ROOT / "dist" / ("NFLLinesLab.exe" if os.name == "nt" else "NFLLinesLab")
    print(f"\nBuilt {out} ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
