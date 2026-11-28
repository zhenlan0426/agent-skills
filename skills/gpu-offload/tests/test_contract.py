"""The helper contract (references/helper-contract.md), checked on every helper.

    python3 -m pytest ~/agent-skills/skills/gpu-offload/tests/test_contract.py -q

Each test runs once per helper, against that helper's fake backend: cgpu with
tests/fake_colab.py, mgpu with tests/fake_modal.py. A change to either script
that breaks a contract item fails here. Provider-specific failure paths stay in
test_cgpu.py and test_mgpu.py.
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
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(HERE))
import fake_modal  # noqa: E402

TOKEN_A = "0123456789abcdef0123456789abcdef"
TOKEN_B = "fedcba9876543210fedcba9876543210"


class Contract:
    """Mixin: every test here must pass for each provider subclass."""
    script = None

    # ----------------------------------------------------------- harness

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix=f"contract-{self.script}-"))
        self.home = self.tmp / "home"
        (self.home / ".kaggle").mkdir(parents=True)
        self.secret = "kaggle-secret-" + os.urandom(6).hex()
        (self.home / ".kaggle/kaggle.json").write_text(
            json.dumps({"username": "u", "key": self.secret}))
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        nvidia = bin_ / "nvidia-smi"
        nvidia.write_text("#!/bin/sh\necho 'Tesla T4, 15360'\n")
        nvidia.chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.home),
                    "PATH": f"{bin_}:{os.environ['PATH']}", **self.provider_env(bin_)}
        self.addCleanup(self.reap)

    def reap(self):
        out = subprocess.run(["pgrep", "-f", str(self.tmp)], capture_output=True,
                             text=True).stdout.split()
        for pid in out:
            try:
                os.killpg(int(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_(self, *args, ok=True, env=None, timeout=120):
        r = subprocess.run([sys.executable, str(SCRIPTS / self.script), *args],
                           capture_output=True, text=True, env={**self.env, **(env or {})},
                           cwd=self.tmp, timeout=timeout)
        if ok is not None:
            self.assertEqual(r.returncode == 0, ok, f"{args}: {r.stdout}{r.stderr}")
        return r

    def up(self, session="s"):
        self.run_("up", session, "T4")
        info = json.loads(self.run_("info", session, "--json").stdout)
        self.root = info["remote_root"]
        return info

    def remote(self, rel):
        return f"{self.root}/{rel}"

    def sh_out(self, *argv):
        return self.run_("sh", "s", "--", *argv).stdout

    def wait_for(self, cond, secs=20):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return
            time.sleep(0.3)
        self.fail("condition not met")

    # ------------------------------------------------------------- up / ls / info / down

    def test_up_ls_info_down(self):
        info = self.up()
        self.assertEqual(set(info) >= {"provider", "session", "gpu", "hardware", "remote_root",
                                       "state", "cost"}, True, info)
        self.assertEqual((info["provider"], info["session"], info["state"]),
                         (self.provider, "s", "running"))
        self.assertTrue(info["remote_root"].startswith("/"), info)
        self.assertEqual(set(info["cost"]), {"amount", "unit", "scope"})
        self.assertIn(info["cost"]["scope"], ("session", "account-balance"))
        self.assertIn("[s] ", self.run_("ls").stdout)
        self.run_("down", "s")
        self.assertNotIn("[s] ", self.run_("ls").stdout)
        r = self.run_("info", "s", "--json", ok=False)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(json.loads(r.stdout)["state"], "gone")

    def test_up_refuses_a_live_session_name(self):
        self.up()
        r = self.run_("up", "s", "T4", ok=False)
        self.assertIn("already exists", r.stderr)
        self.assertEqual(self.allocations(), 1)

    def test_up_without_capacity_exits_75_and_allocates_nothing(self):
        r = self.run_("up", "s", "T4", "--retry-for", "2s", "--retry-every", "1s",
                      ok=False, env=self.no_capacity_env())
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertNotIn("[s] ", self.run_("ls").stdout)

    # ------------------------------------------------------------- push / sh / secrets

    def test_push_dir_respects_exclusions_and_file_lands_whole(self):
        self.up()
        proj = self.tmp / "proj"
        (proj / "sub").mkdir(parents=True)
        (proj / "sub/a.txt").write_text("A")
        (proj / ".env").write_text("SECRET=1")
        (proj / "kaggle.json").write_text("{}")
        self.run_("push", "s", str(proj), self.remote("proj"))
        self.assertEqual(self.sh_out("cat", self.remote("proj/sub/a.txt")).strip(), "A")
        r = self.run_("sh", "s", "--", "ls", "-a", self.remote("proj"))
        self.assertNotIn(".env", r.stdout)
        self.assertNotIn("kaggle.json", r.stdout)
        f = self.tmp / "data.bin"
        f.write_bytes(os.urandom(100_000))
        self.run_("push", "s", str(f), self.remote("proj/data.bin"))
        size = self.sh_out("python3", "-c", "import os,sys;print(os.path.getsize(sys.argv[1]))",
                           self.remote("proj/data.bin"))
        self.assertEqual(int(size), 100_000)

    def test_sh_takes_argv_not_a_shell_string_and_returns_exit_code(self):
        self.up()
        self.assertEqual(self.sh_out("echo", "$HOME", "a;b").strip(), "$HOME a;b")
        r = self.run_("sh", "s", "--", "bash", "-c", "exit 7", ok=False)
        self.assertEqual(r.returncode, 7)

    def test_secrets_are_files_with_mode_600_and_never_in_argv(self):
        self.up()
        self.run_("secrets", "s", "kaggle")
        path = self.kaggle_secret_path()
        self.assertEqual(self.sh_out("stat", "-c", "%a", path).strip(), "600")
        self.assertIn(self.secret, self.sh_out("cat", path))
        self.assertNotIn(self.secret, self.calls_text())

    # ------------------------------------------------------------- jobs

    def test_wait_reports_finished_and_returns_the_job_exit_code(self):
        self.up()
        self.run_("start", "s", "--", "bash", "-c", "echo hello; exit 5")
        r = self.run_("wait", "s", "--poll", "1", ok=False)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("FINISHED exit=5", r.stdout + r.stderr)
        self.assertIn("hello", r.stdout)

    def test_wait_timeout_is_124_and_the_job_keeps_running(self):
        self.up()
        self.run_("start", "s", "--", "sleep", "30")
        r = self.run_("wait", "s", "--poll", "1", "--timeout", "1", ok=False)
        self.assertEqual(r.returncode, 124, r.stdout + r.stderr)
        self.assertNotIn("FINISHED exit=", r.stdout + r.stderr)
        self.assertIn("running", self.run_("logs", "s").stderr)
        self.run_("kill", "s")

    def test_one_job_per_session(self):
        self.up()
        self.run_("start", "s", "--", "sleep", "30")
        r = self.run_("start", "s", "--", "true", ok=False)
        self.assertIn("still running", r.stderr)
        self.run_("kill", "s")
        self.run_("start", "s", "--", "true")

    def test_start_takes_argv_and_cwd(self):
        self.up()
        self.run_("sh", "s", "--", "mkdir", "-p", self.remote("w"))
        self.run_("start", "s", "--cwd", self.remote("w"), "--", "bash", "-c",
                  'printf "%s|" "$@"; pwd', "_", "a b", "$X")
        self.run_("wait", "s", "--poll", "1")
        out = self.run_("logs", "s").stdout
        self.assertIn("a b|$X|", out)
        self.assertIn("/w", out)

    def test_start_launch_failure_is_reported(self):
        self.up()
        r = self.run_("start", "s", "--", "no-such-program-xyz", ok=False)
        self.assertEqual(r.returncode, 127, r.stdout + r.stderr)
        self.assertIn("could not launch", r.stderr)

    def test_logs_n_tails_the_job_log(self):
        self.up()
        self.run_("start", "s", "--", "bash", "-c", "for i in $(seq 1 50); do echo line$i; done")
        self.run_("wait", "s", "--poll", "1")
        out = self.run_("logs", "s", "-n", "3").stdout.split()
        self.assertEqual(out, ["line48", "line49", "line50"])

    def test_single_file_pull_works_while_the_job_runs(self):
        self.up()
        ck = self.remote("ck.txt")
        self.run_("start", "s", "--", "bash", "-c", 'echo step1 > "$1"; sleep 30', "_", ck)
        self.wait_for(lambda: self.run_("pull", "s", ck, str(self.tmp / "out") + "/",
                                        ok=None).returncode == 0)
        self.assertEqual((self.tmp / "out/ck.txt").read_text(), "step1\n")
        self.run_("kill", "s")

    def test_failed_pull_keeps_the_previous_local_copy(self):
        self.up()
        ck = self.remote("ck.bin")
        self.run_("sh", "s", "--", "python3", "-c",
                  "import sys;open(sys.argv[1],'wb').write(b'v1'*1000)", ck)
        dest = self.tmp / "ck.bin"
        self.run_("pull", "s", ck, str(dest))
        self.run_("sh", "s", "--", "python3", "-c",
                  "import sys;open(sys.argv[1],'wb').write(b'v2'*1000)", ck)
        self.run_("pull", "s", ck, str(dest), ok=False, env=self.download_fail_env())
        self.assertEqual(dest.read_bytes(), b"v1" * 1000)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if "ck.bin" in p.name),
                         ["ck.bin"])

    def test_lost_session_wait_says_gone_and_exits_3(self):
        self.up()
        self.run_("start", "s", "--", "sleep", "30")
        self.lose("s")
        r = self.run_("wait", "s", "--poll", "1", ok=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("session 's' is gone", r.stderr)

    # ------------------------------------------------------------- ownership

    def test_claim_is_exclusive_and_release_needs_the_token(self):
        self.up()
        self.run_("claim", "s", TOKEN_A)
        self.run_("claim", "s", TOKEN_B, ok=False)
        self.run_("release", "s", TOKEN_B, ok=False)
        self.run_("release", "s", TOKEN_A)
        self.run_("claim", "s", TOKEN_B)

    def test_claim_refused_while_a_job_runs(self):
        self.up()
        self.run_("start", "s", "--", "sleep", "30")
        r = self.run_("claim", "s", TOKEN_A, ok=False)
        self.assertIn("ownership", r.stderr)
        self.run_("kill", "s")


class CgpuContract(Contract, unittest.TestCase):
    script, provider = "cgpu", "colab"

    def provider_env(self, bin_):
        self.fake = self.tmp / "fake"
        (self.fake / "vms").mkdir(parents=True)
        (bin_ / "colab").symlink_to(HERE / "fake_colab.py")
        return {"FAKE_COLAB": str(self.fake), "CGPU_START_WAIT": "4"}

    def allocations(self):
        return len((self.fake / "allocations.log").read_text().splitlines())

    def no_capacity_env(self):
        return {"FAKE_COLAB_NO_CAPACITY": "99"}

    def download_fail_env(self):
        return {"FAKE_COLAB_DOWNLOAD_FAIL": "1"}

    def kaggle_secret_path(self):
        return "/root/.kaggle/kaggle.json"  # the fake maps it into the VM

    def lose(self, session):
        vm = json.loads((self.fake / "sessions.json").read_text())[session]
        shutil.rmtree(self.fake / "vms" / vm)

    def calls_text(self):
        return (self.fake / "calls.log").read_text()


class MgpuContract(Contract, unittest.TestCase):
    script, provider = "mgpu", "modal"

    def provider_env(self, bin_):
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        return {"MGPU_BACKEND": str(HERE / "fake_modal.py"), "FAKE_MODAL": str(self.fake),
                "MGPU_START_WAIT": "4", "MGPU_RETRY_BASE": "0", "MGPU_UP_WAIT": "1"}

    def allocations(self):
        return len((self.fake / "allocations.log").read_text().splitlines())

    def no_capacity_env(self):
        return {"FAKE_MODAL_NO_CAPACITY": "1"}

    def download_fail_env(self):
        return {"FAKE_MODAL_GET_FAIL": "99"}

    def kaggle_secret_path(self):
        (home,) = self.fake.glob("sbs/*/home")  # the sandbox's $HOME
        return str(home / ".kaggle/kaggle.json")

    def lose(self, session):
        fake_modal.lose(self.fake, session)

    def calls_text(self):
        return (self.fake / "calls.log").read_text()


if __name__ == "__main__":
    unittest.main()
