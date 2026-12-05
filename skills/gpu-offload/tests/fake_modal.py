"""A stand-in for mgpu's Modal backend (scripts/mgpu, class ModalBackend).

mgpu loads it when MGPU_BACKEND points here. State lives in $FAKE_MODAL: each
sandbox is sbs/<id>/ with meta.json and three directories standing in for the
container's /workspace, /root and /tmp. Their host paths are what `paths()`
returns, so mgpu builds every remote path from them and nothing is rewritten.
Commands run on the host with HOME set to the sandbox's home.

Failure injection (environment variables, each a count of calls to fail):
  FAKE_MODAL_NO_CAPACITY=1     the container is never scheduled
  FAKE_MODAL_EXEC_TRANSPORT=N  the first N exec calls raise a transport error
  FAKE_MODAL_GET_FAIL=N        the first N downloads write half the file, then fail
  FAKE_MODAL_PUT_FAIL=N        the first N uploads write half the file, then fail
  FAKE_MODAL_SET_TAGS_FAIL=N   the first N tag updates raise InvalidError
  FAKE_MODAL_END=[rc, logs]    what end_reason reports for an ended sandbox
Every call is appended to $FAKE_MODAL/calls.log (argv only, never file bodies).
"""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(os.environ.get("FAKE_MODAL", "/nonexistent"))


class InvalidError(Exception):
    """Stand-in for modal.exception.InvalidError."""


def check_tags(tags):
    if len(tags) > 10:
        raise InvalidError("sandboxes have a limit of 10 tags")


def take(name):
    """True while the injected failure counter $FAKE_MODAL_<name> is positive."""
    total = os.environ.get(f"FAKE_MODAL_{name}")
    if not total:
        return False
    left = ROOT / f"{name}-left"
    if not left.exists():
        left.write_text(total)
    n = int(left.read_text())
    left.write_text(str(max(n - 1, 0)))
    return n > 0


