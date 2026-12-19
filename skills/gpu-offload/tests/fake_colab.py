#!/usr/bin/env python3
"""A stand-in for colab-cli 0.7.4, faithful where cgpu depends on it.

State lives in $FAKE_COLAB. Each VM is a directory whose `fs/` is the VM's `/`
(cgpu's known '/content', secret-destination and '/tmp/cgpu-*' paths are
rewritten into it).
The kernel is FIFO: `exec` hands its cell to a detached worker that waits on
the VM's kernel lock, so a queued cell still runs after its client is killed,
as on the real service. Messages copy 0.7.4's wording, which cgpu matches on.
Every invocation is appended to $FAKE_COLAB/calls.log.
"""
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(os.environ["FAKE_COLAB"])
MAP = ROOT / "sessions.json"  # local name -> VM id, as colab-cli keeps it


def refuse_capacity():
    """Refuse the first $FAKE_COLAB_NO_CAPACITY `new` calls with 0.7.4's 503 error
    (or $FAKE_COLAB_NO_CAPACITY_REASON if set, e.g. 'Bad Gateway')."""
    left = ROOT / "no-capacity-left"
    if not left.exists():
        left.write_text(os.environ.get("FAKE_COLAB_NO_CAPACITY", "0"))
    n = int(left.read_text())
    left.write_text(str(max(n - 1, 0)))
    return n > 0


def lose_exec():
    """Drop the first $FAKE_COLAB_EXEC_LOST `exec` connections as 0.7.4 does; with
    $FAKE_COLAB_EXEC_LOST_HANG the client then hangs instead of exiting, as seen live."""
    left = ROOT / "exec-lost-left"
    if not left.exists():
        left.write_text(os.environ.get("FAKE_COLAB_EXEC_LOST", "0"))
    n = int(left.read_text())
    left.write_text(str(max(n - 1, 0)))
    if n <= 0:
        return
    print("RuntimeError: Connection was lost.", flush=True)
    if os.environ.get("FAKE_COLAB_EXEC_LOST_HANG"):
        time.sleep(3600)
    sys.exit(1)


def names():
    return json.loads(MAP.read_text()) if MAP.exists() else {}


def vm_dir(session):
    vm = names().get(session)
    if vm is None or not (ROOT / "vms" / vm).exists():
        print(f"[colab] Session '{session}' not found.")
        sys.exit(1)
    return ROOT / "vms" / vm


def remote(vm, path):
    return vm / "fs" / path.strip("/")


def rewrite(vm, code):
    # Rewrite cgpu's known remote roots only. A command may intentionally use
    # a Python interpreter under /root, which belongs to the test host.
    roots = ("/content", "/root/.kaggle", "/root/.cache/huggingface", "/tmp/cgpu-")
    for old in roots:
        for quote in ("'", '"'):
            code = code.replace(quote + old, quote + str(vm / "fs") + old)
    return code


def opt(args, flag, default=None):
    return args[args.index(flag) + 1] if flag in args else default


def positional(args):
    out, skip = [], False
    for x in args:
        if skip:
            skip = False
        elif x in ("-s", "--gpu", "--timeout", "-f"):
            skip = True
        elif not x.startswith("-"):
            out.append(x)
    return out


