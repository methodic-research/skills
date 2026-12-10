---
name: chronicle-checkpoint-resume
description: |
  Use this skill when an agent/runner with its OWN training code needs to make a
  Chronicle run durable and reproducible — phrases like "snapshot the
  environment", "upload checkpoints as it trains", "resume training from the last
  checkpoint", "continue the crashed run", "snapshot this checkpoint", "keep
  this checkpoint". It owns three things: capturing an environment snapshot at
  run start (library/hardware versions + your custom config state), uploading
  resumable checkpoints during training, and downloading the checkpoint the run
  resumes from — plus checkpoint retention (each variation keeps only its
  newest checkpoint; snapshot the ones you'll need). It is
  training-AGNOSTIC — the training loop is the caller's; this skill never writes
  it. It is the durable-state companion to chronicle-run-variation (which owns
  the run lifecycle + W&B linking): run-variation marks the run, this skill makes
  it survive a crash and continue. Distill afterward with chronicle-write-report.
---

# Checkpoint & resume

Make a Chronicle run **reproducible** (snapshot what ran) and **resumable**
(upload checkpoints, then resume from the latest one). This is the durable-state
companion to `chronicle-run-variation`: that skill starts/marks the run and links
W&B; this one snapshots the environment, streams checkpoints to Chronicle as
training produces them, and — on a fresh or restarted run — finds the latest
checkpoint and downloads it so training continues instead of restarting.

**Training is the caller's.** Whatever your loop does, the only framework-specific
lines are *write a checkpoint dir* and *load a checkpoint dir*; everything else is
the same `methodic` SDK calls below.

## Inputs

- **`experiment_id`** / **`variation`** / **`run`** — the run triple (same
  resolution as `chronicle-run-variation`; a just-committed variation has a
  pending run 0).
- **`checkpoint_dir`** — where your trainer writes checkpoints locally (default
  `./out`). Each checkpoint is a *directory* of files.
- **`asset_type`** — `"checkpoint"` for resumable mid-training state,
  `"snapshot"` for the final saved model. Same convention as the managed
  Menlo Park runner.

## Workflow

```python
from pathlib import Path
from methodic import Chronicle, UploadTracker

chronicle = Chronicle.from_env()
run = chronicle.run(experiment_id, variation, run_number)
run.start()                       # (or use chronicle-run-variation to start + link W&B)

# 1. SNAPSHOT THE ENVIRONMENT — anything JSON-serializable, namespaced. Capture
#    what makes the run reproducible plus your own config / run-specific state.
import platform, subprocess
env = {
    "python": platform.python_version(),
    "git_sha": subprocess.check_output(["git", "rev-parse", "HEAD"]).decode().strip(),
    "packages": subprocess.check_output(["pip", "freeze"]).decode().splitlines(),
    # custom configuration state + run-specific info:
    "trainer": {"framework": "my-trainer", "seed": 1234, "mixed_precision": "bf16"},
    "hyperparameters": resolved_config,
}
try:
    import torch
    env["torch"] = torch.__version__
    env["cuda"] = torch.version.cuda
    env["gpus"] = [torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())]
except Exception:
    pass
run.upload_environment(env)

# 2. RESUME — Chronicle picked where this run starts when it created it (see
#    "Where a run starts"): the variation's checkpoint, one the caller named
#    with resume_from, or nothing (step 0). Load it or fail; never quietly
#    start over when you were given one.
resume_dir = Path("./resume")
ckpt_id = run.resume_point()
if ckpt_id:
    run.download_asset(ckpt_id, resume_dir)   # AssetExpiredError (410) → fail the run
    load_state(resume_dir)        # ← your framework loads the dir (mirror of save_state)
    print(f"Resumed from {ckpt_id}")
else:
    print("Starting at step 0")

# 3. CHECKPOINT DURING TRAINING — write a dir, hand it to the SDK. It presigns,
#    uploads each file straight to cloud storage, and finalizes on a background
#    thread, tracking upload state in local SQLite for crash recovery.
#    Upload every checkpoint you save: each one supersedes the last, so the
#    variation keeps only the newest (see Retention).
tracker = UploadTracker(db_path=Path("./uploads.sqlite"))

def checkpoint(step: int) -> None:
    out = Path(checkpoint_dir) / f"checkpoint-{step}"
    out.mkdir(parents=True, exist_ok=True)
    save_state(out)               # ← your framework writes the dir
    run.upload_directory_async(out, asset_type="checkpoint", upload_tracker=tracker)

# 4. *** THE CALLER'S OWN TRAINING RUNS HERE *** — call checkpoint(step)
#    periodically; for long runs call run.heartbeat() too.

run.succeed()                     # blocks until pending uploads finish
```

`save_state` / `load_state` are the only framework-specific lines:

- **Framework-agnostic** — write/read whatever your loop needs (weights,
  optimizer, scheduler, RNG, step) as files under the dir.
- **HuggingFace Accelerate** — `accelerator.save_state(str(dir))` /
  `accelerator.load_state(str(dir))` (or `trainer.train(resume_from_checkpoint=str(dir))`).
- **Raw PyTorch** — `torch.save({...}, dir / "state.pt")` /
  `torch.load(dir / "state.pt")`.

See the methodic SDK guide **Integrations for third-party trainers** for the full
multi-framework examples.

## Where a run starts

Resuming continues the **variation**, not a particular run. Each new run is
created with its starting point already resolved and recorded on the run
(`resume_asset_id`; `run.resume_point()` reads it):

| How the run was created | Starts from |
|---|---|
| `chronicle.trigger_variation_run` / `POST …/variations/{v}/resume`, no options | the **variation's checkpoint** — its newest, from whichever run uploaded it, so a run that died before its first save doesn't lose its predecessor's progress |
| same, after a run that **succeeded** | step 0 (a rerun) |
| `resume_from: <asset_id>` | that checkpoint or snapshot — any you can read, e.g. the one before a bad step (within its day of grace), or another variation's snapshot |
| `fresh: true` | step 0 |
| the pending run 0 of a just-committed variation | step 0 |

`resume_from` that isn't a checkpoint/snapshot is a 400 `not_resumable`, an
expired one 410, one still uploading 409. Resuming over a run that went `lost`
fails it (`failed_lost`), so its worker is told to stop instead of training
alongside the new run. A pending or running run is left alone: runs of a
variation can overlap (fan-out, a run queued behind a live one).

- **Checking first**: `chronicle.variation(experiment_id, v).checkpoint()` (or
  `chronicle.variations.checkpoint(experiment_id, v)`) returns the variation's
  checkpoint — `{asset_id, run, created_at, expires_at, …}` — or `None`.
- **Starting from something else on your own runner**: name it when you start
  the run — `run.start(resume_asset_id=…)` — so the record says where the
  weights came from. Chronicle checks it like `resume_from`.
- **Old servers** (no `resume_asset_id` on the run): fall back to
  `run.latest_output("checkpoint")` (variation scope, newest `ready`; MCP
  `chronicle.list_outputs(experiment_id, variation=…)` → first `checkpoint`
  with `state: "ready"`).

### Protocol guards

Chronicle refuses the accidents that would corrupt a resume chain:

- **A finished run is finished.** Its heartbeats, `start`, and new checkpoint
  uploads get `409 run_terminal`; stop training when you see one (the managed
  runner does). `succeed` on a failed run (or `fail` on a succeeded one) is a
  409; repeating the same outcome is a no-op, so retries are safe.
- **Only snapshots are depended on.** Linking a checkpoint as an input,
  deploying one to an endpoint, or publishing one is a 409
  `checkpoint_not_snapshot` — snapshot it first.

## Retention: one checkpoint per variation, snapshots for keeps

A **checkpoint** is resumable training state; a **snapshot** is a permanent
artifact. Each variation keeps only its **newest checkpoint** — the one a resume
starts from:

- **Superseded** — when a newer checkpoint lands in the variation (from the
  same run or a later one), the older ones get **24 hours** (`superseded_at`,
  `superseded_by`, and the shortened `expires_at` on the asset). Late uploads
  from an older run are superseded on arrival; the newest run's checkpoints
  win.
- **180 days** — every checkpoint, including the variation's newest, is deleted
  180 days after upload. `snapshot`s, datasets, and reports never expire. The
  SDK uploads checkpoints to Cloudflare R2 for every account, and that is their
  only copy.
- **Pinned** — a checkpoint something depended on before snapshots existed (an
  input link, a served endpoint, a published page) is never superseded; new
  dependencies need a snapshot.
- **Held** — a checkpoint that an unfinished run is set to start from isn't
  superseded until that run ends, so a run queued behind a live one can still
  load its starting point after newer checkpoints land. The hold doesn't
  extend one that was already superseded: a run started from it with
  `resume_from` must load it before its 24 hours run out.
- **Expired** — Chronicle deletes the bytes; the asset stays, with
  `state: "expired"`, `expired_at`, and its content hash (`sha256` — the SDK
  hashes each file as it uploads). Downloading or presigning it is a 410
  `asset_expired` (`methodic.AssetExpiredError`). Output listings hide expired
  checkpoints (`include_expired` shows them).
- **Snapshot** the checkpoints worth keeping — a fine-tuning base, the
  final/best one, anything you'll link, deploy, or publish — not every
  checkpoint. `chronicle.assets.snapshot(asset_id)` (MCP
  `chronicle.snapshot_asset`; CLI `chronicle assets snapshot`; REST
  `POST /v1/assets/{id}/snapshot`) retypes it as a `snapshot` — **same id** —
  clears the expiry for good, and moves the bytes to permanent storage in the
  background (`job_id` in the response). Needs `Write` on the asset;
  idempotent. It works during the 24-hour grace, but not once expired (410),
  nor in its last half hour or the last day of its 180 days (409
  `snapshot_too_late`). `preserve` (`chronicle.assets.preserve`,
  `chronicle.preserve_asset`, `PUT …/preserve`) is the old name and does the
  same. Promotion is manual: nothing is snapshotted for you, and the managed
  runner's final model is already uploaded as a `snapshot`.
- **Shorter TTL** for throwaway intermediates — `ttl_days` (1–180; the default
  and max is `methodic.CHECKPOINT_TTL_DAYS`, 180) at upload:

  ```python
  run.upload_directory_async(out, asset_type="checkpoint", upload_tracker=tracker,
                             ttl_days=14)   # gone in 14 days unless snapshotted
  ```

  `run.upload_file`, `run.create_asset_presigned`, `run.register_and_upload_async`,
  and `chronicle.assets.create_with_presigned` take it too, as do MCP
  `chronicle.upload_asset` and REST `POST /v1/assets`. On the managed Menlo Park
  runner, set `checkpoint_ttl_days: 30` at the top level of the experiment YAML
  (checked at startup; applies to every checkpoint the run saves, not the final
  snapshot). A non-checkpoint is refused with 400 `ttl_not_supported`, a value
  outside 1–180 with 400 `invalid_ttl`.
- **Notices** — the activity feed warns 14 and 3 days before checkpoints reach
  their 180 days: one `checkpoint.expiring` event (severity `warning`) per
  experiment, listing the checkpoints due within a day of each other; the web
  app shows it in yellow with a Snapshot button per checkpoint. Superseded
  checkpoints get no notice (the asset page shows when they go). Agents read them with `chronicle.feed`
  `{ "kind": "checkpoint.expiring" }` (SDK
  `chronicle.feed.list(kind="checkpoint.expiring")`). A checkpoint whose whole
  TTL is shorter than a notice's lead time skips that notice (`ttl_days=7` gets
  only the 3-day warning).
