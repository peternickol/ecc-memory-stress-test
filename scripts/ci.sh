#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
shellcheck --version
python_binary=python
if [[ -n "${CI_PYTHON:-}" ]]; then
  uv python install "$CI_PYTHON"
  python_binary=$(uv python find --managed-python "$CI_PYTHON")
fi
"$python_binary" --version
# Pure fixture tests only. Never execute the generated installer or a workload.
"$python_binary" -B scripts/build.py --check
"$python_binary" -B scripts/verify.py
sha256sum -c SHA256SUMS
git diff --check
git diff --exit-code -- ecc-memory-stress-test.sh SHA256SUMS
