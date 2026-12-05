"""Offline tests for mgpu's Modal-specific behavior, against tests/fake_modal.py.

    python3 -m pytest ~/agent-skills/skills/gpu-offload/tests/test_mgpu.py -q

The shared command contract is in test_contract.py. The happy path is still
worth checking on a real T4 after changing mgpu (references/modal.md).
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
MGPU = HERE.parent / "scripts" / "mgpu"


class MgpuBase(unittest.TestCase):
    """Harness only; the tests are in the subclasses."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fakemodal-test-"))
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        self.env = {**os.environ, "HOME": str(self.tmp / "home"),
                    "MGPU_BACKEND": str(HERE / "fake_modal.py"), "FAKE_MODAL": str(self.fake),
                    "MGPU_START_WAIT": "4", "MGPU_RETRY_BASE": "0", "MGPU_UP_WAIT": "1"}
        self.addCleanup(self.reap)

    def reap(self):
        for pid in subprocess.run(["pgrep", "-f", str(self.tmp)], capture_output=True,
                                  text=True).stdout.split():
            try:
                os.killpg(int(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mgpu(self, *args, ok=True, env=None):
        r = subprocess.run([sys.executable, str(MGPU), *args], capture_output=True, text=True,
                           env={**self.env, **(env or {})}, cwd=self.tmp, timeout=120)
        if ok is not None:
            self.assertEqual(r.returncode == 0, ok, f"{args}: {r.stdout}{r.stderr}")
        return r

    def calls(self):
        return [json.loads(l) for l in (self.fake / "calls.log").read_text().splitlines()]

    def metas(self):
        return [json.loads(p.read_text()) for p in self.fake.glob("sbs/*/meta.json")]

    def root(self):
        return json.loads(self.mgpu("info", "s", "--json").stdout)["remote_root"]



class MgpuTest(MgpuBase):
    # ------------------------------------------------------------- up

    def test_unknown_gpu_is_refused_before_anything_is_created(self):
        r = self.mgpu("up", "s", "V100", ok=False)
        self.assertIn("unknown GPU", r.stderr)
        self.assertFalse((self.fake / "calls.log").exists())

    def test_g4_alias_requests_the_rtx_pro_6000(self):
        self.mgpu("up", "s", "g4")
        create = next(c for c in self.calls() if c[0] == "create")
        self.assertEqual(create[2], "RTX-PRO-6000")

    def test_max_life_over_24h_is_refused(self):
        r = self.mgpu("up", "s", "T4", "--max-life", "25h", ok=False)
        self.assertIn("24h", r.stderr)

    def test_no_capacity_cancels_the_queued_sandbox(self):
        self.mgpu("up", "s", "T4", ok=False, env={"FAKE_MODAL_NO_CAPACITY": "1"})
        self.assertEqual([m["state"] for m in self.metas()], ["terminated"])
        self.mgpu("up", "s", "T4")  # the name is free again

    def test_volume_is_mounted_by_default_and_reported(self):
        self.mgpu("up", "s", "T4")
        self.assertEqual(next(c for c in self.calls() if c[0] == "create")[6], "mgpu-data")
        self.assertEqual(json.loads(self.mgpu("info", "s", "--json").stdout)["durable_root"], "/vol")
        self.mgpu("up", "t", "T4", "--no-volume")
        self.assertIsNone(json.loads(self.mgpu("info", "t", "--json").stdout)["durable_root"])

    def test_cost_estimate_uses_gpu_list_price(self):
        self.mgpu("up", "s", "RTX-PRO-6000")
        tags = self.metas()[0]["tags"]
        self.assertAlmostEqual(float(tags["rate"]), 3.03 + 0.125 * 0.0473 + 0.125 * 0.008, places=3)

    def test_tag_limit_with_cpu_memory_and_default_volume(self):
        self.mgpu("up", "s", "cpu", "--max-life", "30m", "--cpu", "2", "--memory", "4")
        tags = self.metas()[0]["tags"]
        self.assertLessEqual(len(tags), 10)
        self.assertEqual((tags["cpu"], tags["memory"], tags["volume"]), ("2", "4", "mgpu-data"))
        self.assertEqual(float(tags["deadline"]) - float(tags["started"]), 1800)
        self.assertEqual(tags["hardware"], "cpu")

    def test_tag_update_failure_reports_that_the_sandbox_is_still_billing(self):
        r = self.mgpu("up", "s", "cpu", ok=False, env={"FAKE_MODAL_SET_TAGS_FAIL": "1"})
        self.assertIn("STILL BILLING", r.stderr)
        self.assertIn("mgpu down s", r.stderr)
        self.assertIn("tag update rejected", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual([m["state"] for m in self.metas()], ["running"])
        self.mgpu("down", "s")
        self.assertEqual([m["state"] for m in self.metas()], ["terminated"])

    # ------------------------------------------------------------- transport errors

    def test_wait_retries_transport_errors(self):
        self.mgpu("up", "s", "T4")
        self.mgpu("start", "s", "--", "bash", "-c", "sleep 1; exit 4")
        r = self.mgpu("wait", "s", "--poll", "1", ok=False, env={"FAKE_MODAL_EXEC_TRANSPORT": "2"})
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("transport error", r.stderr)
        self.assertIn("FINISHED exit=4", r.stderr)

    def test_persistent_transport_errors_are_not_reported_as_a_lost_session(self):
        self.mgpu("up", "s", "T4")
        self.mgpu("start", "s", "--", "sleep", "30")
        r = self.mgpu("wait", "s", "--poll", "1", ok=False, env={"FAKE_MODAL_EXEC_TRANSPORT": "99"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("is gone", r.stderr)
        self.assertNotIn("FINISHED", r.stderr)

    def test_failed_launch_is_cancelled_and_start_can_be_retried(self):
        self.mgpu("up", "s", "T4")
        marker = Path(self.root()) / "ran"
        r = self.mgpu("start", "s", "--", "touch", str(marker), ok=False,
                      env={"FAKE_MODAL_EXEC_TRANSPORT": "1"})
        self.assertIn("cancelled and will not run later", r.stderr)
        time.sleep(1)
        self.assertFalse(marker.exists())
        self.mgpu("start", "s", "--", "touch", str(marker))
        self.mgpu("wait", "s", "--poll", "1")
        self.assertTrue(marker.exists())

    def test_interrupted_push_leaves_nothing_under_the_real_name(self):
        self.mgpu("up", "s", "T4")
        f = self.tmp / "big.bin"
        f.write_bytes(os.urandom(50_000))
        dest = Path(self.root()) / "big.bin"
        self.mgpu("push", "s", str(f), str(dest), ok=False, env={"FAKE_MODAL_PUT_FAIL": "99"})
        self.assertFalse(dest.exists())
        self.assertEqual(list(dest.parent.glob("*.part")), [])
        self.mgpu("push", "s", str(f), str(dest))
        self.assertEqual(dest.read_bytes(), f.read_bytes())

    # ------------------------------------------------------------- beyond the contract minimum

    def test_sh_and_directory_pull_work_while_a_job_runs(self):
        self.mgpu("up", "s", "T4")
        out = Path(self.root()) / "out"
        self.mgpu("start", "s", "--", "bash", "-c",
                  'mkdir -p "$1/sub" && echo x > "$1/sub/a" && sleep 30', "_", str(out))
        deadline = time.time() + 10
        while not (out / "sub/a").exists() and time.time() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.mgpu("sh", "s", "--", "echo", "hi").stdout.strip(), "hi")
        self.mgpu("pull", "s", str(out), str(self.tmp / "got"))
        self.assertEqual((self.tmp / "got/sub/a").read_text(), "x\n")
        self.mgpu("kill", "s")

    def test_kill_stops_the_process_group(self):
        self.mgpu("up", "s", "T4")
        self.mgpu("start", "s", "--", "bash", "-c", "sleep 300 & sleep 300; wait")
        time.sleep(1)
        r = self.mgpu("kill", "s")
        self.assertIn("stopped after SIGTERM", r.stdout)
        self.mgpu("start", "s", "--", "true")

    def test_down_on_a_gone_session_is_not_an_error(self):
        self.mgpu("up", "s", "T4")
        self.mgpu("down", "s")
        r = self.mgpu("down", "s")
        self.assertIn("not running", r.stdout)

    def test_secrets_refuse_unknown_names_and_missing_files(self):
        self.mgpu("up", "s", "T4")
        self.assertIn("unknown secret", self.mgpu("secrets", "s", "aws", ok=False).stderr)
        self.assertIn("not found", self.mgpu("secrets", "s", "kaggle", ok=False).stderr)

    def test_setup_ships_envsetup_and_reports_the_modal_platform(self):
        self.mgpu("up", "s", "cpu")
        r = self.mgpu("setup", "s")
        self.assertIn("platform modal", r.stdout)
        self.assertTrue((Path(self.root()) / ".mgpu/env.json").exists())


class MgpuBudgetTest(MgpuBase):
    """Budget: credit 1.00 + limit 0.00, no reserve; metered 0.50 → 0.50 left.
    Budget rates: RTX-PRO-6000 3.03 + 4 cores × 0.0473 + 64 GiB × 0.008 = 3.731/h;
    T4 0.59 + 0.701 = 1.291/h, so 10 minutes of T4 costs 0.215."""

    def setUp(self):
        super().setUp()
        cfg = self.tmp / "home/.config/mgpu/budget.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"monthly_credit": 1.0, "monthly_limit": 0.0, "reserve": 0.0}))
        self.env["FAKE_MODAL_METERED"] = "0.50"

    def test_session_whose_worst_case_exceeds_the_budget_is_refused_before_creation(self):
        r = self.mgpu("up", "s", "G4", "--max-life", "1h", ok=False)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("$0.50 left", r.stderr)
        self.assertIn("worst case $3.73", r.stderr)
        self.assertIn("--max-life 0.1h fits", r.stderr)
        self.assertFalse((self.fake / "calls.log").exists())

    def test_live_sessions_hold_their_worst_case(self):
        self.assertIn("fits", self.mgpu("up", "a", "T4", "--max-life", "10m").stdout)
        self.mgpu("up", "b", "T4", "--max-life", "10m")       # 0.50 - 0.215 left: fits
        r = self.mgpu("up", "c", "T4", "--max-life", "10m", ok=False)  # 0.07 left
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("budget: $0.07 left", self.mgpu("ls").stdout)
        # `a` ran for a second: once down it holds what it used, not its worst case
        self.mgpu("down", "a")
        self.mgpu("up", "c", "T4", "--max-life", "10m")

    def test_recently_ended_sessions_count_until_metering_catches_up(self):
        now = time.time()
        ledger = self.tmp / "home/.cache/mgpu/ledger.jsonl"
        ledger.parent.mkdir(parents=True)
        runs = [  # sid, started, ended (None: never seen by `down`), brate
            ("sb-recent", now - 1800, now - 60, 0.6),     # 0.29: may not be metered yet
            ("sb-old", now - 5 * 3600, now - 4 * 3600, 9.0),  # metered by now: ignored
            ("sb-lost", now - 600, None, 0.9)]            # no `down`: counted to its deadline
        with open(ledger, "w") as f:
            for sid, started, ended, brate in runs:
                f.write(json.dumps({"sid": sid, "session": sid, "started": started,
                                    "deadline": started + 1200, "brate": brate}) + "\n")
                if ended:
                    f.write(json.dumps({"sid": sid, "ended": ended}) + "\n")
        # 0.29 + 0.9 * (10 min so far, deadline in 10 more) = 0.29 + 0.15 → 0.06 left
        r = self.mgpu("up", "s", "T4", "--max-life", "10m", ok=False)
        self.assertIn("recently ended $0.44", r.stderr)

    def test_recently_ended_hold_drops_what_the_hourly_report_already_bills(self):
        now = time.time()
        hour = now // 3600 * 3600
        ledger = self.tmp / "home/.cache/mgpu/ledger.jsonl"
        ledger.parent.mkdir(parents=True)
        with open(ledger, "w") as f:  # worst case 0.6 * 29 min = 0.29
            f.write(json.dumps({"sid": "sb-r", "session": "r", "started": now - 1800,
                                "deadline": now + 3600, "brate": 0.6, "app": "mgpu"}) + "\n")
            f.write(json.dumps({"sid": "sb-r", "ended": now - 60}) + "\n")
        window = (now - 1800) // 3600 * 3600
        cases = [  # report rows, expected hold
            ([["mgpu", window, 0.25]], "0.04"),            # billed: only the excess over it is held
            ([["mgpu", window - 3600, 0.25]], "0.29"),     # before the window: not this session
            ([["other-app", window, 0.25]], "0.29"),       # another app's spend
            ([["mgpu", window, 0.25], ["x", hour, 0.60]], "0.29"),  # report 0.85 runs 0.35 ahead of metered 0.50
            ("none", "0.29")]                              # no report: hold it all
        for rows, held in cases:
            report = rows if rows == "none" else json.dumps(rows)
            r = self.mgpu("ls", env={"FAKE_MODAL_REPORT": report})
            self.assertIn(f"recently ended ${held}", r.stdout, rows)

    def test_unreadable_spend_refuses_and_override_is_explicit(self):
        r = self.mgpu("up", "s", "T4", "--max-life", "10m", ok=False,
                      env={"FAKE_MODAL_METERED": "none"})
        self.assertIn("can't be checked", r.stderr)
        r = self.mgpu("up", "s", "G4", "--max-life", "1h", "--no-budget-check")
        self.assertIn("budget check skipped", r.stderr)

    def test_no_budget_file_warns_and_proceeds(self):
        (self.tmp / "home/.config/mgpu/budget.json").unlink()
        r = self.mgpu("up", "s", "G4")
        self.assertIn("no budget configured", r.stderr)


class StatsTest(MgpuBase):
    """`mgpu stats` reads a fake cgroup (MGPU_CGROUP) and a fake nvidia-smi."""

    def setUp(self):
        super().setUp()
        cg, bin_ = self.tmp / "cgroup", self.tmp / "bin"
        cg.mkdir()
        bin_.mkdir()
        gib = 1024 ** 3
        (cg / "cpu.stat").write_text("usage_usec 1000000\nnr_periods 10\nnr_throttled 0\n")
        (cg / "cpu.max").write_text("max 100000\n")
        (cg / "memory.current").write_text(f"{12 * gib}\n")
        (cg / "memory.peak").write_text(f"{40 * gib}\n")
        (cg / "memory.max").write_text("max\n")
        (cg / "memory.stat").write_text(f"anon {10 * gib}\nfile {2 * gib}\n")
        (cg / "cpu.pressure").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        smi = bin_ / "nvidia-smi"
        smi.write_text("#!/bin/sh\necho \"${FAKE_GPU_UTIL:-95}, 30000, 97887\"\n")
        smi.chmod(0o755)
        self.env.update(MGPU_CGROUP=str(cg), PATH=f"{bin_}:{os.environ['PATH']}")

    def test_up_without_a_reservation_warns_and_tags_record_requests(self):
        r = self.mgpu("up", "s", "G4")
        self.assertIn("no --cpu/--memory", r.stderr)
        self.mgpu("up", "t", "G4", "--cpu", "6", "--memory", "48")
        tags = next(m["tags"] for m in self.metas() if m["session"] == "t")
        self.assertEqual((tags["cpu"], tags["memory"]), ("6", "48"))
        self.assertNotIn("no --cpu/--memory", self.mgpu("up", "u", "cpu").stderr)

    def test_stats_reports_use_and_recommends_a_reservation(self):
        self.mgpu("up", "s", "G4", "--cpu", "4", "--memory", "16")
        d = json.loads(self.mgpu("stats", "s", "--sample", "1", "--json").stdout)
        self.assertEqual(d["requested"], {"cpu": 4.0, "memory": 16.0})
        self.assertEqual(d["gpu_util_avg"], 95)
        # steady working set is anon (10 GiB), not the 40 GiB lifetime peak
        self.assertEqual(d["recommended"], {"cpu": 1, "memory": 14})
        self.assertTrue(any("GPU busy" in l for l in d["advice"]))
        self.assertTrue(any("lifetime peak 40 GiB" in l for l in d["advice"]))
        out = self.mgpu("stats", "s", "--sample", "1").stdout
        self.assertIn("reserved: 4 cores, 16 GiB", out)
        self.assertIn("--cpu 1 --memory 14", out)

    def test_stats_on_a_gone_session_exits_3(self):
        self.mgpu("up", "s", "T4")
        sys.path.insert(0, str(HERE))
        import fake_modal
        fake_modal.lose(self.fake, "s")
        self.assertEqual(self.mgpu("stats", "s", "--sample", "1", ok=False).returncode, 3)

    def test_a_preempted_session_says_so(self):
        self.mgpu("up", "s", "T4")
        sys.path.insert(0, str(HERE))
        import fake_modal
        fake_modal.lose(self.fake, "s")
        line = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(time.time() + 5))
        logs = f"2020-01-01 00:00:00+00:00 Container terminated due to preemption.\n" \
               f"{line} Container terminated due to preemption.\n"
        r = self.mgpu("stats", "s", "--sample", "1", ok=False, env={"FAKE_MODAL_END": json.dumps([137, logs])})
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"session 's' is gone (preempted by Modal, exit 137: {line} Container", r.stderr)

    def test_a_session_ended_without_preemption_says_so(self):
        self.mgpu("up", "s", "T4")
        sys.path.insert(0, str(HERE))
        import fake_modal
        fake_modal.lose(self.fake, "s")
        logs = "2020-01-01 00:00:00+00:00 Container terminated due to preemption.\n"
        r = self.mgpu("stats", "s", "--sample", "1", ok=False, env={"FAKE_MODAL_END": json.dumps([137, logs])})
        self.assertIn("sandbox terminated, exit 137; `modal app logs mgpu` shows no preemption", r.stderr)


def load_mgpu():
    from importlib.machinery import SourceFileLoader
    import importlib.util
    spec = importlib.util.spec_from_loader("mgpu_mod", SourceFileLoader("mgpu_mod", str(MGPU)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SizeAdviceTest(unittest.TestCase):
    """The verdict and reservation `stats` derives from one sample."""

    @classmethod
    def setUpClass(cls):
        cls.m = load_mgpu()

    def advise(self, req_cpu=None, **d):
        base = {"cores_avg": 3.0, "cores_p90": 3.5, "anon_max": 20 * 1024 ** 3,
                "mem_peak": 22 * 1024 ** 3, "gpu_util_avg": 60}
        return self.m.size_advice({**base, **d}, req_cpu, None, 3.03)

    def test_throttled_job_is_cpu_bound_and_gets_more_cores(self):
        rec, lines = self.advise(req_cpu=4, throttled_frac=0.3)
        self.assertIn("CPU-bound", lines[0])
        self.assertGreaterEqual(rec["cpu"], 8)

    def test_cpu_pressure_alone_also_means_cpu_bound(self):
        rec, lines = self.advise(cpu_psi={"avg60": 25.0})
        self.assertIn("CPU-bound", lines[0])

    def test_bursting_above_the_reservation_is_flagged(self):
        rec, lines = self.advise()
        self.assertIn("best-effort", lines[0])
        self.assertEqual(rec["cpu"], 4)

    def test_low_gpu_with_enough_host_points_at_the_pipeline(self):
        rec, lines = self.advise(req_cpu=8)
        self.assertIn("input pipeline", lines[0])
        self.assertEqual(rec, {"cpu": 4, "memory": 25})

    def test_memory_pressure_raises_memory(self):
        rec, lines = self.advise(req_cpu=8, mem_psi={"avg60": 30.0})
        self.assertTrue(any("memory pressure" in l for l in lines))
        self.assertEqual(rec["memory"], 34)

    def test_reservation_cost_is_reported_against_the_gpu_price(self):
        _, lines = self.advise(gpu_util_avg=95)
        self.assertIn("--cpu 4 --memory 25 ($0.39/h, 13% of the GPU price)", lines[-1])


if __name__ == "__main__":
    unittest.main()
