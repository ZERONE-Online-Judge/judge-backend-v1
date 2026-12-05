# Standalone Editor judging

`/api/editor/judge` is available only on the existing private Editor ingress.
It uses the publishing bridge HMAC, authenticated common account identity,
content hashes, nonce replay protection and TLS. It accepts no client URLs.

Migration `0047_editor_judge_runs` originally added independent Editor run
records. Current dispatch uses Core's shared queue, registered service routing
and catalog-aware node credentials/leases. Contest priority and remaining
Editor capacity follow the configured Core queue policy. No contest,
submission, score, staff permission or participant notification is created for an Editor run.

Snapshot format `zoj-editor-judge-v1` accepts batch standard I/O with the
22 active profiles in `app/judge_catalog.py`. Requests pin catalog ID, full
digest and runtime profile; all must match the assigned node. It provides
both test bundles and per-object fallback paths. Results retain the assigned
node, agent version and runtime identity. See `docs/submission-languages.md`
for admission, resource policy and immutable legacy submissions.

The Editor can request remaining tests after an observed first failure.
The server removes only that recorded test from immutable stored data.
Repeated operation IDs are idempotent; cancellation and expired leases
reject stale results. Dataset objects are reused across solutions and
subsets. Derived subset bundles are removed on completion. The notice
worker expires unfinished work after one hour and collects terminal work
older than 48 hours without deleting other runs' shared objects.

Deploy matching catalog-aware Core, agents and service APIs before enabling
new profiles. The existing Editor bridge key and private CA are reused.
A legacy agent cannot execute a new catalog merely because its language ID
matches. Editor stores durable user-facing results independently of
these short-lived dispatch records. The Editor repository provides the
manual `Physical Judge Integration Check` workflow for deployed testing.
