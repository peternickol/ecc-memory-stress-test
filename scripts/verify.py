#!/usr/bin/env python3
"""Offline software verification. Never runs the installer or a stress workload."""

import ast
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    for folder in ("src", "scripts", "tests"):
        for path in sorted((ROOT / folder).glob("*.py")):
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path), feature_version=(3, 9))
            compile(source, str(path), "exec")
    checks = [
        [sys.executable, "scripts/build.py", "--check"],
        ["bash", "-n", "src/installer.sh.in"],
        ["bash", "-n", "ecc-memory-stress-test.sh"],
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
    ]
    if not shutil.which("shellcheck"):
        print("ShellCheck is required for verification; install it before running checks.", file=sys.stderr)
        return 1
    checks.insert(3, ["shellcheck", "--shell=bash", "src/installer.sh.in", "ecc-memory-stress-test.sh"])
    for check in checks:
        print("+ " + " ".join(check), flush=True)
        subprocess.run(check, cwd=ROOT, check=True)
    for line in (ROOT / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split("  ", 1)
        actual = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"Checksum mismatch: {name}")
        print(f"Checksum OK: {name}")
    print("Offline software checks passed. Physical hardware validation remains outstanding.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
