# Modal GPU offload

Runs work in a Modal Sandbox: a container with a GPU that `mgpu` keeps alive
until `down`. Billing is per second from container start to termination. Use
it only when the user asked for Modal or you wrote the justification that
[../SKILL.md](../SKILL.md) requires.

The helper is `~/agent-skills/skills/gpu-offload/scripts/mgpu` (call it `mgpu`
below). Its commands, flags, exit codes and output lines are the shared
[helper-contract.md](helper-contract.md), the same as `cgpu`'s. A driver
written for `cgpu` runs on Modal when pointed at `mgpu`, and `G4` is accepted
as an alias for the same card. This file covers only what differs.

## Before starting

- **Auth, once:** `pip install --user modal`, then the user runs
  `! python3 -m modal setup` (browser login; writes `~/.modal.toml`). Don't
  try to fix auth any other way. GPUs also need a payment method on the
  account; without one, every GPU type fails with "Please add a payment method
  to use T4 GPU functions." Verified with modal 1.6.4 (2026-11-28).
- **Money:** the Starter plan gives $30 of free credit per month. Usage past
  that goes to the card, up to the user's spend limit (see Budget below).
  `mgpu ls` and `down` print this cycle's metered spend and what's left. Modal's billing data lags by about an hour or more, so `info --json`
  and `down` also print an estimate: elapsed time × list rate, a floor (below).
- **GPU:** use the one the user named. For the ≥80GB single-card jobs this
  skill exists for, use `RTX-PRO-6000` (alias `G4`). List prices from the
  account's `workspace.billing.rates()` on 2026-11-28, USD per hour, billed
  per second:

  | `mgpu up` GPU | Card | VRAM | $/hr | Notes |
  |---|---|---|---|---|
  | `T4` | Tesla T4 | 15GB | 0.59 | measured: up in 2 s; fp16 only (no bf16) |
  | `L4` | L4 | 24GB | 0.80 | |
  | `A10` | A10G | 24GB | 1.10 | |
  | `L40S` | L40S | 48GB | 1.95 | |
  | `A100-40GB` / `A100-80GB` | A100 | 40/80GB | 2.10 / 2.50 | Ampere: bf16 works, slower |
  | `RTX-PRO-6000` (`G4`) | RTX PRO 6000 Blackwell | 96GB (not yet measured here) | 3.03 | the default for big jobs |
  | `H100` / `H100!` | H100 | 80GB | 3.95 | plain `H100` may be upgraded to H200; `!` forbids it |
  | `H200` | H200 | 141GB | 4.54 | |
  | `B200` / `B300` | Blackwell | — | 6.25 / 7.10 | |
  | `cpu` | none | — | ≈ 0.02 idle | plumbing rehearsals |

  On top of the GPU price come the CPU and memory the job uses. A **GPU**
  Sandbox pays list rates: $0.0473 per core-hour and $0.008 per GiB-hour.
  Measured from the billing report on 2026-11-28: a 3.4-minute T4 run that
  held ~4GiB of host RAM was charged $0.00182 for memory. That is 4GiB at
  $0.008, not 1.3GiB at the 3× Sandbox rate. A CPU-only Sandbox (`up NAME
  cpu`) pays the 3× rates ($0.1419 and $0.024), which matters only for long
  CPU rehearsals. Modal bills max(request, use). With no `--cpu` or
  `--memory`, the request is the minimum (0.125 cores, 128MiB), so you pay
  for what the job uses: 60GiB of host RAM and 4 busy cores add about
  $0.67/hr to the RTX PRO 6000's $3.03. **Not yet measured:** what a real
  27B training run uses.