- **Read URLs** for these R2-only checkpoints (`presign`,
  `get(include_presigned=True)`, MCP `chronicle.load_asset`) are Scribe links
  with a short-lived token — any HTTP client can fetch them for about an hour,
  like a GCS signed URL.

SDK minimums: `methodic` ≥ 0.50 (upload hashes), ≥ 0.51 (`AssetExpiredError`),
≥ 0.52 (`assets.preserve`), ≥ 0.53 (`ttl_days`, `CHECKPOINT_TTL_DAYS`), ≥ 0.56
(`run.resume_point`, `run.start(resume_asset_id=…)`), ≥ 0.57
(`assets.snapshot`, `variations.checkpoint`).

## After the skill completes

Tell the user:
1. Whether the run **resumed** (from which checkpoint id) or started at step 0.
2. How many checkpoints were uploaded, which one is now the variation's
   checkpoint, and the final `snapshot` asset id if one was saved.
3. Which checkpoints are worth **snapshotting** — a fine-tuning base, the
   final/best one, anything to link, deploy, or publish — with their ids and
   when they go (a day after a newer one lands; 180 days at most). Offer to
   snapshot them (`chronicle.assets.snapshot` / `chronicle.snapshot_asset`);
   don't snapshot every checkpoint.
4. The next step: `chronicle-write-report` to distill the run.

