"""Synthetic fixtures only. External commands are prohibited by the test harness."""

import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import signal
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("runner", ROOT / "src/runner.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def snapshot(ce=0, ue=0):
    return {"utc": "2026-01-01T00:00:00+00:00", "monotonic": 1000, "boot_id": "test-boot",
            "counters": {"mc0/ce_count": ce, "mc0/ue_count": ue, "mc0/dimm0/dimm_ce_count": ce},
            "timers": {"mc0": 100}, "topology": {"mc0/size_mb": "32768",
            "mc0/dimm0/size": "32768", "mc0/dimm0/dimm_edac_mode": "SECDED"}}


def options(**changes):
    data = dict(hours=72, io_gib=None, memory_mib=None, sample_seconds=30, label=None,
                expect_speed=None, expect_dimms=None, expect_dimm_gib=None, edac_driver=None)
    data.update(changes)
    return SimpleNamespace(**data)


def sat_text(seconds=86400, incidents=0, errors=0):
    return (f"Stats: Completed: 200.0M in {seconds}s 100.0MB/s, "
            f"with {incidents} hardware incidents, {errors} errors\nStatus: PASS\n")


def fio_data(seconds=86400, written=4096, read=4096, error=0):
    return {"jobs": [{"error": error, "job_runtime": seconds * 1000,
                      "write": {"io_bytes": written}, "read": {"io_bytes": read}}]}


class OfflineCase(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".work/tests"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name in ("Popen", "run", "call"):
            self.stack.enter_context(patch.object(r.subprocess, name,
                side_effect=AssertionError("Offline tests must never execute external commands")))
        self.stack.enter_context(patch.object(r.os, "killpg",
            side_effect=AssertionError("Offline tests must never signal real processes")))
        self.stack.enter_context(patch.object(r, "log"))
        self.stack.enter_context(patch.object(r, "STOP", None))

    def mock(self, name, **kwargs):
        return self.stack.enter_context(patch.object(r, name, **kwargs))


class HardwareTests(OfflineCase):
    def test_dimms_parse_units_empty_slots_and_legacy_speed(self):
        text = ("Memory Device\n\tSize: 48 GB\n\tConfigured Memory Speed: 2400 MT/s\n"
                "\tLocator: A1\nMemory Device\n\tSize: No Module Installed\n"
                "Memory Device\n\tSize: 1024 MB\n\tConfigured Clock Speed: 1600 MHz\n"
                "Memory Device\n\tSize: 1 TB\n\tConfigured Memory Speed: Unknown\n")
        dimms = r.parse_dimms(text)
        self.assertEqual([d["size_mib"] for d in dimms], [49152, 1024, 1048576])
        self.assertEqual([d["configured_mts"] for d in dimms], [2400, 1600, None])

    def test_inventory_is_optional_without_expectations(self):
        r.validate_dimms([])
        r.validate_dimms([{"size_mib": None, "configured_mts": None}])

    def test_expectations_require_evidence(self):
        for expectation in (dict(expect_speed=2400), dict(expect_dimms=4), dict(expect_dimm_gib=48)):
            with self.subTest(expectation=expectation), self.assertRaises(r.TestError):
                r.validate_dimms([], **expectation)
            with self.subTest(unknown=expectation), self.assertRaises(r.TestError):
                r.validate_dimms([{"size_mib": None, "configured_mts": None}], **expectation)

    def test_matching_and_mismatching_expectations(self):
        dimms = [{"size_mib": 49152, "configured_mts": 2400}] * 4
        r.validate_dimms(dimms, expect_speed=2400, expect_dimms=4, expect_dimm_gib=48)
        for expectation in (dict(expect_speed=3200), dict(expect_dimms=2), dict(expect_dimm_gib=32)):
            with self.subTest(expectation=expectation), self.assertRaises(r.TestError):
                r.validate_dimms(dimms, **expectation)

    def test_correction_modes_required_even_with_zero_counters(self):
        for mode in ("None", "Unknown", "EC", "ED", "", "PARITY"):
            s = snapshot()
            s["topology"]["mc0/dimm0/dimm_edac_mode"] = mode
            with self.subTest(mode=mode), self.assertRaises(r.TestError):
                r.verify_ecc_modes(s)
        self.assertEqual(r.verify_ecc_modes(snapshot())["mc0/dimm0"]["mode"], "SECDED")

    def test_legacy_csrow_and_empty_slots(self):
        s = snapshot()
        s["topology"] = {"mc0/size_mb": "32768", "mc0/csrow0/size_mb": "32768",
                         "mc0/csrow0/edac_mode": "SECDED", "mc0/csrow1/size_mb": "0"}
        self.assertIn("mc0/csrow0", r.verify_ecc_modes(s))

    def test_missing_or_empty_population_rejected(self):
        for topology in ({}, {"mc0/size_mb": "0"}, {"mc0/dimm0/size": "unknown"}):
            s = snapshot()
            s["topology"] = topology
            with self.subTest(topology=topology), self.assertRaises(r.TestError):
                r.verify_ecc_modes(s)

    def test_capacity_coverage_and_tolerance(self):
        self.assertEqual(r.verify_edac_capacity(snapshot(), 32768)["reported_mib"], 32768)
        r.verify_edac_capacity(snapshot(), 33000)
        with self.assertRaises(r.TestError):
            r.verify_edac_capacity(snapshot(), 65536)
        for size in ("unknown", "-1", "0"):
            s = snapshot()
            s["topology"]["mc0/size_mb"] = size
            with self.subTest(size=size), self.assertRaises(r.TestError):
                r.verify_edac_capacity(s, 32768)

    def test_edac_fixture_and_irrelevant_symlinks(self):
        mc = self.directory / "mc0"
        (mc / "dimm0").mkdir(parents=True)
        for path, value in {"ce_count": "0", "ue_count": "0", "seconds_since_reset": "50",
                            "size_mb": "32768", "dimm0/size": "32768",
                            "dimm0/dimm_edac_mode": "SECDED", "dimm0/dimm_ce_count": "0"}.items():
            (mc / path).write_text(value)
        (mc / "subsystem").symlink_to(mc, target_is_directory=True)
        self.mock("boot_id", return_value="fixture")
        result = r.read_edac(self.directory)
        self.assertEqual(result["boot_id"], "fixture")
        self.assertEqual(r.totals(result), {"ce": 0, "ue": 0})
        r.verify_ecc_modes(result)
        (mc / "ue_count").unlink()
        with self.assertRaises(r.TestError):
            r.read_edac(self.directory)

    def test_negative_or_missing_counter_rejected(self):
        path = self.directory / "counter"
        for value in ("-1", "unknown", ""):
            path.write_text(value)
            with self.subTest(value=value), self.assertRaises(r.TestError):
                r.read_number(path)
        with self.assertRaises(r.TestError):
            r.read_edac(self.directory)

    def test_aliases_filter_non_edac_and_deduplicate(self):
        self.mock("hardware_modaliases", return_value=["cpu:test", "pci:test"])
        self.mock("cmd", return_value=SimpleNamespace(returncode=0, stdout="i10nm_edac\ne1000\ni10nm-edac\n"))
        self.stack.enter_context(patch.object(Path, "read_text", return_value="vendor_id : GenuineIntel"))
        self.assertEqual(r.discover_edac_candidates(), ["i10nm_edac"])

    def test_amd_fallback_is_vendor_specific(self):
        self.mock("hardware_modaliases", return_value=[])
        for vendor, expected in (("AuthenticAMD", ["amd64_edac"]), ("GenuineIntel", [])):
            with self.subTest(vendor=vendor), patch.object(Path, "read_text", return_value=f"vendor_id : {vendor}\n"):
                self.assertEqual(r.discover_edac_candidates(), expected)

    def test_existing_reporting_does_not_load_modules(self):
        self.mock("EDAC", new=self.directory)
        (self.directory / "mc0").mkdir()
        self.mock("read_edac", return_value=snapshot())
        command = self.mock("cmd")
        self.assertEqual(r.ensure_edac()["source"], "existing")
        command.assert_not_called()


class ContinuityTests(OfflineCase):
    def test_valid_continuity_and_nonduplicated_totals(self):
        first = snapshot(3)
        current = copy.deepcopy(first)
        current["monotonic"] += 30
        current["timers"]["mc0"] += 30
        r.continuity(first, first, current)
        self.assertEqual(r.totals(first)["ce"], 3)

    def test_counter_reset_topology_boot_and_timer_changes_rejected(self):
        first = snapshot(1)
        mutations = [lambda s: s.update(boot_id="new-boot"),
                     lambda s: s["counters"].update({"mc0/ce_count": 0}),
                     lambda s: s["counters"].pop("mc0/ue_count"),
                     lambda s: s["topology"].update({"mc0/size_mb": "16384"}),
                     lambda s: s["timers"].update({"mc1": 0}),
                     lambda s: s["timers"].update({"mc0": 0}),
                     lambda s: s.update(monotonic=1100)]
        for mutation in mutations:
            current = copy.deepcopy(first)
            mutation(current)
            with self.subTest(current=current), self.assertRaises(r.TestError):
                r.continuity(first, first, current)

    def test_stale_running_results_never_become_pass(self):
        data = {"status": "RUNNING", "boot_id": "test-boot", "pid": 123, "pid_start_ticks": "10"}
        self.mock("boot_id", return_value="test-boot")
        identity = self.mock("process_identity", return_value="10")
        self.assertEqual(r.effective_status(data), "RUNNING")
        identity.return_value = "11"
        self.assertIn("INCOMPLETE", r.effective_status(data))
        data["boot_id"] = "old-boot"
        self.assertIn("previous boot", r.effective_status(data))


class PlanTests(OfflineCase):
    def test_full_and_reduced_memory_allocation(self):
        info = self.mock("memory_info", return_value={"MemTotal": 32768 * r.MIB, "MemAvailable": 32000 * r.MIB})
        plan = r.memory_plan()
        self.assertEqual(plan["selected_mib"], 32768 * 80 // 100)
        self.assertFalse(plan["reduced"])
        info.return_value["MemAvailable"] = 16000 * r.MIB
        self.assertTrue(r.memory_plan()["reduced"])
        with self.assertRaises(r.TestError):
            r.memory_plan(32000)

    def test_insufficient_ram_rejected(self):
        self.mock("memory_info", return_value={"MemTotal": 32768 * r.MIB, "MemAvailable": 1000 * r.MIB})
        with self.assertRaises(r.TestError):
            r.memory_plan()

    def test_io_sizing_reserves_space(self):
        with patch.object(r.shutil, "disk_usage", return_value=SimpleNamespace(free=100 * r.GIB)) as usage:
            self.assertEqual(r.select_io_size(self.directory, None), 64)
            self.assertEqual(r.select_io_size(self.directory, 2), 2)
            usage.return_value.free = 12 * r.GIB
            self.assertEqual(r.select_io_size(self.directory, None), 4)
            usage.return_value.free = 11 * r.GIB
            with self.assertRaises(r.TestError):
                r.select_io_size(self.directory, None)

    def test_filesystem_and_capacity_gates(self):
        mount = {"filesystems": [{"fstype": "ext4", "source": "/dev/example", "target": "/mnt/example"}]}
        command = self.mock("cmd", return_value=SimpleNamespace(stdout=json.dumps(mount)))
        with patch.object(r.shutil, "disk_usage", return_value=SimpleNamespace(free=12 * r.GIB)):
            self.assertEqual(r.io_plan(self.directory, 4)["size_bytes"], 4 * r.GIB)
            with self.assertRaises(r.TestError):
                r.io_plan(self.directory, 5)
            mount["filesystems"][0]["fstype"] = "tmpfs"
            command.return_value.stdout = json.dumps(mount)
            with self.assertRaises(r.TestError):
                r.io_plan(self.directory, 4)
        file = self.directory / "not-a-directory"
        file.touch()
        with self.assertRaises(r.TestError):
            r.io_plan(file, 4)

    def test_fio_uses_only_private_regular_filename(self):
        args = r.fio_args(4096, seconds=60)
        self.assertIn("--filename=test.bin", args)
        self.assertIn("--allow_file_create=0", args)
        self.assertIn("--direct=1", args)

    def test_option_limits(self):
        r.validate_load_options(options())
        for changes in (dict(hours=float("nan")), dict(hours=float("inf")), dict(hours=0),
                        dict(hours=73), dict(io_gib=0), dict(memory_mib=1023),
                        dict(sample_seconds=0), dict(sample_seconds=61), dict(label="../bad"),
                        dict(expect_speed=0), dict(expect_dimms=-1), dict(edac_driver="mod;bad")):
            with self.subTest(changes=changes), self.assertRaises(r.TestError):
                r.validate_load_options(options(**changes))


class WorkloadEvidenceTests(OfflineCase):
    def test_stressapptest_success_and_missing_or_early_evidence(self):
        self.assertEqual(r.sat_result(sat_text(), 0, 86400)["errors"], 0)
        for text, code in (("Status: PASS", 0), (sat_text(100), 0), (sat_text(), 1),
                           (sat_text() + "exiting early", 0), (sat_text().replace("PASS", "FAIL"), 0)):
            with self.subTest(text=text, code=code), self.assertRaises(r.TestError):
                r.sat_result(text, code, 86400)

    def test_explicit_hardware_errors_are_failures(self):
        for text in (sat_text(incidents=1), sat_text(errors=1)):
            with self.subTest(text=text), self.assertRaises(r.MemoryTestFailure):
                r.sat_result(text, 0, 86400)

    def test_fio_success_and_missing_or_early_evidence(self):
        path = self.directory / "fio.json"
        path.write_text(json.dumps(fio_data()))
        self.assertEqual(r.fio_result(path, 0, seconds=86400)["runtime_seconds"], 86400)
        for data, code in (({}, 0), ({"jobs": []}, 0), (fio_data(error=1), 0),
                           (fio_data(seconds=10), 0), (fio_data(read=0), 0),
                           (fio_data(written=0), 0), (fio_data(), 1)):
            path.write_text(json.dumps(data))
            with self.subTest(data=data, code=code), self.assertRaises(r.TestError):
                r.fio_result(path, code, seconds=86400)

    def test_fio_preparation_must_fill_file(self):
        path = self.directory / "fio.json"
        path.write_text(json.dumps(fio_data(written=4095)))
        with self.assertRaises(r.TestError):
            r.fio_result(path, 0, size=4096)

    def test_nonfinite_fio_runtime_cannot_pass(self):
        path = self.directory / "fio.json"
        for runtime in (float("nan"), float("inf"), float("-inf")):
            path.write_text(json.dumps(fio_data(seconds=runtime)))
            with self.subTest(runtime=runtime), self.assertRaises(r.TestError):
                r.fio_result(path, 0, seconds=86400)


class MonitorTests(OfflineCase):
    def monitor(self, initial=None):
        result = {"phase": "mixed memory and I/O", "memory": {"stop_below_mib": 512},
                  "io": {"directory": str(self.directory)}, "platform": {"rasdaemon": {"pid": 123}}}
        first = initial or snapshot()
        self.mock("read_edac", return_value=first)
        self.mock("memory_info", return_value={"MemAvailable": 2048 * r.MIB, "SwapFree": 0})
        self.mock("daemon_state", return_value={"pid": 123})
        self.mock("cmd", return_value=SimpleNamespace(returncode=0, stdout="0"))
        self.stack.enter_context(patch.object(r.time, "monotonic", return_value=1000))
        self.stack.enter_context(patch.object(r.shutil, "disk_usage", return_value=SimpleNamespace(free=8 * r.GIB)))
        monitor = r.Monitor(self.directory, result, 30, initial=first)
        self.addCleanup(monitor.close)
        return monitor, result

    def test_baseline_errors_remain_failure_evidence(self):
        monitor, result = self.monitor(snapshot(ce=1))
        monitor.sample(force=True)
        self.assertTrue(result["ecc_observed"])
        self.assertEqual(result["new_errors"]["ce"], 0)
        self.assertTrue((self.directory / "result.json").exists())

    def test_uncorrected_errors_stop_load(self):
        monitor, result = self.monitor(snapshot(ue=1))
        with self.assertRaisesRegex(r.TestError, "uncorrected"):
            monitor.sample(force=True)
        self.assertTrue(result["ecc_observed"])

    def test_collector_exit_prevents_clean_result(self):
        monitor, _ = self.monitor()
        monitor.kernel = SimpleNamespace(poll=lambda: 0)
        with self.assertRaisesRegex(r.TestError, "collector"):
            monitor.sample(force=True)

    def test_daemon_restart_prevents_clean_result(self):
        monitor, _ = self.monitor()
        r.daemon_state.return_value = {"pid": 124}
        with self.assertRaisesRegex(r.TestError, "restarted"):
            monitor.sample(force=True)

    def test_memory_and_disk_reserves_stop_load(self):
        monitor, _ = self.monitor()
        r.memory_info.return_value["MemAvailable"] = 100 * r.MIB
        with self.assertRaisesRegex(r.TestError, "memory"):
            monitor.sample(force=True)
        r.memory_info.return_value["MemAvailable"] = 2048 * r.MIB
        r.shutil.disk_usage.return_value.free = 3 * r.GIB
        with self.assertRaisesRegex(r.TestError, "filesystem"):
            monitor.sample(force=True)


class CliTests(OfflineCase):
    def test_default_start_and_option_forwarding_without_launch(self):
        launch = self.mock("launch", return_value=0)
        with patch.object(r.sys, "argv", ["runner.py"]):
            self.assertEqual(r.main(), 0)
        args = launch.call_args.args[0]
        self.assertEqual(args.hours, 72)
        self.assertEqual(r.hardware_expectations(args), {"expect_speed": None, "expect_dimms": None, "expect_dimm_gib": None})
        with patch.object(r.sys, "argv", ["runner.py", "--expect-speed", "2400", "--hours", "24"]):
            self.assertEqual(r.main(), 0)
        self.assertEqual(launch.call_args.args[0].expect_speed, 2400)

    def test_run_invalid_options_do_not_reach_workload(self):
        run = self.mock("run_test")
        with patch.object(r.sys, "argv", ["runner.py", "run", "--io-dir", "/unused", "--hours", "nan"]), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(r.main(), 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
