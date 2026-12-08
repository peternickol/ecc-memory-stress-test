#!/usr/bin/env python3
"""ECC Memory Stress Test for a physical x86-64 Debian/Proxmox host.

Installed automatically by the self-contained ecc-memory-stress-test.sh launcher.
The default command configures monitoring and starts a detached 72-hour test.
No BIOS writes, raw-device writes, automatic reboot, or EDAC counter resets.
"""

import argparse
import csv
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback

VERSION = "0.1.0"
MIB = 1024 ** 2
GIB = 1024 ** 3
EDAC = Path("/sys/devices/system/edac/mc")
RESULTS = Path("/var/log/ecc-memory-stress-test")
PACKAGES = ["python3", "stressapptest", "fio", "rasdaemon", "dmidecode", "kmod", "util-linux",
            "libdbi-perl", "libdbd-sqlite3-perl", "sqlite3"]
UNIT = "ecc-memory-stress-test.service"
DEFAULT_IO = Path("/var/lib/ecc-memory-stress-test/io")
LEGACY_UNIT = "silentpc-2400-test.service"
TEST_LOCKS = ("/run/lock/ecc-memory-stress-test.lock", "/run/lock/silentpc-2400-test.lock")
CORRECTION_MODES = {"SECDED", "S2ECD2ED", "S4ECD4ED", "S8ECD8ED", "S16ECD16ED"}
ENV = dict(os.environ, LC_ALL="C", LANG="C", PATH="/usr/sbin:/usr/bin:/sbin:/bin")
STOP = None


class TestError(RuntimeError):
    pass


class MemoryTestFailure(TestError):
    """The memory tester explicitly reported errors, rather than missing evidence."""


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def log(message):
    print(f"[{utc()}] {message}", flush=True)


def cmd(argv, timeout=30, required=True):
    try:
        result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", env=ENV, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TestError(f"{shlex.join(argv)}: {exc}") from exc
    if required and result.returncode:
        raise TestError(f"{shlex.join(argv)} exited {result.returncode}:\n{result.stdout.strip()}")
    return result


def atomic_json(path, data):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_number(path):
    try:
        value = int(path.read_text().strip())
        if value < 0:
            raise ValueError("negative counter")
        return value
    except (OSError, ValueError) as exc:
        raise TestError(f"Cannot read counter {path}: {exc}") from exc


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def process_identity(pid):
    try:
        # Field 22 is starttime; comm (field 2) can itself contain spaces/parentheses.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        return None


def memory_info():
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        values[key] = int(value.split()[0]) * 1024
    if "MemAvailable" not in values:
        raise TestError("The kernel does not expose MemAvailable.")
    return values


def parse_dimms(text):
    dimms = []
    for block in re.split(r"(?m)^Memory Device\s*$", text)[1:]:
        fields = {}
        for line in block.splitlines():
            if line.startswith(("\t", " ")) and ":" in line:
                key, value = line.strip().split(":", 1)
                fields[key] = value.strip()
        size = fields.get("Size", "")
        if size in ("No Module Installed", "0 MB", "0 GB"):
            continue
        match = re.fullmatch(r"(\d+)\s+(MB|GB|TB)", size)
        fields["size_mib"] = (int(match[1]) * {"MB": 1, "GB": 1024, "TB": 1024 ** 2}[match[2]]
                              if match else None)
        speed = fields.get("Configured Memory Speed", fields.get("Configured Clock Speed", ""))
        match = re.fullmatch(r"(\d+)\s+(MT/s|MHz)", speed)
        fields["configured_mts"] = int(match[1]) if match else None
        dimms.append(fields)
    return dimms


def hardware_expectations(args=None):
    return {key: getattr(args, key, None) for key in ("expect_speed", "expect_dimms", "expect_dimm_gib")}


def validate_dimms(dimms, expect_speed=None, expect_dimms=None, expect_dimm_gib=None):
    """Only operator-supplied expectations are gates; inventory is otherwise descriptive."""
    if any(value is not None and value < 1 for value in (expect_speed, expect_dimms, expect_dimm_gib)):
        raise TestError("Hardware expectation values must be positive.")
    constrained = any(value is not None for value in (expect_speed, expect_dimms, expect_dimm_gib))
    if constrained and not dimms:
        raise TestError("No usable DIMM inventory; the requested hardware expectations cannot be verified.")
    if expect_speed is not None:
        bad = [f"{d.get('Locator', '?')}={d.get('Configured Memory Speed', d.get('Configured Clock Speed', 'unknown'))}"
               for d in dimms if d["configured_mts"] != expect_speed]
        if bad:
            raise TestError(f"Expected configured speed {expect_speed} MT/s on every populated DIMM: "
                            + ", ".join(bad) + ". Check the firmware settings before rerunning.")
    if expect_dimms is not None:
        if any(d.get("size_mib") is None for d in dimms):
            raise TestError("Some SMBIOS sizes are unknown; populated DIMM count cannot be verified.")
        if len(dimms) != expect_dimms:
            raise TestError(f"Expected {expect_dimms} populated DIMMs; found {len(dimms)}.")
    if expect_dimm_gib is not None and any(d.get("size_mib") != expect_dimm_gib * 1024 for d in dimms):
        raise TestError(f"Expected every populated DIMM to be {expect_dimm_gib} GiB; inventory differs or is unknown.")


def read_edac(root=EDAC):
    """Read actual sysfs paths; do not traverse device/subsystem symlinks."""
    controllers = sorted(p for p in root.glob("mc[0-9]*") if re.fullmatch(r"mc\d+", p.name))
    if not controllers:
        raise TestError("No EDAC memory controllers found. A loaded module alone is insufficient; "
                        "check BIOS ECC, kernel/CPU support and the kernel journal.")
    counters, timers, topology = {}, {}, {}
    started = time.monotonic()
    for controller in controllers:
        for name in ("ce_count", "ue_count"):
            counters[f"{controller.name}/{name}"] = read_number(controller / name)
        timers[controller.name] = read_number(controller / "seconds_since_reset")
        locations = [controller] + sorted(p for p in controller.iterdir()
                                         if re.fullmatch(r"(?:dimm|rank|csrow)\d+", p.name))
        for location in locations:
            for attribute in sorted(location.iterdir()):
                name = attribute.name
                key = str(attribute.relative_to(root))
                if name in ("ce_count", "ue_count", "ce_noinfo_count", "ue_noinfo_count",
                            "dimm_ce_count", "dimm_ue_count") or re.fullmatch(r"ch\d+_ce_count", name):
                    counters[key] = read_number(attribute)
                elif name in ("mc_name", "size_mb", "max_location", "size", "dimm_label",
                              "dimm_location", "dimm_mem_type", "dimm_dev_type", "dimm_edac_mode",
                              "edac_mode", "mem_type", "dev_type") or re.fullmatch(r"ch\d+_dimm_label", name):
                    try:
                        topology[key] = attribute.read_text().strip()
                    except OSError as exc:
                        raise TestError(f"Cannot read EDAC topology {attribute}: {exc}") from exc
    return {"utc": utc(), "monotonic": started, "boot_id": boot_id(),
            "counters": counters, "timers": timers, "topology": topology}