## Failure modes

- **`resume_point()` is None when you expected a checkpoint** — the previous run
  succeeded (a rerun starts at step 0; pass `resume_from` to continue), the run
  was created with `fresh`, or the variation's checkpoint never reached `ready`
  or has since expired (the resume response says `checkpoint_expired_at`).
  `chronicle.variation(experiment_id, v).checkpoint()` shows what the variation
  holds.
- **`409 run_terminal` on a heartbeat or upload** — this run was finished or
  replaced (e.g. resumed over while `lost`). Stop training; the newer run owns
  the variation's checkpoint.
- **`409 checkpoint_not_snapshot`** — you tried to link, deploy, or publish a
  checkpoint. Snapshot it (same id), then retry.
- **Upload still in flight at exit** — `run.succeed()` blocks on pending uploads;
  call it (don't `sys.exit` first). On crash, a restarted process resumes
  incomplete uploads from the `UploadTracker` db (re-PUT + finalize are
  idempotent).
- **Resume dir partially downloaded** — `download_asset` streams every component;
  re-run it (idempotent) if interrupted.
- **`AssetExpiredError` (410 `asset_expired`) on `download_asset`** — that
  checkpoint passed its expiry: the bytes are gone (the row keeps `sha256`) and it
  can no longer be snapshotted. Fail the run rather than silently training from
  step 0; resume again (the variation's checkpoint) or name another with
  `resume_from` — and snapshot the checkpoints you'll want later before a newer
  one supersedes them.
- **`checkpoint` vs `snapshot`** — resume reads `checkpoint`; don't mark the final
  model `checkpoint` or a resume will load a non-resumable snapshot.

## Requires

- `pip install methodic-research` (`methodic` ≥ 0.56 for `resume_point`, ≥ 0.57
  for `assets.snapshot`) — or the bundled MCP server (`chronicle.trigger_variation_run`,
  `chronicle.list_outputs`, `chronicle.snapshot_asset`) without the SDK.
- `CHRONICLE_API_KEY` exported (or `methodic auth login` already done).
- The training, the `save_state`/`load_state` functions, and the compute are
  yours — this skill records durable state via the API; it never trains.
