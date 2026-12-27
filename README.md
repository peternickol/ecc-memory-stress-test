# ECC Memory Stress Test

A self-contained installer and launcher for monitored memory and disk I/O testing
on a **physical x86-64 Debian/Proxmox host**. It installs dependencies, detects the
host's memory and ECC reporting, and starts a detached 72-hour test with one command.

**Validation status: offline software tests only. Physical hardware validation
remains outstanding.** A passing CI run does not establish hardware compatibility,
ECC operation, or memory stability. See [validation](docs/VALIDATION.md).

For regular owner pushes to `master`, open the [checks on the exact commit](https://github.com/peternickol/ecc-memory-stress-test/commits/master/)
and look for **BuildCrank / offline-verification**. It exercises Python 3.9,
3.13 and 3.14. A skipped Actions workflow gives no test result. If the native
check is missing, use [manual verification](docs/VALIDATION.md#native-buildcrank-verification).

## Install and start

After downloading [ecc-memory-stress-test.sh](ecc-memory-stress-test.sh), run:

```bash
sudo bash ecc-memory-stress-test.sh
```

Or download and start in one shell command:

```bash
curl -fL --output ecc-memory-stress-test.sh https://raw.githubusercontent.com/peternickol/ecc-memory-stress-test/master/ecc-memory-stress-test.sh && sudo bash ecc-memory-stress-test.sh
```

Use a maintenance window on the host being tested. The command installs packages,
enables `rasdaemon`, may load a matching EDAC module, and immediately starts load.
It requires systemd, working Debian/Proxmox package repositories, and Python 3.9 or
newer (installed if missing). It refuses VMs and containers. You may close SSH once
it prints `TEST STARTED`.

The default load uses approximately 80% of OS-visible RAM, subject to available
memory and headroom. It creates a private 4–64 GiB regular file under
`/var/lib/ecc-memory-stress-test/io` on the existing filesystem, keeping at least
8 GiB free initially. **That file is repeatedly rewritten; its size is not the
total amount written.** Preparation and final memory verification add time beyond
the selected mixed-load duration.

No BIOS changes, raw-device writes, automatic reboot, or ECC counter resets are
performed. The installed runner works independently of this checkout.

## Options and controls

Hardware detection is generic: no motherboard, DIMM count, capacity, or memory
speed is required by default. SMBIOS inventory is descriptive unless you supply
an expectation. ECC counters, correction modes, and reporting coverage are always
required.

```bash
sudo bash ecc-memory-stress-test.sh --hours 24 --io-dir /mnt/storage
sudo bash ecc-memory-stress-test.sh --expect-speed 2400 --expect-dimms 4 --expect-dimm-gib 48
```

The second example requires all three expectations; it is not a default hardware
profile. Configured speed is firmware-reported in MT/s. The tool does not alter it.

| Option | Meaning |
| --- | --- |
| `--hours 24` | Mixed load duration: one minute through 72 hours; default 72 |
| `--io-dir /mnt/storage` | Existing directory on a supported local disk filesystem |
| `--io-gib 32` | Temporary file size instead of automatic sizing |
| `--memory-mib 150000` | RAM allocation instead of the automatic target |
| `--label coldboot-2` | Operator label; otherwise generated from time and boot ID |
| `--sample-seconds 10` | ECC sampling interval, 1–60 seconds; default 30 |
| `--expect-speed 2400` | Require this configured speed on every populated DIMM |
| `--expect-dimms 4` | Require this populated DIMM count |
| `--expect-dimm-gib 48` | Require this capacity for each populated DIMM |
| `--edac-driver MODULE` | Try a known matching `*_edac` module if reporting is absent |

After installation:

```bash
sudo ecc-memory-stress-test status
sudo ecc-memory-stress-test logs
sudo ecc-memory-stress-test stop
sudo ecc-memory-stress-test report
sudo ecc-memory-stress-test check
```

The downloaded script also accepts these controls. `logs` follows the systemd
journal; Ctrl-C closes the viewer. `stop` stops the test and preserves an incomplete
result. A second start does not intentionally launch another test while the service
or test locks are active, including locks from the earlier installer.

## Results

Results are written to `/var/log/ecc-memory-stress-test/`, with a separate directory
per run and an automatic `.tar.gz` bundle at completion. Inspect `summary.txt`,
`result.json`, `ecc-samples.csv`, workload logs, kernel logs, and the saved inventory.
The bundle includes hardware identifiers and logs; review it before sharing.

| Status | Meaning | Runner exit code |
| --- | --- | --- |
| `PASS` | At least 24 hours of verified overlapping load, full RAM target, successful workloads, intact monitoring, and zero observed ECC counts | 0 |
| `SMOKE_OK` | Clean completed run shorter than 24 hours; not a qualification pass | 0 |
| `CLEAN_REDUCED_LOAD` | Clean run of at least 24 hours below the 80% RAM target | 3 |
| `FAIL` | Nonzero ECC counts, including preexisting counts, or explicit memory-test errors | 1 |
| `INCOMPLETE` | Interruption, missing evidence, failed workload, monitoring discontinuity, or finalization failure | 2 |

The launch command reports startup separately from the eventual runner result.
Check saved results after the service finishes. ECC error evidence takes precedence
over incomplete execution. A short reduced-load run is `SMOKE_OK` and also records
the reduced-memory warning; neither status qualifies as `PASS`.

Counters are sampled, not reset. Zero counts alone do not prove ECC is enabled;
the kernel must also expose correction-capable modes and sufficient controller
capacity. `PASS` describes this recorded workload and its available evidence. It
does not prove that all physical addresses were tested or that errors are impossible.
Review kernel and rasdaemon logs for other events.

For repeated cold-boot testing, power off physically between runs and use distinct
labels. A changed boot ID does not establish that power was removed.

## Development and offline verification

Editable sources are `src/runner.py` and `src/installer.sh.in`. Python's standard
library builds the standalone script; no pip packages or companion runtime download
are required. Do not edit the generated installer directly.

With Python 3.9+, Bash, and ShellCheck already available:

```bash
python3 -B scripts/build.py --check
python3 -B scripts/verify.py
```

After source changes, regenerate with `python3 -B scripts/build.py`, then verify.
The checks parse the shell, lint it, validate checksums and exact embedded source,
and run synthetic tests. They **never run the installer, install workload
dependencies, or execute a stress workload**. CI follows the same boundary.

`SHA256SUMS` covers the standalone installer and both editable sources. In a full
checkout, use `sha256sum -c SHA256SUMS` to check them independently. Checksums detect
file changes; they are not a signature or an independent trust source.

See [AGENTS.md](AGENTS.md) for project instructions, [HANDOFF.md](HANDOFF.md) for
provenance and maintenance context, and [docs/VALIDATION.md](docs/VALIDATION.md) for
the offline checks and outstanding hardware work.

## License

[MIT](LICENSE), copyright 2026 Peter Nickol.

## Internal pull-request compute

GitHub Actions still coordinates pull requests. With `BUILDCRANK_ENABLED=true`,
a `pull_request` targeting `master` runs on BuildCrank's local Actions worker
when its source branch belongs to this same repository, its
author is `peternickol`, and both the original and rerun actors are `peternickol`.
Checks validate GitHub's PR merge commit with the existing complete test suites.
Forks, bots, other actors, missing event identity and uncommissioned base branches
remain hosted. No `pull_request_target` execution is introduced. This routing is
not a sandbox against writers who can change workflows; review external fork
workflows before approval. Manual `compute=hosted` remains independent recovery.