def verify_ecc_modes(snapshot):
    """Counter files may exist on ECC-disabled hosts; require a correction mode."""
    evidence = {}
    topology = snapshot["topology"]
    for controller in snapshot["timers"]:
        groups = {}
        for path, value in topology.items():
            match = re.fullmatch(rf"{re.escape(controller)}/((?:dimm|rank|csrow)\d+)/([^/]+)", path)
            if match:
                groups.setdefault(match[1], {})[match[2]] = value
        modern = {name: fields for name, fields in groups.items() if name.startswith(("dimm", "rank"))}
        selected = modern or {name: fields for name, fields in groups.items() if name.startswith("csrow")}
        populated = 0
        for name, fields in selected.items():
            size = fields.get("size", fields.get("size_mb"))
            if size is None or not str(size).isdigit():
                raise TestError(f"EDAC population cannot be verified for {controller}/{name}.")
            if int(size) == 0:
                continue
            populated += 1
            mode = fields.get("dimm_edac_mode", fields.get("edac_mode", "Unknown")).strip().upper()
            if mode not in CORRECTION_MODES:
                raise TestError(f"ECC correction is not confirmed for {controller}/{name}: mode={mode!r}. "
                                "Zero counters alone do not establish active ECC.")
            evidence[f"{controller}/{name}"] = {"size_mib": int(size), "mode": mode}
        if not populated and topology.get(f"{controller}/size_mb") != "0":
            raise TestError(f"No populated memory with a correction-capable EDAC mode was exposed by {controller}.")
    if not evidence:
        raise TestError("No populated ECC memory with a correction-capable mode was exposed by the kernel.")
    return evidence


