# Project instructions

This repository contains ECC Memory Stress Test. Keep changes focused on this tool.

- Never run the installer or an actual stress workload on an agent machine or in CI.
  Use syntax checks, pure functions, synthetic sysfs/log fixtures, and mocked child
  processes. Do not run `start`, `launch`, `run`, `setup`, or `check` against the host.
- Physical hardware validation remains outstanding. Never describe offline test
  success as evidence of physical ECC operation or hardware qualification.
- Preserve the single-command installation/start experience. The generated script
  must contain the entire Python engine and install independently of the checkout.
- Keep hardware detection generic. Speed, DIMM count, and individual DIMM capacity
  are optional operator expectations, not default requirements.
- Preserve conservative qualification: correction-capable EDAC modes and adequate
  reporting coverage are required; missing evidence, resets, interruptions, reduced
  load, and short runs cannot become `PASS`. Existing ECC errors count as failures.
- Never add BIOS changes, raw-device writes, automatic reboots, or counter resets.
- Edit `src/runner.py` and `src/installer.sh.in`, then regenerate the standalone
  installer and checksums with `python3 -B scripts/build.py`.
- Required offline checks: `python3 -B scripts/build.py --check`,
  `python3 -B scripts/verify.py`, `sha256sum -c SHA256SUMS`, and `git diff --check`.
  Verification requires Python 3.9+, Bash, and ShellCheck. No pip dependency is used.
- Keep scratch files, validation logs, and fixture environments in ignored `.work/`.
- CI runs offline verification on Python 3.9, 3.13, and 3.14. It must not install or
  run stressapptest, fio, EDAC setup, or the generated installer.
- Commit source, generated installer, and updated checksums together. Publish only
  project files; exclude transfer notes, private logs, and scratch artifacts.
- Retain the repository's MIT license. Commit and push completed changes, verify
  remote contents and CI, and report any incomplete validation explicitly.

- `scripts/ci.sh` is the common offline-only local/hosted entry point. Local
  compute uses `buildcrank-job` with `scripts/ci.nix`; UV provides the requested
  Python version, including 3.9. Keep `compute=hosted` independent of BuildCrank.
  Untrusted events must never select the persistent local runner.
