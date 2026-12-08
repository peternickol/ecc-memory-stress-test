#!/usr/bin/env python3
"""Build the standalone installer byte-for-byte, or check committed artifacts."""

import argparse
import hashlib
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/installer.sh.in"
RUNNER = ROOT / "src/runner.py"
INSTALLER = ROOT / "ecc-memory-stress-test.sh"
CHECKSUMS = ROOT / "SHA256SUMS"
MARKER = b"@@RUNNER@@\n"
DELIMITER = b"ECC_MEMORY_STRESS_TEST_PYTHON"


def artifacts():
    template, runner = TEMPLATE.read_bytes(), RUNNER.read_bytes()
    if template.count(MARKER) != 1:
        raise ValueError("The installer template must contain exactly one runner marker.")
    if DELIMITER in runner.splitlines():
        raise ValueError("Runner contains the shell heredoc delimiter.")
    if not runner.endswith(b"\n") or b"\r" in runner or b"\r" in template:
        raise ValueError("Sources must use LF line endings and end in a newline.")
    compile(runner, str(RUNNER), "exec")  # Parse only; never execute the engine.
    installer = template.replace(MARKER, runner)
    sources = {INSTALLER.name: installer, "src/installer.sh.in": template, "src/runner.py": runner}
    checksums = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                        for name, data in sorted(sources.items())).encode("ascii")
    return {INSTALLER: installer, CHECKSUMS: checksums}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if generated files differ; write nothing")
    args = parser.parse_args(argv)
    stale = []
    for path, expected in artifacts().items():
        if args.check:
            if not path.exists() or path.read_bytes() != expected:
                stale.append(path.name)
        else:
            path.write_bytes(expected)
    if stale:
        print("Stale artifacts: " + ", ".join(stale) + "; run python3 scripts/build.py", file=sys.stderr)
        return 1
    print("Generated artifacts match sources." if args.check else "Built installer and SHA256SUMS.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