def main():
    args = [x for x in sys.argv[1:] if not x.startswith("--auth=")]
    with open(ROOT / "calls.log", "a") as f:
        f.write(json.dumps(args) + "\n")
    cmd, rest = args[0], args[1:]
    if os.environ.get("FAKE_COLAB_CHECK_SHIM"):
        import sitecustomize
        with open(ROOT / "shim.log", "a") as f:
            f.write(json.dumps([cmd, sitecustomize.__file__, os.environ["PYTHONPATH"],
                                socket.getaddrinfo.__module__]) + "\n")
    s = opt(rest, "-s")
    if cmd == "version":
        print("Version: 0.7.4")
    elif cmd == "new" and refuse_capacity():
        print(f"[colab] Creating session '{s}'...")
        if os.environ.get("FAKE_COLAB_ORPHAN_ON_REFUSE"):
            vm = uuid.uuid4().hex[:8]
            for top in ("content", "tmp", "root"):
                (ROOT / "vms" / vm / "fs" / top).mkdir(parents=True)
            with open(ROOT / "allocations.log", "a") as f:
                f.write(f"? {vm}\n")
        reason = os.environ.get("FAKE_COLAB_NO_CAPACITY_REASON", "Service Unavailable")
        print(f"ColabRequestError: Failed to issue request POST https://colab.research.google.com"
              f"/tun/m/assign?variant=GPU&accelerator=G4: {reason}", file=sys.stderr)
        sys.exit(1)
    elif cmd == "new":
        vm = uuid.uuid4().hex[:8]
        for top in ("content", "tmp", "root"):
            (ROOT / "vms" / vm / "fs" / top).mkdir(parents=True)
        m = names()
        m[s] = vm  # 0.7.4 overwrites an existing name's mapping
        MAP.write_text(json.dumps(m))
        with open(ROOT / "allocations.log", "a") as f:
            f.write(f"{s} {vm}\n")
        print(f"[colab] Creating session '{s}'...")
    elif cmd == "sessions":
        once = ROOT / "dns-failure"
        if os.environ.get("FAKE_COLAB_DNS_ONCE") and not once.exists():
            once.touch()
            print("Temporary failure in name resolution", file=sys.stderr)
            sys.exit(1)
        m = {k: v for k, v in names().items() if (ROOT / "vms" / v).exists()}
        MAP.write_text(json.dumps(m))  # prune, like sync_sessions
        by_vm = {v: k for k, v in m.items()}
        for vm in sorted(p.name for p in (ROOT / "vms").glob("*")):
            print(f"[{by_vm.get(vm, '?')}] ep-{vm} | Hardware: GPU T4 | "
                  "Shape: Standard | Variant: GPU")
    elif cmd == "stop":
        shutil.rmtree(vm_dir(s))
        m = names()
        m.pop(s, None)
        MAP.write_text(json.dumps(m))
    elif cmd == "usage":
        print("Current balance: 100.0 compute units")
    elif cmd == "upload":
        vm = vm_dir(s)
        src, dst = positional(rest)
        target = remote(vm, dst)
        if not target.parent.is_dir():
            print(f"[colab] Upload failed: 404 no such directory: {dst}")
            sys.exit(1)
        envsetup = os.environ.get("FAKE_COLAB_ENVSETUP")
        if dst == "/tmp/cgpu-envsetup" and envsetup:
            shutil.copyfile(envsetup, target)
        else:
            shutil.copyfile(src, target)
        print(f"[colab] Uploaded '{src}' to '{dst}'")
    elif cmd == "download":
        vm = vm_dir(s)
        src, dst = positional(rest)
        path = remote(vm, src)
        try:
            if not path.exists():
                raise FileNotFoundError(f"File or directory not found: {src}")
            if path.is_dir():
                raise IsADirectoryError(f"Cannot download a directory: {src}")
            data = path.read_bytes()
            stall = os.environ.get("FAKE_COLAB_STALL_DOWNLOAD")
            once = ROOT / "stalled-download"
            if stall == "always" or (stall == "once" and not once.exists()):
                once.write_text(str(os.getpid()))
                Path(dst).write_bytes(data[:len(data) // 2])
                time.sleep(3600)
            if os.environ.get("FAKE_COLAB_SLOW_DOWNLOAD"):
                with open(dst, "wb") as f:
                    for start in range(0, len(data), 100):
                        f.write(data[start:start + 100])
                        f.flush()
                        time.sleep(0.05)
            if os.environ.get("FAKE_COLAB_DOWNLOAD_FAIL"):
                with open(dst, "wb") as f:
                    f.write(data[: len(data) // 2])
                raise ConnectionError("connection reset mid-transfer")
            with open(dst, "wb") as f:
                f.write(data)
        except Exception as e:
            print(f"[colab] Download failed: {e}")
            sys.exit(1)
        print(f"[colab] Downloaded '{src}' to '{dst}'")
    elif cmd == "rm":
        vm = vm_dir(s)
        p = remote(vm, positional(rest)[0])
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    elif cmd == "exec":
        vm = vm_dir(s)
        lose_exec()
        cell = vm / f"cell-{uuid.uuid4().hex[:8]}.py"
        cell.write_text(rewrite(vm, Path(opt(rest, "-f")).read_text()))
        out = cell.with_suffix(".out")
        out.touch()
        worker = subprocess.Popen(
            [sys.executable, __file__, "_kernel", str(vm), str(cell)],
            stdout=subprocess.DEVNULL, start_new_session=True)
        (vm / "workers").mkdir(exist_ok=True)
        (vm / "workers" / str(worker.pid)).touch()
        drop = os.environ.get("FAKE_COLAB_CLIENT_DROP")
        control = ROOT / "drop-client"
        if drop:
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            connection = socket.create_connection(listener.getsockname())
            peer, _ = listener.accept()
            listener.close()
        deadline = time.time() + float(opt(rest, "--timeout", "30"))
        pos = 0
        while True:
            if drop and control.exists():
                control.unlink()
                connection.close()
                peer.close()
                if drop == "exit":
                    sys.exit(1)
                time.sleep(3600)
            done = cell.with_suffix(".done").exists()
            with open(out) as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
            sys.stdout.write(chunk)
            sys.stdout.flush()
            if done:
                break
            if time.time() > deadline:
                print("TimeoutError: Execution timed out")
                sys.exit(1)
            time.sleep(0.1)
    elif cmd == "_kernel":  # the worker: run one cell once the kernel is free
        vm, cell = Path(rest[0]), Path(rest[1])
        with open(vm / "kernel.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with open(cell.with_suffix(".out"), "w") as out:
                subprocess.run([sys.executable, str(cell)], stdout=out,
                               stderr=subprocess.STDOUT)
        cell.with_suffix(".done").touch()
    elif cmd == "restart-kernel":
        vm = vm_dir(s)
        for w in (vm / "workers").glob("*"):
            try:
                os.killpg(int(w.name), signal.SIGKILL)
            except ProcessLookupError:
                pass
    elif cmd == "console":
        vm_dir(s)
        # The real console is a tmux TTY: typed input is echoed back.
        typed = sys.stdin.read()
        sys.stdout.write(typed)
        sys.stdout.flush()
        subprocess.run(["bash"], input=typed, text=True)
    else:
        print(f"fake colab: unsupported command {cmd}")
        sys.exit(2)


if __name__ == "__main__":
    main()
