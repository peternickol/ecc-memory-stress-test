# Maintainer handoff

The starting implementation was supplied as a self-contained v0.1.0 Bash installer
with an embedded Python engine. The original archive and its accompanying handoff
documents were not available. This repository extracts that implementation into
editable sources and supplies a deterministic builder, offline tests, documentation,
checksums, and GitHub Actions verification. No outer transfer note is included.

The public repository is
https://github.com/peternickol/ecc-memory-stress-test. Its existing default branch is
`master`; its existing MIT license is retained.

## File map

| Path | Purpose |
| --- | --- |
| `src/runner.py` | Host detection, EDAC monitoring, workload orchestration, evidence, reporting |
| `src/installer.sh.in` | Installer template with one `@@RUNNER@@` marker |
| `scripts/build.py` | Deterministic assembly and checksum generation; `--check` writes nothing |
| `ecc-memory-stress-test.sh` | Generated standalone installer and launcher |
| `SHA256SUMS` | SHA-256 hashes of installer and editable sources |
| `scripts/verify.py` | Offline verification entry point |
| `tests/` | Synthetic fixtures and mocked lifecycle regression tests |
| `.github/workflows/verify.yml` | Offline software checks only |
| `docs/VALIDATION.md` | Verified scope and outstanding physical validation |

## Preserved behavior

No-argument installation starts 72 hours of detached mixed load after setup and
preflight. RAM allocation aims for 80% of OS-visible memory, preserving headroom.
The private I/O file is chosen from available space on an existing filesystem.
No model-specific hardware assumptions are added. Firmware inventory becomes a
gate only when the operator supplies expectations.

ECC modes, capacity coverage, counters, reset timers, boot identity, kernel journal
collection, and rasdaemon liveness provide the monitoring evidence. Workload success
requires valid stressapptest statistics and fio output plus conservative overlap
timing. Missing or inconsistent evidence cannot qualify as `PASS`.

Installed code lives under `/usr/local/lib/ecc-memory-stress-test`, its command under
`/usr/local/sbin`, locks under `/run/lock`, and runtime data under `/var/lib` and
`/var/log`. It does not depend on a repository checkout at runtime.

## Corrections during packaging

Offline regression tests reproduced two cases in the supplied implementation:

- fio output with a `NaN` or infinite runtime could satisfy the duration comparison.
  The parser now requires finite, nonnegative timing and nonnegative byte counts,
  and normalizes malformed numeric/structural evidence to a validation error.
- A stop signal arriving during cleanup could leave a successful final status.
  Finalization now checks pending stop requests before choosing the final result.

The root-permission error now refers to the installed command. All changes to
generated content originate in the editable sources.

## Next validation step

Run the manual acceptance procedure in [docs/VALIDATION.md](docs/VALIDATION.md) on
designated physical hardware under operator supervision. No physical test has been
performed as part of publication. Do not promote simulated test results into a
hardware compatibility claim.
