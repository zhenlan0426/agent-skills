# The rented-GPU helper contract

`cgpu` (Colab) and `mgpu` (Modal) are separate scripts with one interface.
Agents and drivers switch provider by calling a different script; nothing else
changes. This file is that interface. Each provider's reference file
([colab.md](colab.md), [modal.md](modal.md)) keeps only what differs: GPU
names, prices, quirks and measured rates.

`tests/test_contract.py` checks every item below against both helpers' fake
backends. A change that breaks the contract in either script fails there. A new
provider gets a helper script, a fake backend, and one subclass in that file.

## Commands

| Command | Contract |
|---|---|
| `up SESSION GPU [--retry-for D] [--retry-every D]` | Allocates, then verifies the GPU: `nvidia-smi --query-gpu=name,memory.total` must exit 0 with output (not checked for `cpu`). Refuses a SESSION that is already live (it never orphans a billed machine). Retries only "no capacity" on the **same** GPU type for `--retry-for`, never another type. Exit **75** when capacity never came; nothing was billed. Durations: `600`, `90s`, `10m`, `6h`. |
| `push SESSION LOCAL [REMOTE]` | File or directory. Directories respect Git ignore rules and drop credentials (`.env*`, `kaggle.json`, `.ssh`, keys…) and caches. A failed upload never leaves a partial file under the destination name. |
| `secrets SESSION [kaggle] [hf]` | Installs `~/.kaggle/kaggle.json` and the HF token on the machine as files with mode 0600. Values never travel in argv, command-line environment, or logs. |
| `setup SESSION [-- ARGS]` | Runs `envsetup probe` (fingerprint, printed and saved as `<remote_root>/.{c,m}gpu/env.json`), then `envsetup install ARGS` if given. Paths in ARGS are remote paths. Keeps the image's torch/CUDA stack ([environments.md](environments.md)). |
| `sh SESSION [--timeout S] -- CMD...` | Runs a short command. Arguments are an argv, never a shell string: `$HOME`, `;`, globs reach the program literally. Use `-- bash -c '...'` to get a shell. Exit code is the command's. |
| `start SESSION [--cwd DIR] -- CMD...` | Starts one background job per session (refuses while the previous one runs). The job survives the client disconnecting. Returns once the job is confirmed started. If it cannot confirm that, it cancels the job so it can never run later, and says "cancelled and will not run later". A launch failure (missing program, bad cwd) exits with the job's code (127) and "could not launch". |
| `logs SESSION [-n N] [--full]` | Tail of the job log (cheap: the machine keeps a 256KB tail), then a status line on stderr: `running (N min)`, `FINISHED exit=<code>`, or `LOST: ...`. |
| `wait SESSION [--poll S] [--timeout S]` | Blocks until the job ends and exits with its code (signal N → 128+N), after printing `FINISHED exit=<code>`. Exit **124** on `--timeout` with the job still running. `session '<name>' is gone` and exit **3** when the machine is lost. Anything else is a transport error, and the driver retries. |
| `kill SESSION` | SIGTERM to the job's process group, SIGKILL after 5 s, then reports the final status. The machine stays up. |
| `pull SESSION REMOTE LOCAL` | A file goes to LOCAL, or into it if LOCAL is a directory or ends in `/`. A directory's contents go into LOCAL. Downloads to a temporary name beside the destination and renames it, so a failed pull keeps the previous copy. **Single-file pull works while the job runs.** |
| `claim SESSION TOKEN` / `release SESSION TOKEN` | TOKEN is 32 lowercase hex characters. `claim` atomically creates an owner file on the machine and fails if a job is running or another token holds it. `release` needs the same token. Claims coordinate cooperating drivers only; they do not lock out direct commands. |
| `down SESSION` | Stops the machine and billing, then prints spend or balance. |
| `ls` | One line per live session starting with `[<name>] `, including `Hardware: <gpu>`. Colab also prints `Current balance: <n> compute units` (drivers record "unknown" when the line is absent, as on Modal). |
| `info SESSION --json` | One JSON line: `{"provider", "session", "gpu", "hardware", "remote_root", "durable_root", "state", "cost": {"amount", "unit", "scope"}}`. `state` is `running` or `gone` (exit 3). `scope` is `session` (pay-per-use: `amount` is this session's spend so far) or `account-balance` (Colab: compute units left). `remote_root` is where work goes (`/content`, `/workspace`). `durable_root` is a path that survives the machine (Modal's Volume at `/vol`), or null. |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok (for `wait`: the job exited 0) |
| 124 | `wait --timeout` ran out; the job is still running |
| 75 | `up`: no capacity for that GPU type; nothing billed |
| 3 | the job or the machine is lost (`session '<name>' is gone`) |
| 127 | `start`: the command could not be launched |
| other | the job's own exit code (`wait`), or a helper error |

A job can itself exit 3 or 124. So `wait`'s exit code alone never proves the
job ended; the `FINISHED exit=` line does (see the driver pattern below).

## Job files on the machine

Each job gets `<remote_root>/.cgpu/<id>/` or `.mgpu/<id>/` with `claim`
(written before the cancel check), `beat` (heartbeat every 2 s), `pid`, `log`,
`tail` (last 256KB), and `status.json` (`{"rc", "error"}`). All are written
under a temporary name and renamed. A job with a heartbeat older than
180 s and no status is LOST: its process may still run, and `start` refuses
until `kill` has been sent.

## Driver pattern (both providers)

- Record cost before `up` and after `down` (`ls` or `info --json`).
- `claim` before setup; on an uncertain claim or `start`, leave the machine up
  and say so. Never shut down on uncertainty: losing the only copy of results
  is worse than an hour of billing.
- Loop `wait --timeout S`: 124 means still running (pull the checkpoint, print
  the last log line), stop only on `FINISHED exit=`, treat
  `session '…' is gone` as a lost machine, and retry anything else a few times.
- One results file plus a size/SHA-256 sidecar, pulled and verified before
  `down`.
- Every exit path ends in `down`, or in a last printed line saying the machine
  is still billing and why.

## Where helpers may do more

The contract is the minimum. Extras are listed in the provider file and must
not be needed by a driver. On Modal, for example, `sh`, `setup`, `secrets`,
`claim` and directory `pull` also work while a job runs, which Colab's busy
kernel refuses.
