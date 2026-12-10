# Broker customer voice: shared-main write conflicts

## Incident and reproduction

Run [47612169556](https://github.com/jinhoo-choi/cafe-monitor/actions/runs/47612169556)
started at 2026-12-06 05:15:18 UTC and failed at 06:08:56 UTC after its five
offline tests passed. The traceback ends at the batch `Queue.put()` with HTTP 409,
not a browser/job timeout. Its approximately 54-minute runtime was not the failure.

Read-only inspection of the private repository found 95 commits adding 95 broker
batch files between base `813eddd1965a51ed1cc6bad487a30121ad1e0c8b` and
`8c3357fdd68b3c977466d6116fc6fadff4380e9b` (06:08:52 UTC). That range did not
publish `broker-voice/latest.json`. Monitor run 47615742735 then added its job at
06:08:53, updated its index at 06:08:55, and added its collection log at 06:08:56.
This timing, the Contents API's shared branch update, and the failure reproduction
support branch-head contention. The old exception log retained HTTP status, not
GitHub's detailed response body.

On the unchanged base code, an offline runner fixture injected three unrelated
head moves. It failed on the second PUT with one readback and **zero backoff
calls**. The corrected fixture succeeds on the fourth PUT using the same original
file SHA. No production write or live collection was used for reproduction.

## Publication contract

- `Queue.put()` permits five total attempts only for a confirmed 409 while the
  original target SHA remains unchanged. Delays are 0.5, 1, 2, 4 seconds plus
  independent 0–0.5-second jitter: 7.5–9.5 seconds total sleep at exhaustion.
- Only `broker-voice/batches/<existing-content-hash>.json` can treat an identical
  readback as success. Existing batch hash formatting is preserved. Ordinary jobs,
  receipts, results and indexes still lose CAS when another writer changes their
  target SHA, even if parsed values happen to match. A creation race returning
  422 is accepted only after identical immutable-batch readback.
- Broker publication uses one Git tree, one commit and one non-forced ref update
  for **all missing batches and latest.json together**. Every referenced batch is
  checked against a pinned commit. The index's original blob SHA is checked on
  every attempt. An unrelated main advance triggers a bounded rebuild on the new
  parent, preserving the other writer's files. An index CAS loss stops publication.
- No visible batch-only partial publication is possible with this transaction.
  Git objects staged before a rejected ref update can remain unreachable; they
  are not published batch paths. Index readback is required at the exact published
  commit, rather than a floating branch name (see the 2026-12-10 incident below).
- POST/PATCH uncertainty, permissions, and validation errors are not blindly
  replayed. A ref 422 is retried only when a readback proves main advanced.
  GET's existing three-attempt transient-read policy is unchanged.

## Workflow and timeout review

Only the broker's **publish job** shares `naver-cafe-monitor` with monitor and
subscription consume, using `cancel-in-progress: false`. Its long collection
retains the existing independent broker lock. Collection stages its payload as
one immutable Git blob in the **private** repository, without moving main. Only
the blob's SHA crosses the job-output boundary; no raw evidence, cookie, or public
artifact does. The publish job verifies that blob's Git hash and original index
CAS, then publishes under the shared writer lock. A staged all-sources-failed
diagnostic is also published after collection fails; the workflow remains failed.

No cron, external dispatch schedule, engine, policy, TTL, recipient or SMTP code
changes. This avoids holding the regular writer lock throughout a 49–63-minute
scan. Other private-repository clients do not participate in this GitHub lock;
SHA/ref safeguards remain necessary. GitHub concurrency is not a durable FIFO:
another queued run can replace an existing pending run. A canceled publisher's
staged blob alone is not a published index. An optional external-dispatch move
from 14:15 to 13:45 KST would reduce overlap at the observed durations; it is a
proposal only and is not applied here.

Broker collection's job limit remains 100 minutes, its separate publisher is
limited to 15 minutes, and monitor's remains 30 minutes. Collection gets a shared
80-minute soft budget, a 30-second browser launch timeout, and explicit 20-second
default page/navigation waits. Existing helper-specific timeouts still apply.
Budget checks run before searches/article reads; already running synchronous calls
can finish later. Exhausted scopes retain failure diagnostics and cannot advance
their success cursor. The 100-minute collection Actions limit remains the final
bound if a browser/process stops responding.

The soft budget leaves nominal staging time, not a guarantee against slow HTTP:
each GET can still take three 30-second attempts. A hard runner kill, persistent
index conflict, failed private staging lookup or publisher cancellation can leave
the old index in place and require recollection next time. Unreferenced staging
blobs are not durable checkpoints and can eventually be garbage-collected. This
patch prevents visible batches without their index; it does not add per-source
checkpoints or recover/reindex the failed run's historical batches.

## Verification and scope

Offline tests cover repeated Contents conflicts, jitter/backoff and exhaustion,
immutable create races (409/422), tuple/list JSON identity, receipt CAS protection,
95-batch atomic publication, unrelated-head rebase, index CAS loss, corrupt batches,
ref validation/network failures, private staging integrity and SHA-only outputs,
collector-main integration, deadlines and shared workflow locks. The PR CI includes
these tests and existing subscription, cookie,
source-schedule and laptop-runner regression suites. Python compilation, result
schema and workflow YAML validation are also checked.

At inspection, the repository API exposed 909 Actions runs, of which 36 were named
Broker customer voice (2026-11-28 through 2026-12-08 KST): 35 successful and this
one failed run. All 36 job logs were inspected; only 47612169556 exposed a queue
HTTP 409. This is the directly checked scope, not a claim to have checked 60 broker
runs. Successful runs may have handled conflicts that their code did not log.

Only this repository's new PR branch is changed. No private queue writes, live
collector rerun, mail submission, historical repair or paid model/API calls are
part of verification. Git Data publication with the production token and future
collection duration remain unverified until the owner merges and observes a
natural run.

## 2026-12-10: publication succeeded, floating readback failed

Run [48512646460](https://github.com/jinhoo-choi/cafe-monitor/actions/runs/48512646460)
started at 09:15:21 UTC on `98b8484db36429e524bffbd6c1e9ece1def187c3`.
Collection succeeded. Its publisher started at 10:09:07 UTC and raised
`private index readback mismatch` at 10:11:00 UTC, after the non-forced ref update
had returned successfully. Read-only inspection found the private snapshot commit
at 10:10:58 UTC; the index pinned to that commit exactly matches the staged
payload, as did latest.json at inspection. This was a post-publication validation
failure, not evidence that publication never happened. The failing HTTP response
was not logged, so the specific cache/replication layer cannot be established.
The adjacent 09:30:26 UTC run was observed in its collect job, not publishing;
its existence alone does not prove an index write race caused this incident.

The former check compared the payload against `Contents?ref=main`. That URL can
serve an older revision, and a legitimate later broker publication can also make
the comparison fail. Offline fixtures reproduce both failures on unchanged main.
The fix resolves default broker-index reads to a commit and makes the shared
`put_broker_snapshot()` verify the exact commit acknowledged by the ref update.
Both staged publication and the collector's direct path use that check. A later
index is not rolled back, merged or overwritten just to make readback match.

Readback is outside the mutation retry handler. A committed-value mismatch,
unexpected ref response, or post-publication read error remains a failure and
cannot replay the ref update. Existing protections still reject an index CAS
change before publication, including two collectors staged from the same index;
only an unrelated head advance may rebuild the tree within the existing bound.
No merge rule for potentially conflicting records, state or source cursors is
introduced. Ordinary job/receipt reads and their CAS/SMTP guards are unchanged.

Verification adds stale-main and successor-index reproductions, pinned broker
reads, direct/staged collector integration, committed-read mismatch/HTTP/network
failures without write replay, unexpected ref responses and two staged collectors
losing index CAS. Existing queue, broker, subscription, cookie, schedule and
laptop-runner suites, compilation, schema and YAML checks pass offline.
No live collector/publisher rerun, private snapshot repair or mail submission is
used. Production behavior remains unverified until merge and a natural run.
