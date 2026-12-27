# Validation

**Physical hardware validation is outstanding.** The repository has offline software
tests; they do not establish actual ECC reporting, driver compatibility, memory
stability, storage endurance, or a successful 24/72-hour hardware run.

## Reproduce the offline checks

Prerequisites: Python 3.9 or newer, Bash, and ShellCheck. Once those tools are present,
the following commands need no network, root permissions, workload binaries, or
special hardware:

```bash
python3 -B scripts/build.py --check
python3 -B scripts/verify.py
sha256sum -c SHA256SUMS
git diff --check
```

`verify.py` checks Python syntax (including the Python 3.9 grammar), Bash syntax,
ShellCheck, generated-file consistency, checksums, and the unittest suite. The
builder compiles source for syntax validation without executing it. Generation has
no timestamps, machine paths, downloaded content, or other variable input.

The initial publication suite contains **50 tests**, all passing locally on Python
3.13. CI additionally runs the same checks on Python 3.9 and 3.14. Consult the
[commit checks](https://github.com/peternickol/ecc-memory-stress-test/commits/master/)
for results tied to an exact commit.

The tests prohibit real external commands and process-group signals. Lifecycle
tests replace child processes, hardware observations, and elapsed time with fixtures;
their simulated 24-hour run completes in software without allocating stress-test
memory or performing load I/O. Tiny fixture files and logs stay under `.work/`.
CI may download its Python/tooling prerequisites; verification itself is offline.

### Native BuildCrank verification

The native check uses `buildcrank.yml` for trusted master pushes
and reviewed manual builds. It runs the same `scripts/ci.sh` on Python 3.9,
3.13 and 3.14 in a single disposable worker. The native runner provides
the GNU/Linux x86_64 dynamic loader and an empty home directory.

After the same commit passes both systems, the operator can promote the
native check and set the repository variable `BUILDCRANK_NATIVE_PUSH=true`.
For ordinary owner pushes to master, look for **BuildCrank / offline-verification**.
The Actions matrix then skips before allocating a runner. Pull requests,
ref creation, force pushes and manual recovery still use Actions.
To restore duplicate checks, clear the variable before rolling back the
controller. For an existing commit, dispatch **Offline verification** with
`compute=hosted` on the intended ref and confirm the resulting commit ID.

`scripts/ci-native.nix` adds a local [uv interpreter mirror](https://docs.astral.sh/uv/reference/environment/#uv_python_install_mirror)
to the shared shell. Nix checks the SHA-256 of each public archive.
uv installs from the read-only store into the private job environment
with `UV_OFFLINE=1`. The first shell build needs the pinned Nix inputs
and three archives. Warm the store again after garbage collection if
those inputs were removed. An empty uv cache is fine.

To warm and verify on a compatible worker, run the following from the
checkout. For a disconnected test, repeat in a new disposable home
with the same Nix store and networking disabled.

```bash
nix-shell --pure scripts/ci-native.nix --run '
  set -eu
  for version in 3.9 3.13 3.14; do
    CI_PYTHON=$version bash scripts/ci.sh
  done
'
```

When changing the Nixpkgs pin or Python matrix, check `uv --version`
and `uv python list --only-downloads --show-urls --all-platforms` in
`scripts/ci.nix`. Match the three GNU/Linux x86_64 builds to the
[download metadata for the pinned uv release](https://github.com/astral-sh/uv/blob/0.11.21/crates/uv-python/download-metadata.json).
Update versions, release dates and SHA-256 digests together and repeat
the disconnected test. The ordinary Actions shell keeps its default
uv behavior. Hosted recovery uses GitHub's Python setup independently.
Neither path runs a stress test.

## Covered behavior

| Area | Offline evidence |
| --- | --- |
| Packaging | Repeat builds produce identical bytes; exact runner embedding; stale artifacts detected without rewriting; heredoc collisions rejected |
| Generic inventory | DIMM units, empty slots, modern/legacy speed fields; missing inventory accepted when unconstrained |
| Optional expectations | Matching requirements accepted; unknown/mismatching speed, count, or capacity rejected |
| ECC detection | Modern DIMM and legacy csrow modes; zero counters insufficient; partial/missing capacity rejected; alias filtering and vendor-specific fallback |
| Counter continuity | Boot changes, topology changes, missing counters, decreases, and reset-timer discontinuity rejected; totals avoid double-counting |
| Resource planning | 80% target, reduced load, RAM headroom, filesystem restrictions, disk reserves, and bounded automatic file sizing |
| Workload evidence | fio completion, file initialization, runtime, reads/writes, error codes, finite timing; stressapptest statistics, explicit errors, early exits |
| Monitoring | Preexisting errors retained; UE stops; journal collector exit, rasdaemon restart, low memory, and low disk space stop load |
| Lifecycle | Full, short, and reduced classifications; ECC/memory errors; I/O failure; lost monitoring; overlap loss; cleanup/log errors; stop during finalization |
| Reporting and CLI | Stale process/boot identities remain incomplete; automatic start defaults and optional expectation forwarding; invalid durations rejected |

## Qualification policy and limits

`PASS` requires at least 24 hours of completed mixed load, at least the automatic
80% RAM target, zero observed counters including the baseline, successful workload
evidence, and intact monitoring checks. The memory workload runs 120 seconds longer
than fio to leave launch/teardown margin; conservative observations bound their
overlap. Unknown evidence cannot be converted into success.

EDAC controller capacity must cover OS-visible RAM within the larger of 256 MiB or
1% of OS RAM. This is a policy tolerance, not a verified physical address-to-DIMM
map. Counters and process state are sampled periodically; the tests do not prove
that a platform reports every possible memory fault. rasdaemon PID checks occur
approximately every 60 seconds. Review the saved kernel/rasdaemon logs separately.

The tool tests allocated OS-visible memory and a regular file. It cannot guarantee
coverage of firmware-reserved memory, every physical cell, or every error class.
SMBIOS speeds are firmware reports rather than independent electrical measurements.
ZFS direct I/O behavior requires validation on the actual OpenZFS version and dataset.

## Outstanding physical acceptance procedure

These steps are for an operator on designated physical test hardware, **not an
agent machine or CI**. Use a maintenance window and retain the results for each step.

1. Record the physical host, BIOS configuration, kernel, OS, DIMM inventory, and
   storage filesystem. Confirm space/endurance for repeated writes and available
   memory headroom. Install using the documented single command.
2. Begin with a short run, for example `--hours 0.05`. Confirm package setup,
   matching driver detection or existing EDAC reuse, rasdaemon database recording,
   correction-capable modes, capacity coverage, and private regular-file creation.
   A clean three-minute run must be `SMOKE_OK`.
3. Confirm SSH disconnect does not stop the transient systemd service. Check
   `status`, `logs`, and `report`, then confirm the saved JSON, CSV, logs, summary,
   and archive agree. Inspect both workload outputs and actual overlap evidence.
4. In separate short runs, exercise operator stop and duplicate-start refusal.
   A stopped run must remain incomplete and clean up only its own file after child
   processes stop. Check stale-run reporting after an interrupted boot where safe.
5. Verify optional hardware expectations against the known inventory, including a
   deliberate mismatch that must refuse startup. Check reduced-memory classification
   without interpreting it as a full qualification pass.
6. Run full-load 24-hour and 72-hour acceptance tests. Review EDAC continuity,
   resources, workload completion, kernel events, rasdaemon records, and cleanup.
   Archive evidence with exact source/installer hashes. Do not reset counters to
   turn an error-bearing run into a pass.
7. Repeat across intended CPU/controller and filesystem combinations. For cold-boot
   qualification, physically power off between labeled runs and record that action;
   a new boot ID alone is insufficient evidence.

Any hardware fault injection needs a separate platform-specific, supervised plan;
it is not part of these offline checks or the installer.