class Backend:
    def __init__(self, Gone, Transport, Missing):
        self.Gone, self.Transport, self.Missing = Gone, Transport, Missing
        (ROOT / "sbs").mkdir(parents=True, exist_ok=True)

    def log(self, *call):
        with open(ROOT / "calls.log", "a") as f:
            f.write(json.dumps([str(c) for c in call]) + "\n")

    def _dir(self, h):
        return ROOT / "sbs" / h

    def _meta(self, h):
        p = self._dir(h) / "meta.json"
        return json.loads(p.read_text()) if p.exists() else None

    def _put_meta(self, h, meta):
        (self._dir(h) / "meta.json").write_text(json.dumps(meta))

    def _alive(self, h):
        meta = self._meta(h)
        if meta is None or meta["state"] != "running":
            raise self.Gone(f"Sandbox {h} not found")
        return meta

    def paths(self, h):
        d = self._dir(h)
        return {"root": str(d / "workspace"), "home": str(d / "home"), "tmp": str(d / "tmp")}

    def create(self, session, gpu, *, cpu, memory, max_life, volume, image, tags):
        self.log("create", session, gpu, cpu, memory, max_life, volume, image)
        check_tags(tags)
        h = "sb-" + uuid.uuid4().hex[:10]
        for sub in ("workspace", "home", "tmp"):
            (self._dir(h) / sub).mkdir(parents=True)
        state = "pending" if take("NO_CAPACITY") else "running"
        self._put_meta(h, {"session": session, "tags": tags, "state": state, "gpu": gpu})
        with open(ROOT / "allocations.log", "a") as f:
            f.write(f"{session} {h} {state}\n")
        return h

    def ready(self, h, timeout):
        end = time.monotonic() + timeout
        while True:
            meta = self._meta(h)
            if meta is None or meta["state"] == "terminated":
                raise self.Gone(f"Sandbox {h} not found")
            if meta["state"] == "running":
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.1)

    def find(self, session):
        for d in sorted((ROOT / "sbs").iterdir()):
            meta = self._meta(d.name)
            if meta and meta["session"] == session and meta["state"] in ("running", "pending"):
                return d.name
        return None

    def list(self):
        return [(m["session"], d.name, m["tags"]) for d in sorted((ROOT / "sbs").iterdir())
                if (m := self._meta(d.name)) and m["state"] == "running"]

    def tags(self, h):
        return self._alive(h)["tags"]

    def set_tags(self, h, tags):
        meta = self._alive(h)
        check_tags(tags)
        if take("SET_TAGS_FAIL"):
            raise InvalidError("tag update rejected (injected)")
        meta["tags"] = tags
        self._put_meta(h, meta)

    def sid(self, h):
        return h

    def exec(self, h, argv, timeout=None, stream=False):
        self.log("exec", h, *argv)
        self._alive(h)
        if take("EXEC_TRANSPORT"):
            raise self.Transport("ConnectionError: stream reset (injected)")
        p = self.paths(h)
        env = {**os.environ, "HOME": p["home"], "MODAL_TASK_ID": "ta-fake"}
        proc = subprocess.Popen(argv, cwd=p["root"], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        chunks = []
        try:
            for line in proc.stdout:
                chunks.append(line)
                if stream:
                    sys.stdout.write(line)
                    sys.stdout.flush()
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = 137
        return rc, "".join(chunks)

    def put(self, h, local, remote):
        self.log("put", h, remote)
        self._alive(h)
        data = Path(local).read_bytes()
        Path(remote).parent.mkdir(parents=True, exist_ok=True)
        if take("PUT_FAIL"):
            Path(remote).write_bytes(data[: len(data) // 2])
            raise self.Transport("ConnectionError: upload reset (injected)")
        Path(remote).write_bytes(data)

    def get(self, h, remote, local):
        self.log("get", h, remote)
        self._alive(h)
        src = Path(remote)
        if not src.exists():
            raise self.Missing(f"{remote} not found")
        data = src.read_bytes()
        if take("GET_FAIL"):
            Path(local).write_bytes(data[: len(data) // 2])
            raise self.Transport("ConnectionError: download reset (injected)")
        Path(local).write_bytes(data)

    def terminate(self, h):
        self.log("terminate", h)
        meta = self._meta(h)
        if meta is None:
            raise self.Gone(f"Sandbox {h} not found")
        meta["state"] = "terminated"
        self._put_meta(h, meta)

    def spend(self):
        """$FAKE_MODAL_METERED sets this cycle's metered USD; "none" = unavailable."""
        metered = os.environ.get("FAKE_MODAL_METERED", "1.25")
        if metered == "none":
            return None
        return {"start": "2026-11-01", "end": "2026-12-01", "metered": float(metered),
                "billed": 0.0, "credits": -float(metered), "start_ts": 0.0}

    def report(self, since, resolution="h"):
        """$FAKE_MODAL_REPORT: JSON [[app, hour start epoch, USD], ...]; "none" = unavailable.
        Daily resolution returns the same rows (only their sum is used)."""
        rows = os.environ.get("FAKE_MODAL_REPORT", "[]")
        if rows == "none":
            return None
        return [tuple(r) for r in json.loads(rows) if r[1] >= since]


    def end_reason(self, sid, since):
        """$FAKE_MODAL_END: JSON [exit code, app log text]; unset = [None, None]."""
        return tuple(json.loads(os.environ.get("FAKE_MODAL_END", "[null, null]")))


def lose(root, session):
    """Test helper: the sandbox vanishes (preempted or timed out)."""
    for d in (Path(root) / "sbs").iterdir():
        p = d / "meta.json"
        meta = json.loads(p.read_text())
        if meta["session"] == session and meta["state"] == "running":
            meta["state"] = "terminated"
            p.write_text(json.dumps(meta))
            return
    raise KeyError(session)