- **Budget (enforced by `mgpu up`):** the month may spend the $30 credit plus
  the user's Modal spend limit, $12.50 (set in the dashboard). Modal stops
  every job at that limit, so a job that crosses it is cut mid-run and its
  spend is wasted. `~/.config/mgpu/budget.json` mirrors those two numbers,
  because Modal's API doesn't expose the limit; keep it in sync if the user
  changes the limit. `up` refuses (exit 2, before anything is created) a
  session whose worst case won't fit:
  - worst case = budget rate × `--max-life`. The budget rate is the GPU price
    plus host use of 4 cores and 64GiB ($0.70/hr; 1 core + 4GiB for `cpu`):
    $3.73/hr for `G4`, $1.29/hr for `T4`.
  - left = credit + limit − $0.50 reserve − this cycle's metered spend − every
    live session's worst case − sessions that ended in the last 3 h (billing
    lags). `mgpu ls` prints it.
  - So **size `--max-life` to the job** (expected runtime × 1.25 + 30 min). The
    12 h default for `G4` ($44.80 worst case) never fits; a full month buys at
    most about 11 h of G4. The refusal message says what `--max-life` fits.
  - Whether to retry next cycle, use Colab, or override is the user's call.
    `--no-budget-check` exists only for when the user says so.
  - Spend outside `mgpu` (for example `modal run`) shows up in the metered
    figure, but not until it has happened.
- **No spot tier.** Modal Functions and GPU Sandboxes are preemptible at list
  price; there is no cheaper preemptible option. Region pinning costs
  1.15–1.75× and `mgpu` never does it.
- **Capacity:** Modal queues a GPU request instead of refusing it. `up` waits
  for the container (10 min by default, or `--retry-for`, whichever is
  longer), then cancels the queued sandbox and exits 75. Nothing ran, so
  nothing was billed. `--retry-every` is accepted and ignored. T4 and CPU
  started within 2 s. **Not yet measured:** RTX PRO 6000 queue times.

## Workflow

```bash
mgpu up job1 G4 --max-life 9h --retry-for 1h  # = RTX-PRO-6000; size --max-life to the job (budget)
mgpu push job1 ./myproj                        # -> /workspace/myproj
mgpu secrets job1 kaggle hf                    # only if the job needs them
mgpu setup job1 -- -r /workspace/myproj/requirements.txt
mgpu start job1 --cwd /workspace/myproj -- python train.py --ckpt-dir /vol/runs/r1
mgpu logs job1 -n 50
mgpu wait job1 --timeout 600                   # loop on this; 124 = still running
mgpu pull job1 /workspace/myproj/results.tar ./
mgpu down job1                                 # always
```

- **`--max-life` is the deadline and the budget.** When it runs out (default
  12 h, `MGPU_MAX_LIFE`, at most 24 h) Modal terminates the sandbox whatever
  it is doing, so a forgotten session can't bill for days. `up` also budgets
  it in full. Set it above the job's real runtime, with checkpoints on `/vol`,
  so a slow run can resume rather than restart.
- **No client needs to stay attached.** `start` launches the job with
  `setsid nohup` inside the container. It kept running after the client exited
  (verified 2026-11-28). The local machine can sleep; `logs` and `wait`
  reattach from anywhere with the same Modal login.
- **More than the contract minimum:** `sh`, `setup`, `secrets`, `claim`, file
  and directory `pull`, and `push` all work while a job runs. There is no
  kernel queue to block them.
- **Image:** Debian 12, Python 3.12.6, torch 2.15.0+cu132, uv, pip, git,
  procps, curl (47 dists); driver 620.70.06, CUDA 13.5. `MGPU_TORCH` and
  `MGPU_PYTHON` change the defaults. `--image REF` uses a registry image
  instead (it needs `python3` and `bash`). Modal builds an image once
  (about 1 minute for torch) and caches it, so later `up`s take seconds. The
  build is billed as CPU time, fractions of a cent. `setup` runs `envsetup`
  like everywhere else; it identifies the platform as `modal` and installs
  into the container's Python, which is disposable.
- **Disk:** 512GB local overlay at `/` (549GB free reported), written at
  4.8GB/s. The 27B base (52GB) plus checkpoints fits.

## The Volume at /vol: checkpoints that outlive the sandbox

Every session mounts the Modal Volume `mgpu-data` (v2) at `/vol`, unless you
pass `--no-volume` or `--volume NAME`. Volume storage is free up to 1TiB per
month, then $0.09/GiB-month. This replaces Colab's pull-while-training:

