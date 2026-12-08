"""Exercise run orchestration with fake time, commands, hardware and child processes.

Only tiny fixture files are written under .work. No workload is executed.
"""

import json
from pathlib import Path
import signal
from types import SimpleNamespace
from unittest.mock import patch

from test_runner import OfflineCase, fio_data, options, r, sat_text, snapshot


class LifecycleTests(OfflineCase):
    def simulate(self, hours=24, reduced=False, ce=0, failure=None):
        clock = SimpleNamespace(now=1000.0)
        self.stack.enter_context(patch.object(r.time, "monotonic", side_effect=lambda: clock.now))
        self.stack.enter_context(patch.object(r.time, "sleep", side_effect=lambda _: setattr(clock, "now", clock.now + 60)))
        seconds = int(hours * 3600)
        info = {"dmi": "fixture", "warnings": [], "dimms": [], "initial_edac": snapshot(ce),
                "rasdaemon": {"pid": 123}, "expectations": {}}
        self.mock("preflight", return_value=info)
        self.mock("memory_plan", return_value={"selected_mib": 2048, "percent_of_total": 80,
                                              "reduced": reduced, "stop_below_mib": 512})
        self.mock("io_plan", return_value={"size_bytes": 64, "directory": str(self.directory),
                                          "mount": {"fstype": "ext4"}})
        self.mock("acquire_test_locks", return_value=[])
        self.mock("boot_id", return_value="test-boot")
        self.mock("process_identity", return_value="100")
        self.mock("inventory")
        self.mock("capture")
        root = self.directory / "results"
        original_stat = Path.stat

        def fixture_stat(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path == root:
                return SimpleNamespace(st_uid=0, st_mode=result.st_mode)
            return result

        self.stack.enter_context(patch.object(Path, "stat", fixture_stat))

        class FakeMonitor:
            def __init__(self, directory, result, interval, initial):
                self.result = result
                self.kernel = None
                result.update(ecc_observed=bool(ce), baseline_totals={"ce": ce, "ue": 0},
                              last_totals={"ce": ce, "ue": 0}, new_errors={"ce": 0, "ue": 0})

            def sample(self, force=False):
                if failure == "monitor" and self.result["phase"] == "mixed memory and I/O":
                    raise r.TestError("Synthetic monitoring interruption")

            def close(self):
                pass

        class FakeChild:
            def __init__(self, name, argv, output, cwd=None):
                self.name, self.argv = name, argv
                self.started, self.ended, self.log_error = clock.now, None, None
                self.returncode = 0
                self.finishes = float("inf")
                output.write_text("synthetic child; no external command executed\n")
                if name == "fio-prepare":
                    self.finishes = clock.now
                    (cwd / "test.bin").write_bytes(b"x" * 64)
                    (cwd / "fio-prepare.json").write_text(json.dumps(fio_data(seconds=1, written=64)))
                    if failure == "prepare":
                        self.returncode = 1
                elif name == "stressapptest":
                    self.finishes = clock.now + (60 if failure == "overlap" else seconds + 120)
                    text = (f"Log: Starting countdown with {seconds + 120} seconds\n"
                            + sat_text(seconds + 120, errors=int(failure == "sat")))
                    Path(argv[argv.index("-l") + 1]).write_text(text)
                    if failure == "sat":
                        self.returncode = 1
                elif name == "fio-mixed":
                    self.finishes = clock.now + seconds + (180 if failure == "late_io" else 0)
                    (cwd / "fio-result.json").write_text(json.dumps(fio_data(seconds=seconds)))
                    if failure == "fio":
                        self.returncode = 1
                if failure == "log" and name == "fio-mixed":
                    self.log_error = "synthetic log write failure"

            def poll(self):
                if clock.now < self.finishes:
                    return None
                self.ended = self.ended if self.ended is not None else clock.now
                return self.returncode

            def close(self):
                pass

        def cleanup(children):
            if failure == "late_stop":
                r.STOP = signal.SIGTERM
            return failure != "cleanup"

        self.mock("Child", new=FakeChild)
        self.mock("Monitor", new=FakeMonitor)
        self.mock("stop_children", side_effect=cleanup)
        args = options(hours=hours, io_dir=str(self.directory), io_gib=1, results=str(root), label="offline")
        code = r.run_test(args)
        records = list(root.glob("*/result.json"))
        self.assertEqual(len(records), 1)
        result = json.loads(records[0].read_text())
        self.assertTrue((records[0].parent / "summary.txt").exists())
        self.assertTrue(Path(str(records[0].parent) + ".tar.gz").exists())
        return code, result

    def test_full_clean_run_passes(self):
        code, result = self.simulate()
        self.assertEqual((code, result["status"]), (0, "PASS"))
        self.assertTrue(result["workload_complete"])
        self.assertFalse(Path(result["temporary_io_directory"]).exists())

    def test_short_run_is_only_smoke(self):
        code, result = self.simulate(hours=1 / 60)
        self.assertEqual((code, result["status"]), (0, "SMOKE_OK"))

    def test_reduced_load_cannot_pass(self):
        code, result = self.simulate(reduced=True)
        self.assertEqual((code, result["status"]), (3, "CLEAN_REDUCED_LOAD"))

    def test_preexisting_ecc_errors_fail(self):
        code, result = self.simulate(ce=1)
        self.assertEqual((code, result["status"]), (1, "FAIL"))

    def test_memory_errors_fail(self):
        code, result = self.simulate(failure="sat")
        self.assertEqual((code, result["status"]), (1, "FAIL"))
        self.assertTrue(result["memory_test_failure"])

    def test_fio_error_cannot_pass(self):
        code, result = self.simulate(failure="fio")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))

    def test_preparation_error_cannot_pass(self):
        code, result = self.simulate(failure="prepare")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))

    def test_lost_monitoring_cannot_pass(self):
        code, result = self.simulate(failure="monitor")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))

    def test_insufficient_workload_overlap_cannot_pass(self):
        code, result = self.simulate(failure="overlap")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))

    def test_io_outside_overlap_window_cannot_pass(self):
        code, result = self.simulate(failure="late_io")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))

    def test_cleanup_failure_preserves_io_file_and_cannot_pass(self):
        code, result = self.simulate(failure="cleanup")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))
        self.assertTrue((Path(result["temporary_io_directory"]) / "test.bin").exists())

    def test_log_failure_cannot_pass(self):
        code, result = self.simulate(failure="log")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))

    def test_stop_during_finalization_cannot_pass(self):
        code, result = self.simulate(failure="late_stop")
        self.assertEqual((code, result["status"]), (2, "INCOMPLETE"))
