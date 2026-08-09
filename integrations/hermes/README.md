# Hermes wake/composition boundary

This directory records the minimal host boundary discovered during real-user
AmbientWill testing. It is **not** a runnable scheduler or delivery adapter.

```text
AmbientWill decides whether a wake is worthwhile
  -> passes private Desire / Urge / reason context
  -> Hermes reads the current conversation
  -> Hermes keeps its normal persona and decides SILENT or final prose
  -> a separate, deployment-specific adapter handles delivery
```

`message_preview` is private motivation, never final copy. The helper rejects an
exact preview echo and visible mechanism labels. If Hermes generation fails, it
returns silence rather than a fixed template.

Deployment-specific concerns—session/target binding, profile selection,
locking, delivery receipts, retries, channel authorization, and scheduling—are
intentionally outside this small module. They require their own reviewed host
adapter and must not be inferred from this reference boundary.

## Reviewed Hermes host adapter

`scripts/ambientwill-hermes-bridge.py` is the reviewed adapter used by the
Hermes deployment. It imports this repository from `AMBIENTWILL_APP` (or from
its own checkout when run in place) and must run with an interpreter that can
import Hermes' public `SessionDB` API.

The private Weixin recipient must never be committed. Configure it with
`AMBIENTWILL_TARGET`, or place the complete `weixin:...` destination in
`/root/.local/share/ambientwill-hermes/target.txt` with mode `0600`. The
adapter fails closed when the target is missing or the file is too permissive.
`HERMES_STATE_DB` may override the default Hermes state database path.

A successful outbound delivery creates a `sent` receipt and is appended to the
captured Hermes session as an assistant message. It does **not** count as user
feedback. A later pass records feedback only after a genuine user message from
the configured Weixin peer, excluding only explicit Hermes-internal injection
prefixes. Receipt fields and `platform_message_id=ambientwill:<event_id>` make
both reconciliation paths idempotent after a crash.

When Hermes intentionally returns silence, the adapter records `suppressed` and
uses the public `outbox-cancel` CLI to move that plan to `cancelled`; otherwise a
never-sent plan would pollute `unanswered_count`, daily limits, and cooldowns.
The cancellation is receipt-marked and reconciled after crashes. Ambiguous
`delivery_unknown` events remain planned conservatively because they may have
reached the recipient; they are never rewritten as feedback or transcript.

## Recurring Desire Progress

`progress_policy.py` is a pure, deterministic policy for one narrow recovery
case: an explicitly allowlisted recurring Desire has reached a terminal
delivery outcome (`sent`, `suppressed`, or `delivery_unknown`). It preserves the
current Desire projection, proposes an open Progress revision, and schedules a
future review. It does not retry or resend the original event.

The policy expects these private mappings:

- Desire: `id`, positive `revision`, `status`, `current_state`, `next_step`,
  `gap`, and `actionability`;
- receipt: `event_id`, `desire_id`, positive `desire_revision`, and `status`;
- reconciled receipts additionally carry `progress_revision`, which must equal
  `desire_revision + 1`.

`generating` and `sending` are nonterminal and produce no proposal. Desires
outside the explicit allowlist, missing Desires, and non-open Desires are not
rearmed. Invalid identities, revisions, timestamps, intervals, or status values
fail closed.

`progress_reconciliation.py` owns no storage. A deployment adapter injects:

```text
read_desire(desire_id)
read_progress(progress_id)
append_progress(desire_id, event_id, proposal) -> new_revision
update_receipt(event_id, progress_revision) -> bool
```

`append_progress` must enforce `proposal.expected_revision` as an optimistic
compare-and-swap and translate a real CAS miss to `RevisionConflictError`. It
must persist `proposal.progress_id` unchanged. That ID is derived
deterministically as `aw_rearm_<sha256(event_id)>`, so recovery can ask
`read_progress` for the one Progress owned by that receipt.

After a successful append, the adapter stores the returned revision on the
receipt. `update_receipt` is a receipt-identity-aware compare-and-swap: an empty
marker may be set, the same marker is idempotent success, and a different
marker, missing receipt, or changed receipt identity returns `False`.

If the process stops between those operations, a later call repairs only the
receipt marker after `read_progress` returns a record whose `id`, `desire_id`,
`from_revision`, and `to_revision` exactly match the expected transition. An
adjacent Desire revision without that provenance may belong to unrelated work
and therefore fails closed. Any other revision drift also fails closed.

These helpers do not open files, invoke the CLI, call Hermes, schedule work, or
deliver messages. Production code still owns its receipt schema, transaction
boundaries, allowlist configuration, locking, and adapter-specific audit data.