def verify_edac_capacity(snapshot, os_total_mib):
    """Do not qualify a RAM-wide test from only a smaller reported controller."""
    sizes = {}
    for controller in snapshot["timers"]:
        value = snapshot["topology"].get(f"{controller}/size_mb")
        if value is None or not str(value).isdigit():
            raise TestError(f"EDAC memory capacity is unavailable for {controller}; reporting coverage cannot be verified.")
        sizes[controller] = int(value)
    reported = sum(sizes.values())
    # Firmware/controller accounting can differ slightly. This is an explicit
    # tool policy, not proof of an exact physical address-to-DIMM mapping.
    tolerance = max(256, os_total_mib // 100)
    if reported <= 0 or reported + tolerance < os_total_mib:
        raise TestError(f"EDAC reports only {reported} MiB against {os_total_mib} MiB of OS-visible RAM. "
                        "ECC reporting does not cover enough memory for this whole-host test.")
    return {"controller_mib": sizes, "reported_mib": reported,
            "os_total_mib": os_total_mib, "tolerance_mib": tolerance}


def hardware_modaliases():
    paths = [Path("/sys/devices/system/cpu/modalias")]
    paths += list(Path("/sys/bus/pci/devices").glob("*/modalias"))
    aliases = set()
    for path in paths:
        try:
            value = path.read_text().strip()
            if value:
                aliases.add(value)
        except OSError:
            pass
    return sorted(aliases)


def discover_edac_candidates():
    candidates = []
    for alias in hardware_modaliases():
        response = cmd(["modprobe", "--resolve-alias", alias], required=False)
        if response.returncode == 0:
            for module in response.stdout.splitlines():
                module = module.strip().replace("-", "_")
                if re.fullmatch(r"[A-Za-z0-9_]+_edac", module) and module not in candidates:
                    candidates.append(module)
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text()
    except OSError:
        cpuinfo = ""
    if not candidates and re.search(r"(?m)^vendor_id\s*:\s*AuthenticAMD\s*$", cpuinfo):
        candidates.append("amd64_edac")
    return candidates


def ensure_edac(driver=None):
    if any(EDAC.glob("mc[0-9]*")):
        snapshot = read_edac()
        modes = verify_ecc_modes(snapshot)
        log("Using the kernel's existing ECC reporting.")
        return {"source": "existing", "loaded_module": None, "modes": modes}
    if driver is not None:
        if not re.fullmatch(r"[A-Za-z0-9_]+_edac", driver.replace("-", "_")):
            raise TestError("--edac-driver must be one memory-controller module name ending in _edac.")
        candidates = [driver]
    else:
        candidates = discover_edac_candidates()
    attempts = []
    for module in candidates:
        response = cmd(["modprobe", "--use-blacklist", module], required=False)
        attempts.append(f"{module}: exit={response.returncode} {response.stdout.strip()}")
        if any(EDAC.glob("mc[0-9]*")):
            snapshot = read_edac()
            modes = verify_ecc_modes(snapshot)
            log(f"ECC reporting available after loading {module}.")
            return {"source": "loaded", "loaded_module": module, "modes": modes, "attempts": attempts}
    detail = "; ".join(attempts) if attempts else "No matching EDAC driver was found in the installed kernel's aliases."
    raise TestError("ECC reporting is unavailable. Check BIOS ECC, kernel/CPU support and kernel messages. "
                    "A known matching module can be selected with --edac-driver. " + detail)


def continuity(first, previous, current):
    if current["boot_id"] != first["boot_id"]:
        raise TestError("Boot ID changed; this is not one uninterrupted run.")
    if current["topology"] != first["topology"] or current["counters"].keys() != first["counters"].keys():
        raise TestError("EDAC topology/counter paths changed during the run.")
    if current["timers"].keys() != first["timers"].keys():
        raise TestError("An EDAC controller disappeared or appeared during the run.")
    for key, value in current["counters"].items():
        if value < previous["counters"][key]:
            raise TestError(f"EDAC counter decreased/reset: {key}.")
    elapsed = current["monotonic"] - first["monotonic"]
    for controller, seconds in current["timers"].items():
        if seconds < previous["timers"][controller] or seconds - first["timers"][controller] < elapsed - 3:
            raise TestError(f"EDAC reset timer lost continuity: {controller}.")


def totals(snapshot):
    return {kind: sum(value for key, value in snapshot["counters"].items()
                      if re.fullmatch(rf"mc\d+/{kind}_count", key)) for kind in ("ce", "ue")}


def daemon_state():
    state = cmd(["systemctl", "is-active", "rasdaemon"], required=False)
    if state.returncode or state.stdout.strip() != "active":
        raise TestError("rasdaemon is not active. Run setup and inspect journalctl -u rasdaemon.")
    pid = int(cmd(["systemctl", "show", "rasdaemon", "--property=MainPID", "--value"]).stdout.strip())
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError as exc:
        raise TestError(f"Cannot verify rasdaemon process: {exc}") from exc
    recording = any(a == "--record" or (a.startswith("-") and not a.startswith("--") and "r" in a[1:])
                    for a in argv[1:])
    if not recording:
        raise TestError("rasdaemon is running without -r/--record. Enable database recording in "
                        "its service configuration, restart it, then rerun check.")
    return {"pid": pid, "argv": argv, "recording": recording}


def require_host():
    if os.geteuid() != 0:
        raise TestError("Run as root (sudo ecc-memory-stress-test ...).")
    if not Path("/etc/debian_version").exists() or not Path("/run/systemd/system").is_dir():
        raise TestError("Run on the physical Debian/Proxmox host with systemd.")
    if os.uname().machine != "x86_64":
        raise TestError("This release supports physical x86-64 hosts.")
    detected = cmd(["systemd-detect-virt"], required=False)
    if detected.returncode == 0:
        raise TestError(f"Virtualized environment ({detected.stdout.strip()}); run on the physical host.")
    if detected.returncode != 1:
        raise TestError("Could not determine whether this is the physical host.")


def setup(driver=None):
    require_host()
    log("Installing the test packages from the machine's existing Debian/Proxmox repositories.")
    for command in (["apt-get", "update"], ["apt-get", "install", "-y"] + PACKAGES):
        subprocess.run(command, env=dict(ENV, DEBIAN_FRONTEND="noninteractive"), check=True)
    configure_monitoring(driver)


def configure_monitoring(driver=None):
    ensure_edac(driver)
    cmd(["systemctl", "enable", "--now", "rasdaemon"])
    daemon_state()
    snapshot = read_edac()
    log(f"Monitoring ready. EDAC totals: {totals(snapshot)}.")


def preflight(args=None):
    require_host()
    for binary in ("stressapptest", "fio", "ras-mc-ctl", "dmidecode", "findmnt", "journalctl"):
        if not shutil.which(binary, path=ENV["PATH"]):
            raise TestError(f"Missing {binary}; run setup first.")
    dmi_response = cmd(["dmidecode", "-t", "17"], required=False)
    dmi = dmi_response.stdout
    dimms = parse_dimms(dmi)
    warnings = []
    if dmi_response.returncode:
        dimms = []
        warnings.append("SMBIOS memory inventory was unavailable; actual RAM is sized from /proc/meminfo.")
    elif not dimms or any(d.get("size_mib") is None for d in dimms):
        warnings.append("Some SMBIOS population/capacity information is unknown; review the inventory.")
    for dimm in dimms:
        log(f"DIMM {dimm.get('Locator', '?')}: {dimm.get('Size', '?')}, "
            f"{dimm.get('Part Number', '?')}, configured {dimm['configured_mts']} MT/s")
    validate_dimms(dimms, **hardware_expectations(args))
    try:
        board = Path("/sys/class/dmi/id/board_name").read_text().strip()
    except OSError:
        board = "unknown"
    ras = daemon_state()
    snapshot = read_edac()
    ecc_modes = verify_ecc_modes(snapshot)
    capacity = verify_edac_capacity(snapshot, memory_info()["MemTotal"] // MIB)
    counts = cmd(["ras-mc-ctl", "--error-count"], required=False)
    if counts.returncode:
        warnings.append("ras-mc-ctl --error-count failed; direct EDAC counters are available. See logs.")
    log(f"Kernel-reported ECC correction mode verified; {len(snapshot['timers'])} EDAC controller(s); totals {totals(snapshot)}.")
    for warning in warnings:
        log("NOTE: " + warning)
    return {"dimms": dimms, "board": board, "dmi": dmi, "rasdaemon": ras,
            "initial_edac": snapshot, "ecc_modes": ecc_modes,
            "edac_capacity": capacity, "expectations": hardware_expectations(args), "warnings": warnings}


def memory_plan(requested=None):
    info = memory_info()
    total = info["MemTotal"] // MIB
    available = info["MemAvailable"] // MIB
    reserve = max(1024, total // 10)
    target = total * 80 // 100
    chosen = requested if requested is not None else min(target, available - reserve)
    if chosen < 1024 or chosen > available - reserve:
        raise TestError(f"Insufficient available RAM: {available} MiB, reserve {reserve} MiB, "
                        f"requested {chosen} MiB. Stop/move workloads or choose a smaller --memory-mib.")
    return {"total_mib": total, "available_mib": available, "reserve_mib": reserve,
            "stop_below_mib": max(256, min(1024, reserve // 2)),
            "target_mib": target, "selected_mib": chosen, "percent_of_total": round(100 * chosen / total, 2),
            "reduced": chosen < target}


def io_plan(directory, gib):
    directory = Path(directory).expanduser().resolve(strict=True)
    if not directory.is_dir():
        raise TestError("--io-dir must be an existing directory on the test filesystem, never a device.")
    mount = json.loads(cmd(["findmnt", "--json", "--target", str(directory),
                           "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"]).stdout)["filesystems"][0]
    if mount["fstype"] not in {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "bcachefs"}:
        raise TestError(f"Choose a supported disk filesystem (ext4, XFS, Btrfs, ZFS); selected {mount['fstype']}.")
    size = gib * GIB
    free = shutil.disk_usage(directory).free
    if free < size + 8 * GIB:
        raise TestError(f"Need {gib + 8} GiB free in {directory}; only {free / GIB:.1f} GiB available.")
    return {"directory": str(directory), "size_bytes": size, "free_bytes": free, "mount": mount}


def capture(path, argv, timeout=30):
    try:
        output = cmd(argv, timeout=timeout, required=False)
        text = "$ " + shlex.join(argv) + f"\n[exit {output.returncode}]\n" + output.stdout
    except TestError as exc:
        text = str(exc) + "\n"
    path.write_text(text, encoding="utf-8")


def inventory(directory, info):
    (directory / "dmidecode-memory.txt").write_text(info["dmi"])
    commands = {
        "platform.txt": ["dmidecode", "-t", "0,1,2,16"],
        "cpu.txt": ["lscpu"], "kernel.txt": ["uname", "-a"],
        "packages.txt": ["dpkg-query", "-W"] + PACKAGES,
        "loaded-modules.txt": ["lsmod"],
        "storage.txt": ["lsblk", "-o", "NAME,TYPE,SIZE,FSTYPE,MOUNTPOINTS,MODEL"],
        "edac-layout.txt": ["ras-mc-ctl", "--layout"],
        "rasdaemon-service.txt": ["systemctl", "status", "rasdaemon", "--no-pager", "--full"],
        "ras-start.txt": ["ras-mc-ctl", "--errors"],
        "counts-start.txt": ["ras-mc-ctl", "--error-count"],
        "kernel-before.txt": ["journalctl", "-k", "-b", "-n", "300", "--no-pager", "-o", "short-iso"],
    }
    for name, argv in commands.items():
        capture(directory / name, argv)
    if shutil.which("zfs", path=ENV["PATH"]):
        capture(directory / "zfs-version.txt", ["zfs", "version"])
    source = Path(__file__).resolve()
    shutil.copyfile(source, directory / "script-used.py")


class Child:
    def __init__(self, name, argv, output, cwd=None):
        self.name, self.argv = name, argv
        self.handle = output.open("wb")
        try:
            self.process = subprocess.Popen(argv, stdout=self.handle, stderr=subprocess.STDOUT,
                                            cwd=cwd, env=ENV, start_new_session=True)
        except BaseException:
            self.handle.close()
            raise
        self.started = time.monotonic()
        self.ended = None
        self.group_gone = False
        self.log_error = None

    def _group_alive(self):
        if self.group_gone:
            return False
        try:
            os.killpg(self.process.pid, 0)
            return True
        except ProcessLookupError:
            # Remember disappearance so a later PID reuse cannot target another group.
            self.group_gone = True
            return False

    def poll(self):
        code = self.process.poll()
        if code is not None and self.ended is None:
            self.ended = time.monotonic()
            try:
                self.handle.flush()
                os.fsync(self.handle.fileno())
            except OSError as exc:
                self.log_error = str(exc)
            self._group_alive()
        return code

    def group_alive(self):
        self.poll()  # Reap the leader first, so its zombie does not keep the group alive.
        return self._group_alive()

    def signal(self, signum):
        if self.group_alive():
            try:
                os.killpg(self.process.pid, signum)
            except ProcessLookupError:
                pass

    def close(self):
        self.handle.close()


def stop_children(children):
    for child in children:
        child.signal(signal.SIGTERM)
    deadline = time.monotonic() + 30
    while any(child.group_alive() for child in children) and time.monotonic() < deadline:
        time.sleep(0.2)
    for child in children:
        child.signal(signal.SIGKILL)
    deadline = time.monotonic() + 5
    while any(child.group_alive() for child in children) and time.monotonic() < deadline:
        time.sleep(0.2)
    return all(not child.group_alive() for child in children)


def fio_args(size, prep=False, seconds=None):
    # Use a constant relative filename in a freshly made private directory.
    # No user string can become a block-device filename or fio filename list.
    args = ["fio", "--name=" + ("prepare" if prep else "mixed-memory-io"),
            "--filename=test.bin", f"--size={size}", "--ioengine=libaio", "--direct=1",
            "--iodepth=16", "--numjobs=1", "--refill_buffers=1", "--end_fsync=1",
            "--output-format=json", "--output=" + ("fio-prepare.json" if prep else "fio-result.json"),
            "--eta=never"]
    if prep:
        args += ["--rw=write", "--bs=1M"]
    else:
        args += ["--rw=randrw", "--rwmixread=70", "--bs=128k", "--time_based=1",
                 f"--runtime={seconds}", "--allow_file_create=0"]
    return args


def fio_result(path, returncode, size=None, seconds=None):
    if returncode != 0:
        raise TestError(f"fio exited {returncode}; inspect its console and JSON logs.")
    try:
        data = json.loads(path.read_text())
        jobs = data["jobs"]
        if len(jobs) != 1 or jobs[0]["error"] != 0:
            raise ValueError("expected exactly one successful job")
        job = jobs[0]
        written = int(job["write"]["io_bytes"])
        read = int(job["read"]["io_bytes"])
        runtime = float(job["job_runtime"])
        if not math.isfinite(runtime) or runtime < 0 or written < 0 or read < 0:
            raise ValueError("runtime and I/O byte counts must be finite and nonnegative")
        if size is not None and written < size:
            raise ValueError("the initial write did not fill the test file")
        if seconds is not None:
            if runtime < seconds * 1000 - 1000:
                raise ValueError("mixed I/O ended before the requested duration")
            if read <= 0 or written <= 0:
                raise ValueError("mixed I/O did not both read and write")
        return {"runtime_seconds": runtime / 1000,
                "read_bytes": read, "write_bytes": written, "error": job["error"]}
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
        raise TestError(f"Cannot validate {path.name}: {exc}") from exc


def sat_statistics(text, returncode):
    matches = re.findall(r"Stats: Completed: [\d.]+M in ([\d.]+)s [\d.]+MB/s, "
                         r"with (\d+) hardware incidents, (\d+) errors", text)
    if not matches:
        raise TestError("stressapptest has no recognizable completion statistics; inspect its log.")
    runtime, incidents, errors = matches[-1]
    return {"runtime_seconds": float(runtime), "hardware_incidents": int(incidents),
            "errors": int(errors), "returncode": returncode}


def sat_result(text, returncode, seconds):
    result = sat_statistics(text, returncode)
    if result["hardware_incidents"] or result["errors"]:
        raise MemoryTestFailure("stressapptest explicitly reported hardware incidents or test errors.")
    if returncode != 0 or "Status: PASS" not in text:
        raise TestError("stressapptest reported an error or did not report PASS; inspect its log.")
    if re.search(r"exiting early", text, re.I) or result["runtime_seconds"] < seconds - 1:
        raise TestError("stressapptest ended early, even if it printed PASS.")
    return result


class Monitor:
    def __init__(self, directory, result, interval, initial=None):
        self.directory, self.result, self.interval = directory, result, interval
        self.first = self.previous = initial if initial is not None else read_edac()
        self.result["baseline_edac"] = self.first
        self.result["last_edac"] = self.first
        self.result["baseline_totals"] = totals(self.first)
        self.result["ecc_observed"] = any(self.first["counters"].values())
        self.last_check = 0
        self.last_ras = 0
        self.kernel = None
        self.handle = (directory / "ecc-samples.csv").open("w", newline="")
        self.writer = csv.writer(self.handle)
        self.keys = sorted(self.first["counters"])
        self.writer.writerow(["utc", "elapsed_seconds", "phase", "mem_available_mib", "swap_free_mib"] + self.keys)

    def sample(self, force=False):
        now = time.monotonic()
        if not force and now - self.last_check < self.interval:
            return
        current = read_edac()
        continuity(self.first, self.previous, current)
        self.previous = current
        self.result["last_edac"] = current
        self.result["ecc_observed"] |= any(current["counters"].values())
        self.result["heartbeat_utc"] = utc()
        self.result["last_totals"] = totals(current)
        self.result["new_errors"] = {key: totals(current)[key] - totals(self.first)[key] for key in ("ce", "ue")}
        mem = memory_info()
        self.writer.writerow([current["utc"], round(now - self.first["monotonic"], 2), self.result["phase"],
                              mem["MemAvailable"] // MIB, mem["SwapFree"] // MIB]
                             + [current["counters"][key] for key in self.keys])
        self.handle.flush()
        os.fsync(self.handle.fileno())
        atomic_json(self.directory / "result.json", self.result)
        self.last_check = now
        log(f"{self.result['phase']}: CE={self.result['last_totals']['ce']} "
            f"UE={self.result['last_totals']['ue']}; new={self.result['new_errors']}")
        if totals(current)["ue"]:
            raise TestError("An uncorrected memory error is present; stopping load.")
        if self.kernel is not None and self.kernel.poll() is not None:
            raise TestError("The live kernel journal collector exited unexpectedly.")
        minimum = self.result["memory"]["stop_below_mib"]
        if mem["MemAvailable"] < minimum * MIB:
            raise TestError(f"Available memory fell below the {minimum} MiB reserve threshold; stopping load.")
        if shutil.disk_usage(self.result["io"]["directory"]).free < 4 * GIB:
            raise TestError("Test filesystem has less than 4 GiB free; stopping load.")
        if now - self.last_ras >= 60:
            ras = daemon_state()
            if ras["pid"] != self.result["platform"]["rasdaemon"]["pid"]:
                raise TestError("rasdaemon restarted during the test; review event coverage.")
            with (self.directory / "ras-counts.log").open("a") as handle:
                response = cmd(["ras-mc-ctl", "--error-count"], timeout=15, required=False)
                handle.write(f"\n[{utc()}] exit={response.returncode}\n{response.stdout}")
            self.last_ras = now

    def close(self):
        self.handle.close()


def check_stop():
    if STOP is not None:
        raise TestError(f"Interrupted by signal {STOP}; not a completed validation.")


def wait_child(child, monitor, deadline):
    while child.poll() is None:
        check_stop()
        monitor.sample()
        if time.monotonic() > deadline:
            raise TestError(f"{child.name} exceeded its time allowance.")
        time.sleep(1)


def write_summary(directory, result):
    lines = [f"ECC Memory Stress Test: {result['status']}",
             f"Label: {result['label']}", f"Boot ID: {result['boot_id']}",
             f"Started: {result['started_utc']}", f"Finished: {result.get('finished_utc', 'not finalized')}",
             f"Requested mixed load: {result['requested_seconds']} seconds",
             f"Hardware expectations: {result['platform'].get('expectations', {})}",
             f"Memory load: {result['memory']['selected_mib']} MiB ({result['memory']['percent_of_total']}% of OS RAM)",
             f"Initial controller totals: {result.get('baseline_totals', {})}",
             f"Final controller totals: {result.get('last_totals', {})}",
             f"New errors: {result.get('new_errors', {})}",
             f"Workload completed: {result.get('workload_complete', False)}",
             f"Temporary I/O directory: {result.get('temporary_io_directory', 'not created')}"]
    lines.append("SMBIOS memory inventory:")
    dimms = result["platform"].get("dimms", [])
    if not dimms:
        lines.append("  Unavailable; see the inventory warning and OS memory allocation.")
    for dimm in dimms:
        lines.append(f"  {dimm.get('Locator', '?')}: {dimm.get('Size', 'unknown size')}, "
                     f"configured speed={dimm.get('configured_mts') or 'unknown'} MT/s, "
                     f"part={dimm.get('Part Number', 'unknown')}")
    lines.append(f"Kernel ECC modes: {result['platform'].get('ecc_modes', {})}")
    lines.append(f"EDAC capacity coverage: {result['platform'].get('edac_capacity', {})}")
    for reason in result["reasons"]:
        lines.append("Reason: " + reason)
    for warning in result["warnings"]:
        lines.append("Note: " + warning)
    lines += ["", "PASS means this recorded workload completed with zero observed EDAC errors.",
              "Review the kernel and rasdaemon logs for other hardware events.",
              "A boot ID does not establish that power was physically removed."]
    (directory / "summary.txt").write_text("\n".join(lines) + "\n")


def acquire_test_locks():
    descriptors = []
    try:
        for path in TEST_LOCKS:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            descriptors.append(descriptor)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return descriptors
    except BaseException:
        for descriptor in descriptors:
            os.close(descriptor)
        raise


def run_test(args):
    global STOP
    info = preflight(args)
    memory = memory_plan(args.memory_mib)
    disk = io_plan(args.io_dir, args.io_gib)
    seconds = int(round(args.hours * 3600))
    if seconds < 60 or seconds > 72 * 3600:
        raise TestError("Choose 60 seconds through 72 hours; runs shorter than 24 hours are smoke tests.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", args.label):
        raise TestError("Use 1-64 letters, digits, dots, underscores or hyphens for --label.")
    try:
        lock_fds = acquire_test_locks()
    except BlockingIOError as exc:
        raise TestError("Another ECC memory test (including an older version) is already running on this host.") from exc
    root = Path(args.results).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.stat().st_uid != 0 or root.stat().st_mode & 0o022:
        raise TestError("Results directory must be root-owned and not writable by group/others.")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = Path(tempfile.mkdtemp(prefix=f"{stamp}-{args.label}-", dir=root))
    result = {"version": VERSION, "status": "RUNNING", "phase": "inventory", "label": args.label,
              "started_utc": utc(), "boot_id": boot_id(), "pid": os.getpid(),
              "pid_start_ticks": process_identity(os.getpid()),
              "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "requested_seconds": seconds, "memory": memory, "io": disk,
              "platform": {key: value for key, value in info.items() if key not in ("dmi", "initial_edac")},
              "warnings": list(info["warnings"]), "reasons": [], "workload_complete": False,
              "memory_test_failure": False}
    if memory["reduced"]:
        result["warnings"].append("Memory allocation is below the 80% target; this run has reduced memory coverage.")
    if disk["mount"]["fstype"] == "zfs":
        result["warnings"].append("ZFS direct I/O depends on OpenZFS version/dataset settings; inspect the saved configuration.")
    atomic_json(directory / "result.json", result)
    log(f"Results: {directory}")
    log(f"Memory: {memory['selected_mib']} MiB; I/O: {args.io_gib} GiB temporary file; duration: {args.hours:g} hours.")
    children, monitor, temporary, sat = [], None, None, None
    workloads_ok = False
    old_handlers = {}

    def stop_requested(signum, _frame):
        global STOP
        STOP = signum

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        old_handlers[signum] = signal.signal(signum, stop_requested)
    try:
        monitor = Monitor(directory, result, args.sample_seconds, initial=info["initial_edac"])
        monitor.sample(force=True)
        if result["ecc_observed"]:
            log("ECC counters already contain errors. This run cannot PASS; collecting further evidence.")
        kernel = Child("kernel-journal", ["journalctl", "-k", "-b", "-f", "-n", "0", "--no-pager", "-o", "short-iso"],
                       directory / "kernel-live.log")
        children.append(kernel)
        monitor.kernel = kernel
        inventory(directory, info)
        if disk["mount"]["fstype"] == "zfs" and shutil.which("zfs", path=ENV["PATH"]):
            capture(directory / "zfs-dataset.txt", ["zfs", "get", "recordsize,compression,dedup,sync", disk["mount"]["source"]])
            capture(directory / "zfs-direct.txt", ["zfs", "get", "direct", disk["mount"]["source"]])
        check_stop()
        temporary = Path(tempfile.mkdtemp(prefix=".ecc-memory-stress-test-", dir=disk["directory"]))
        result["temporary_io_directory"] = str(temporary)
        result["phase"] = "preparing I/O file"
        monitor.sample(force=True)
        prepare = Child("fio-prepare", fio_args(disk["size_bytes"], prep=True),
                        directory / "fio-prepare.console.log", cwd=temporary)
        children.append(prepare)
        wait_child(prepare, monitor, time.monotonic() + 4 * 3600)
        result["fio_prepare"] = fio_result(temporary / "fio-prepare.json", prepare.poll(), size=disk["size_bytes"])
        file_stat = (temporary / "test.bin").lstat()
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size != disk["size_bytes"]:
            raise TestError("Prepared I/O target is not a regular file of the requested size.")
        # Recheck available RAM after file initialization; never silently shrink the planned load here.
        memory_plan(memory["selected_mib"])
        check_stop()
        sat_seconds = seconds + 120
        sat_log = directory / "stressapptest.log"
        sat_argv = ["stressapptest", "-M", str(memory["selected_mib"]), "-s", str(sat_seconds),
                    "-W", "-v", "12", "-l", str(sat_log)]
        result["commands"] = {"stressapptest": sat_argv, "fio": fio_args(disk["size_bytes"], seconds=seconds)}
        result["phase"] = "initializing memory"
        sat = Child("stressapptest", sat_argv, directory / "stressapptest.console.log")
        children.append(sat)
        deadline = time.monotonic() + 3600
        # The verbose countdown marker occurs after memory initialization and worker startup.
        # Extra 120 seconds on SAT leaves room for fio launch/teardown while retaining full overlap.
        last_marker_absent = sat.started
        while True:
            check_stop()
            read_started = time.monotonic()
            text = sat_log.read_text(errors="replace") if sat_log.exists() else ""
            if f"Log: Starting countdown with {sat_seconds} seconds" in text:
                sat_countdown_seen = time.monotonic()
                break
            last_marker_absent = read_started
            monitor.sample()
            if sat.poll() is not None:
                raise TestError("stressapptest exited before its workload countdown; inspect its log.")
            if time.monotonic() > deadline:
                raise TestError("stressapptest did not start its countdown within one hour; no PASS is possible.")
            time.sleep(0.5)
        result["phase"] = "mixed memory and I/O"
        result["mixed_started_utc"] = utc()
        fio = Child("fio-mixed", result["commands"]["fio"], directory / "fio.console.log", cwd=temporary)
        children.append(fio)
        # Use the earlier observation with the marker ABSENT, not the potentially
        # delayed time at which it was seen. This gives a conservative end bound.
        overlap_deadline = last_marker_absent + sat_seconds - 5
        result["countdown_observation_gap_seconds"] = sat_countdown_seen - last_marker_absent
        while fio.poll() is None:
            check_stop()
            monitor.sample()
            if sat.poll() is not None:
                raise TestError("Memory workload exited before mixed I/O completed; full overlap was not established.")
            if time.monotonic() > overlap_deadline:
                raise TestError("I/O did not finish inside the memory workload interval; full overlap was not established.")
            time.sleep(1)
        if fio.ended > overlap_deadline:
            raise TestError("Mixed I/O finished outside the verified memory workload interval.")
        result["fio"] = fio_result(temporary / "fio-result.json", fio.poll(), seconds=seconds)
        result["phase"] = "finishing memory verification"
        wait_child(sat, monitor, sat_countdown_seen + sat_seconds + 3600)
        result["stressapptest"] = sat_result(sat_log.read_text(errors="replace"), sat.poll(), sat_seconds)
        check_stop()
        monitor.sample(force=True)
        workloads_ok = True
    except BaseException as exc:
        result["reasons"].append(str(exc) or type(exc).__name__)
        if isinstance(exc, MemoryTestFailure):
            result["memory_test_failure"] = True
        if not isinstance(exc, (TestError, KeyboardInterrupt)):
            (directory / "exception.txt").write_text(traceback.format_exc())
        log("Stopping: " + result["reasons"][-1])
    finally:
        # A crash during cleanup must leave a non-PASS checkpoint.
        result["status"] = "INCOMPLETE"
        result["phase"] = "finalizing"
        try:
            atomic_json(directory / "result.json", result)
        except OSError as exc:
            result["reasons"].append(f"Could not checkpoint finalization: {exc}")
            workloads_ok = False
        stopped = stop_children(children)
        if monitor:
            # Stop the collector only after load; take one final counter snapshot.
            monitor.kernel = None
            try:
                monitor.sample(force=True)
            except BaseException as exc:
                result["reasons"].append("Final monitoring: " + str(exc))
                workloads_ok = False
            try:
                monitor.close()
            except OSError as exc:
                result["reasons"].append(f"Closing ECC samples failed: {exc}")
                workloads_ok = False
        if sat is not None and (directory / "stressapptest.log").exists():
            try:
                evidence = sat_statistics((directory / "stressapptest.log").read_text(errors="replace"), sat.poll())
                result["stressapptest"] = evidence
                if evidence["hardware_incidents"] or evidence["errors"]:
                    result["memory_test_failure"] = True
            except (TestError, OSError):
                pass  # No completion statistics after an aborted initialization.
        if temporary:
            try:
                for name in ("fio-prepare.json", "fio-result.json"):
                    source = temporary / name
                    if source.is_file():
                        shutil.copyfile(source, directory / name)
                if stopped:
                    # Remove only the regular file we created. Never recurse over an arbitrary path.
                    target = temporary / "test.bin"
                    if target.exists() and not target.is_symlink() and stat.S_ISREG(target.lstat().st_mode):
                        target.unlink()
                    for name in ("fio-prepare.json", "fio-result.json"):
                        (temporary / name).unlink(missing_ok=True)
                    try:
                        temporary.rmdir()
                    except OSError:
                        result["warnings"].append(f"Temporary directory remains for inspection: {temporary}")
                else:
                    result["reasons"].append("A child process group could not be stopped; temporary I/O file retained.")
                    workloads_ok = False
            except OSError as exc:
                result["reasons"].append(f"I/O log preservation/cleanup failed: {exc}; inspect {temporary}.")
                workloads_ok = False
        for child in children:
            if child.log_error:
                result["reasons"].append(f"Saving {child.name} log failed: {child.log_error}")
                workloads_ok = False
            try:
                child.close()
            except OSError as exc:
                result["reasons"].append(f"Closing {child.name} log failed: {exc}")
                workloads_ok = False
        for name, argv in (("counts-end.txt", ["ras-mc-ctl", "--error-count"]),
                           ("ras-end.txt", ["ras-mc-ctl", "--errors"]),
                           ("ras-summary.txt", ["ras-mc-ctl", "--summary"])):
            try:
                capture(directory / name, argv, timeout=15)
            except OSError as exc:
                result["reasons"].append(f"Saving {name} failed: {exc}")
                workloads_ok = False
        # Stop requests can arrive while children are being reaped or logs saved.
        # They must still prevent a successful final result.
        try:
            check_stop()
        except TestError as exc:
            result["reasons"].append(str(exc))
            workloads_ok = False
        result["workload_complete"] = workloads_ok
        if result.get("ecc_observed"):
            result["status"] = "FAIL"
            result["reasons"].append("Nonzero ECC counts were observed, including any counts present at the start.")
        elif result["memory_test_failure"]:
            result["status"] = "FAIL"
            result["reasons"].append("stressapptest recorded hardware incidents or test errors; review its log.")
        elif not workloads_ok or result["reasons"]:
            result["status"] = "INCOMPLETE"
        elif seconds < 24 * 3600:
            result["status"] = "SMOKE_OK"
        elif memory["reduced"]:
            result["status"] = "CLEAN_REDUCED_LOAD"
        else:
            result["status"] = "PASS"
        result["phase"] = "finished"
        result["finished_utc"] = utc()
        result["exit_codes"] = {child.name: child.poll() for child in children}
        atomic_json(directory / "result.json", result)
        write_summary(directory, result)
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)
        for descriptor in lock_fds:
            os.close(descriptor)
    log(f"RESULT: {result['status']} — {directory / 'summary.txt'}")
    try:
        staging_archive = shutil.make_archive(str(directory) + ".packing", "gztar",
                                              root_dir=directory.parent, base_dir=directory.name)
        archive = str(directory) + ".tar.gz"
        os.replace(staging_archive, archive)
        log(f"Results archive: {archive}")
    except (OSError, ValueError) as exc:
        log(f"Results remain in {directory}; archive could not be created: {exc}")
    return {"PASS": 0, "SMOKE_OK": 0, "CLEAN_REDUCED_LOAD": 3, "FAIL": 1, "INCOMPLETE": 2}[result["status"]]


def report(root):
    paths = sorted(Path(root).expanduser().glob("*/result.json"))
    if not paths:
        print("No saved runs found.")
        return
    for path in paths:
        try:
            data = json.loads(path.read_text())
            status = data["status"]
            if status == "RUNNING":
                if data["boot_id"] != boot_id():
                    status = "INCOMPLETE (previous boot)"
                elif (not data.get("pid_start_ticks")
                      or process_identity(data.get("pid", -1)) != data["pid_start_ticks"]):
                    status = "INCOMPLETE (runner no longer exists)"
            print(f"{data['started_utc']}  {data['label']}  {status}\n"
                  f"  boot={data['boot_id']}  new_errors={data.get('new_errors', {})}\n  {path.parent}")
        except (OSError, ValueError, KeyError) as exc:
            print(f"Unreadable result {path}: {exc}")


def service_state(unit=UNIT):
    response = cmd(["systemctl", "show", unit, "--property=ActiveState", "--value"], required=False)
    return response.stdout.strip() if response.returncode == 0 else "not loaded"


def effective_status(data):
    status = data["status"]
    if status == "RUNNING":
        if data["boot_id"] != boot_id():
            return "INCOMPLETE (previous boot)"
        if not data.get("pid_start_ticks") or process_identity(data.get("pid", -1)) != data["pid_start_ticks"]:
            return "INCOMPLETE (runner no longer exists)"
    return status


def show_status(root):
    print(f"Service: {service_state()}")
    root = Path(root).expanduser()
    paths = sorted(root.glob("*/result.json"), key=lambda p: p.stat().st_mtime_ns)
    if not paths:
        print("No test result has been created yet.")
        return
    path = paths[-1]
    data = json.loads(path.read_text())
    print(f"Result: {effective_status(data)}")
    print(f"Phase: {data.get('phase', 'unknown')}")
    print(f"Started: {data['started_utc']}")
    print(f"Requested mixed load: {data['requested_seconds'] / 3600:g} hours")
    print(f"ECC: {data.get('last_totals', data.get('baseline_totals', {}))}")
    print(f"New errors: {data.get('new_errors', {})}")
    print(f"Last update: {data.get('finished_utc', data.get('heartbeat_utc', data['started_utc']))}")
    print(f"Result directory: {path.parent}")
    archive = Path(str(path.parent) + ".tar.gz")
    if archive.exists():
        print(f"Results archive: {archive}")
    for reason in data.get("reasons", []):
        print("Reason: " + reason)


def validate_load_options(args):
    if not math.isfinite(args.hours) or not (1 / 60 <= args.hours <= 72):
        raise TestError("Choose a duration between one minute and 72 hours.")
    if args.io_gib is not None and args.io_gib < 1:
        raise TestError("--io-gib must be positive.")
    if not 1 <= args.sample_seconds <= 60:
        raise TestError("--sample-seconds must be between 1 and 60.")
    if args.memory_mib is not None and args.memory_mib < 1024:
        raise TestError("--memory-mib must be at least 1024.")
    if args.label is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", args.label):
        raise TestError("Use 1-64 letters, digits, dots, underscores or hyphens for --label.")
    for name, value in hardware_expectations(args).items():
        if value is not None and value < 1:
            raise TestError("--" + name.replace("_", "-") + " must be positive.")
    driver = getattr(args, "edac_driver", None)
    if driver is not None and not re.fullmatch(r"[A-Za-z0-9_]+_edac", driver.replace("-", "_")):
        raise TestError("--edac-driver must be one module name ending in _edac.")


def select_io_size(directory, requested):
    if requested is not None:
        return requested
    size = min(64, shutil.disk_usage(directory).free // GIB - 8)
    if size < 4:
        raise TestError("Automatic disk setup needs at least 12 GiB free (4 GiB test file plus 8 GiB reserve). "
                        "Free space or rerun with --io-dir pointing to a larger filesystem.")
    return size


def launch(args):
    require_host()
    validate_load_options(args)
    launch_fd = os.open("/run/lock/ecc-memory-stress-test-launch.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(launch_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(launch_fd)
        raise TestError("Another launch is already in progress.") from exc
    try:
        if service_state() in ("active", "activating", "deactivating"):
            log("The test service is already running or stopping; no second test was started.")
            show_status(args.results)
            return 0
        if service_state(LEGACY_UNIT) in ("active", "activating", "deactivating"):
            raise TestError("An older test service is already active; let it finish before starting this version.")
        try:
            test_fds = acquire_test_locks()
        except BlockingIOError as exc:
            raise TestError("An ECC test is already running on this host; no second test was started.") from exc
        for descriptor in test_fds:
            os.close(descriptor)
        configure_monitoring(getattr(args, "edac_driver", None))
        preflight(args)
        memory = memory_plan(args.memory_mib)
        if args.io_dir is None:
            directory = DEFAULT_IO
            for part in (directory.parent, directory):
                if part.is_symlink():
                    raise TestError(f"Refusing a symlink at the default test location: {part}")
                part.mkdir(parents=True, exist_ok=True, mode=0o700)
                if part.stat().st_uid != 0 or part.stat().st_mode & 0o022:
                    raise TestError(f"Default test directory must be root-owned and private: {part}")
        else:
            directory = Path(args.io_dir).expanduser().resolve(strict=True)
        size = select_io_size(directory, args.io_gib)
        disk = io_plan(directory, size)
        root = Path(args.results).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.stat().st_uid != 0 or root.stat().st_mode & 0o022:
            raise TestError("Results directory must be root-owned and not writable by group/others.")
        label = args.label or "ecc-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + boot_id()[:8]
        log(f"Ready: ECC reporting verified; {memory['selected_mib']} MiB RAM ({memory['percent_of_total']}%).")
        log(f"Disk: {disk['mount']['source']} ({disk['mount']['fstype']}); {size} GiB temporary file in {directory}.")
        log(f"Starting {args.hours:g} hours of mixed load; preparation and verification add some time.")
        if memory["reduced"]:
            log("Available RAM is below the 80% target; a clean run will be labeled CLEAN_REDUCED_LOAD.")
        cmd(["systemctl", "reset-failed", UNIT], required=False)
        argv = ["systemd-run", "--unit=" + UNIT, "--collect", "--property=Type=exec",
                "--property=KillMode=control-group", "--property=Restart=no", "--property=TimeoutStopSec=240",
                "/usr/bin/python3", str(Path(__file__).resolve()), "run", "--io-dir", str(directory),
                "--hours", str(args.hours), "--label", label, "--io-gib", str(size),
                "--sample-seconds", str(args.sample_seconds), "--results", str(root)]
        argv += ["--memory-mib", str(memory["selected_mib"])]
        for name, value in hardware_expectations(args).items():
            if value is not None:
                argv += ["--" + name.replace("_", "-"), str(value)]
        prior_records = set(root.glob(f"*-{label}-*/result.json"))
        response = cmd(argv)
        print(response.stdout.strip(), flush=True)
        # Confirm the runner wrote its durable record rather than merely accepting a service job.
        deadline = time.monotonic() + 30
        record = None
        while time.monotonic() < deadline:
            candidates = sorted(p for p in root.glob(f"*-{label}-*/result.json") if p not in prior_records)
            if candidates:
                candidate = candidates[-1]
                data = json.loads(candidate.read_text())
                if data.get("status") not in ("RUNNING", "PASS", "SMOKE_OK", "CLEAN_REDUCED_LOAD"):
                    raise TestError(f"Test stopped during startup: {data.get('status')}; inspect {candidate.parent}.")
                if data.get("status") == "RUNNING" and effective_status(data) != "RUNNING":
                    raise TestError(f"Test runner stopped during startup; inspect {candidate.parent}.")
                record = candidate
                break
            if service_state() not in ("active", "activating"):
                details = cmd(["journalctl", "-u", UNIT, "-n", "30", "--no-pager"], required=False)
                raise TestError("The test service stopped before creating its result.\n" + details.stdout)
            time.sleep(1)
        if record is None:
            raise TestError("Startup is taking longer than expected; the service may still be running. "
                            "Use ecc-memory-stress-test status or logs before retrying.")
        print("\nTEST STARTED. You may disconnect from SSH.\n", flush=True)
        print(f"Results: {record.parent}")
        print("A .tar.gz results bundle will be created automatically when the run finishes.")
        print("Status: sudo ecc-memory-stress-test status")
        print("Logs:   sudo ecc-memory-stress-test logs")
        print("Stop:   sudo ecc-memory-stress-test stop")
        return 0
    finally:
        os.close(launch_fd)


def add_hardware_options(parser):
    parser.add_argument("--expect-speed", type=int, help="require this configured speed (MT/s) on every populated DIMM")
    parser.add_argument("--expect-dimms", type=int, help="require this populated DIMM count")
    parser.add_argument("--expect-dimm-gib", type=int, help="require each populated DIMM to have this capacity in GiB")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", aliases=["launch"], help="configure and automatically start a detached test")
    start.add_argument("--io-dir", help="optional existing storage directory; default created automatically")
    start.add_argument("--hours", type=float, default=72, help="mixed load hours; default 72")
    start.add_argument("--label", help="optional run label; default generated from time and boot ID")
    start.add_argument("--io-gib", type=int, help="optional file size; default automatic, up to 64 GiB")
    start.add_argument("--memory-mib", type=int, help="optional RAM allocation override")
    start.add_argument("--sample-seconds", type=int, default=30)
    start.add_argument("--results", default=str(RESULTS))
    start.add_argument("--edac-driver", help="matching memory-controller module to try when EDAC reporting is absent")
    add_hardware_options(start)
    status = commands.add_parser("status", help="show current phase, ECC counts and latest result")
    status.add_argument("--results", default=str(RESULTS))
    commands.add_parser("logs", help="follow the live test log; Ctrl-C only closes the viewer")
    commands.add_parser("stop", help="stop the workload and preserve an incomplete result")
    setup_parser = commands.add_parser("setup", help="install packages, load EDAC, enable rasdaemon; no load test")
    setup_parser.add_argument("--edac-driver")
    check = commands.add_parser("check", help="verify kernel ECC reporting and optional hardware expectations")
    add_hardware_options(check)
    run = commands.add_parser("run", help="run the load and save an audited result")
    run.add_argument("--io-dir", required=True, help="existing directory on a local test disk filesystem")
    run.add_argument("--hours", type=float, default=24, help="mixed load hours, default 24, maximum 72")
    run.add_argument("--label", default="manual-run", help="operator label for this cold boot/run")
    run.add_argument("--io-gib", type=int, default=64, help="temporary file size in GiB, default 64")
    run.add_argument("--memory-mib", type=int, help="explicit RAM allocation; default aims for 80%% of total RAM")
    run.add_argument("--sample-seconds", type=int, default=30, help="ECC sampling interval, 1-60 (default 30)")
    run.add_argument("--results", default=str(RESULTS), help="persistent results directory")
    add_hardware_options(run)
    reports = commands.add_parser("report", help="list saved results across boots")
    reports.add_argument("--results", default=str(RESULTS))
    arguments = sys.argv[1:]
    if not arguments or arguments[0].startswith("--") and arguments[0] not in ("--help", "--version"):
        arguments = ["start"] + arguments
    args = parser.parse_args(arguments)
    try:
        if args.command in ("start", "launch"):
            return launch(args)
        elif args.command == "status":
            show_status(args.results)
        elif args.command == "logs":
            return subprocess.call(["journalctl", "-f", "-u", UNIT, "--no-pager"], env=ENV)
        elif args.command == "stop":
            if os.geteuid() != 0:
                raise TestError("Run stop as root.")
            if service_state() not in ("active", "activating", "deactivating"):
                print("No active test service to stop.")
                show_status(RESULTS)
                return 0
            response = cmd(["systemctl", "stop", UNIT], timeout=260, required=False)
            print(response.stdout.strip())
            if response.returncode:
                raise TestError("The stop request failed; inspect the service before starting another run.")
            show_status(RESULTS)
        elif args.command == "setup":
            setup(args.edac_driver)
        elif args.command == "check":
            preflight(args)
        elif args.command == "report":
            report(args.results)
        else:
            validate_load_options(args)
            return run_test(args)
    except (TestError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