- Have the job write each checkpoint under `/vol/<run>/` (temporary name,
  then rename) and then run `sync /vol`. After the sync the file is visible
  outside the sandbox, mid-run (verified on CPU and T4, 2026-11-28). It
  survives `down`, `--max-life` and preemption.
- Read it from home at any time: `modal volume get mgpu-data <run>/ck ./ck`,
  or `modal.Volume.from_name("mgpu-data").read_file(path)`. No sandbox needs
  to be running, so no GPU time is spent downloading.
- So results can go to `/vol`, the sandbox can `down` at once, and the
  download can happen afterwards. That is unlike Colab, where every minute
  of download is VM time.
- Cache base weights there too (`HF_HOME=/vol/hf`): the second run skips the
  download. A 52GB base takes about 3 minutes at the measured Hugging Face
  rate, so this mostly saves time.
- Volume writes ran at 1.2GB/s (2GB `dd` with fsync), against 4.8GB/s for
  local disk. Keep scratch on `/workspace` and put only checkpoints and
  results on `/vol`.
- Clean up finished runs: `modal volume rm mgpu-data <run> -r`.

## Measured transfer rates (2026-11-28, sandbox in us-east on AWS)

| Route | Rate |
|---|---|
| Hugging Face → sandbox (`hf_hub_download`, one 3.4GB file) | 288 MB/s |
| home → sandbox (`mgpu push`, 200MB) | 11.6 MB/s (the home uplink is about 12 MB/s) |
| sandbox → home (`mgpu pull`, 1GB) | 16.8 MB/s |
| Volume → home (`read_file`, 300MB), no sandbox needed | 11.1 MB/s |
| Kaggle dataset → sandbox | **not yet measured** |
| sandbox → Kaggle dataset | **not yet measured** |

Egress costs $0.04/GiB beyond a monthly allowance (its size isn't published
on the pricing page; this account's test pulls were all covered). Adapters,
not merged weights, still applies: 100GB of pulls would be $4.

## Checking spend

```python
import datetime as dt, modal
w = modal.Workspace.from_context()
print(w.billing.summary())        # this cycle: metered_cost, Credits, billed_cost
for it in w.billing.report(start=dt.datetime.now(dt.UTC) - dt.timedelta(days=1), resolution="h"):
    print(it.description, it.interval_start, it.cost, dict(it.cost_by_resource))
```

All sessions live in the Modal app `mgpu` (`MGPU_APP` overrides it), so the
report shows them as one row per hour, broken down by GPU, CPU and memory. To
isolate one run's cost, give it its own `MGPU_APP`. The app itself stays
"deployed" with 0 tasks after `down`; that costs nothing.

## Failure modes

- **Preemption:** GPU Sandboxes can be preempted. The sandbox disappears, and
  `wait`/`logs` say `session '<name>' is gone` (exit 3). Resume from the last
  `/vol` checkpoint with a new `up`, after telling the user what was lost and
  what the rerun costs. **Not yet observed.**
- **Transport errors** (stream resets, gRPC hiccups) are retried 5 times with
  backoff inside each command. After that the command exits 1, never 3. A
  driver treats that as "retry", not as a lost machine.
- **`up` after the container started but `nvidia-smi` failed** exits nonzero
  with "STILL BILLING" in the message. Inspect with `mgpu sh`, or `mgpu down`.
- **`down` checks that the sandbox is really gone.** If it still shows as
  running, it says so and exits 1. Stop it in the Modal dashboard
  (`mgpu ls` lists every live session).
- A sandbox that hit `--max-life` is gone with its local disk; only `/vol`
  survives.

## Changing `mgpu`

```bash
python3 -m pytest ~/agent-skills/skills/gpu-offload/tests/test_mgpu.py tests/test_contract.py -q
```

These run offline against `tests/fake_modal.py`, which stands in for the
`ModalBackend` class (every Modal call goes through it). The fake can inject
no capacity, transport errors, and interrupted uploads and downloads. It can't
prove Modal still behaves that way, so after a change also run the happy path
on a real T4 (about $0.03): `up` → `push` → `setup` → `start` → `wait` →
`pull` → `down`, with `MGPU_APP=mgpu-test` so its cost shows on its own row.
