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


if __name__ == "__main__":
    unittest.main()
