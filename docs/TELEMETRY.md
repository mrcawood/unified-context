# Telemetry event log and soak status

The telemetry subsystem is a local, content-free event history for retrieval,
index lifecycle, golden evaluations, and operations events.  It is disabled by
default and is portable across deployments.  SQLite in WAL mode is the core
store.  A deployment may add another sink later without changing event
contracts.

## Event model

Every event is a strict JSON object with schema version `1.0.0`.  Unknown keys,
overlong values, free-text fields, paths, URIs, and secret-shaped values are
rejected.

Envelope fields:

- `schema_version`: `1.0.0`
- `event_id`: lowercase UUID, unique per event
- `event_type`: `retrieval`, `index`, `evaluation`, or `ops`
- `ts`: UTC ISO 8601 timestamp with timezone
- `epoch_id`: open steady-state epoch id at write time, or null
- `build_id`: active generation id when applicable
- `policy_fingerprint`, `config_fingerprint`: optional 64-character lowercase hex
- `key_id`: HMAC key id when `query_fingerprint` is present, else null
- `status`: bounded status value
- `error_code`: bounded error code or null

Event-specific fields are allowlisted per family:

- Retrieval: `client`, `tool`, `outcome`, `silo`, `route`, `route_policy`,
  `verbosity`, `limit`, `query_fingerprint`, `latency_ms`, `cache_state`,
  `degraded`, `result_count`, `strength_summary`, and
  `source_instance_count`.
- Index: `action`, `cycle_id`, `duration_ms`, `document_count`, `chunk_count`,
  `source_count`, `activated`, and `pruned_count`.
- Evaluation: `run_id`, `golden_id`, `golden_status`, `mode`, `route_policy`,
  `scale_label`, `production_claim`, `target_chunks`, `actual_chunks`,
  `scale_satisfied`, `comparable_declared_count`, `comparable_executed`,
  `queries_executed`, `degraded_queries`, `gate_status`, `gate_checks`,
  `recall_at_10`, `ndcg_at_10`, `precision_at_10`, `latency_p95_ms`,
  `leak_count`, and `negative_false_positive_rate`.
- Ops: `action`, `duration_ms`, `receipt_fingerprint`, and
  `artifact_fingerprint`.

Evaluation detail rows live in `telemetry_eval_query` and allow only `query_id`,
`status`, `route_reason_code`, `warning_codes`, `matched_expected`,
`first_relevant_rank`, `recall_at_10`, `ndcg_at_10`, and `latency_ms`.
Warning codes and route reason codes are bounded allowlists.  There is no free
text note, error message, query text, document title, URI, path, or result body
field.

## Configuration

Add a validated `telemetry` block to the core config:

```json
{
  "telemetry": {
    "enabled": false,
    "path": "<data-dir>/telemetry/events.db",
    "queue_size": 2048,
    "batch_size": 100,
    "flush_seconds": 2.0,
    "detail_retention_days": 30,
    "evaluation_retention_days": 730,
    "rollup_retention_days": 365,
    "max_detail_bytes": 536870912,
    "probe_min_chunks": null,
    "key_file": "<config-dir>/telemetry-key.json"
  }
}
```

`telemetry.path` is required when telemetry is enabled.  Relative paths resolve
against the config file.  `key_file` may name a private key file or use an
`env:NAME` reference.  Telemetry settings are excluded from retrieval and index
`config_fingerprint` values and candidate cache keys, so changing telemetry
settings does not invalidate retrieval cache entries or active index policy
identity.

## HMAC query fingerprints

Query fingerprints use HMAC-SHA256 over normalized query text (NFKC, casefold,
and collapsed whitespace).  Fingerprints are only written when a key is loaded.
The `key_id` accompanies every fingerprint.

A key file must be a private regular non-symlink file with no group or world
permission bits and contain 32 bytes of key material as raw bytes, hex, or
base64.  A JSON key ring may hold an active key id plus historical key ids for
rotation:

```json
{
  "active": "key-current",
  "keys": {
    "key-current": "<hex or base64 32-byte key>",
    "key-previous": "<hex or base64 32-byte key>"
  }
}
```

Raw key files derive a stable `key-<digest-prefix>` id.  If telemetry is enabled
and the configured key file is missing, unreadable, unsafe, or invalid, the sink
stays disabled with a visible health code and retrieval continues without
fingerprints or raw query fallback.

## Write path

- `NullTelemetrySink` is the default when telemetry is disabled.
- Retrieval calls `record_retrieval_event`, which validates the event and places
  it on a bounded in-memory queue.  A background worker flushes batches of
  `batch_size` events or after `flush_seconds`.  Queue overflow drops the new
  event and increments the drop counter.  Write failures increment the failure
  counter.  Retrieval continues in both cases.
- Index and ops events use a synchronous single-event write.  Failure is
  reported through counters and the event is not stored; the caller continues.
- Evaluation events use `write_evaluation`, a synchronous transaction that
  stores the aggregate event and optional per-query rows from one connection.
  A failed write raises `TelemetryWriteError` (or `TelemetryDisabledError` when
  telemetry is disabled and the write is required) so golden and soak runs fail
  closed.  Success is verified by reading the event id back before returning.

SQLite uses WAL mode, `synchronous=NORMAL`, explicit `BEGIN IMMEDIATE`
transactions, and a short `busy_timeout`.  Multiple processes may write; async
retrieval batches fail open while evaluation writes fail closed on contention.
Counter persistence is best effort in `telemetry_meta`.

## Storage schema

The event log database schema is independent of the index storage schema:

- `telemetry_event`: retrieval, index, evaluation, and ops events
- `telemetry_eval_query`: per-query evaluation metrics
- `telemetry_epoch`: open and closed soak epoch rules
- `telemetry_soak_day`: durable per-epoch day summaries
- `telemetry_daily_rollup`: daily aggregates by event family and build
- `telemetry_meta`: schema version, counters, retention state

Indexes cover `(ts)`, `(event_type, ts)`, `(epoch_id, event_type, ts)`,
`(build_id, ts)`, and `(epoch_id, day)`.  Only one epoch may be open.

## CLI

```bash
unified-context-core telemetry status --config <config.json> --json
unified-context-core telemetry summary --config <config.json> --json
unified-context-core telemetry rollup --config <config.json> --day <YYYY-MM-DD> --json
unified-context-core telemetry prune --config <config.json> --json
unified-context-core telemetry epoch start --config <config.json> \
  --label <token> --build-id <build-id> --golden-id <golden-id> \
  --golden-status PROVISIONAL --mode hybrid \
  --route-policy lexical_first_hybrid_conceptual \
  --target-chunks <n> --required-comparable-count <n> --json
unified-context-core telemetry epoch close --config <config.json> --epoch current --json
unified-context-core telemetry epoch list --config <config.json> --json
unified-context-core telemetry import-legacy --config <config.json> \
  --dual-run-log <DUAL_RUN_LOG_JSONL> --epoch-id pre-steady-state --json
unified-context-core telemetry soak-status --config <config.json> --epoch current --json
unified-context-core telemetry export-prometheus --config <config.json> \
  --output <PROMETHEUS_TEXTFILE_DIR>/uc-telemetry.prom --json
```

`--db <path>` overrides the configured database path.  `soak-status` accepts
`--epoch current` for the open epoch or `--epoch <id>` for historical closed
epochs.  `telemetry epoch import-legacy` is an equivalent form of
`telemetry import-legacy` (alias `telemetry backfill-legacy`).
`export-prometheus` accepts `--epoch latest` (default, open epoch else most
recently started epoch), `--epoch current`, or `--epoch <id>`; its output path
is required and must not be a symlink.

## Legacy dual-run ledger import

`telemetry import-legacy` reads an existing dual-run JSONL ledger read-only and
stores its rows as individual evaluation events in a closed historical epoch
(default id and label `pre-steady-state`).  The imported epoch is marked
`soak_credit: false` and `eligible_for_new_soak_credit: false`.  It remains
queryable through `soak-status --epoch pre-steady-state` for historical review,
including derived soak-day rows, but it cannot add days or queries to a new
open epoch.  The source ledger is never modified or appended to by the import
path.  `golden dual-run-status` and the legacy `--dual-run-log` readiness input
remain available for pre-telemetry evidence and rollback only.

## Soak eligibility

`telemetry.soak_status` and `evaluate_soak_eligibility` apply the same rules.
An evaluation event is eligible for an epoch only when all of these hold:

- `gate_status` is `PASS`
- `golden_id` equals the epoch golden id
- `golden_status` is `PROVISIONAL` or `FROZEN` (never `SEED`), and meets the
  epoch required status
- `mode` and `route_policy` match the epoch
- `scale_label` is `production`; `synthetic`, `unknown`, and `derived` are
  excluded from steady-state soak credit
- `production_claim` and `scale_satisfied` are true when required by the epoch
- `comparable_declared_count` meets the epoch requirement and
  `comparable_executed` equals `comparable_declared_count`
- `degraded_queries` is zero for hybrid and lexical-first modes
- `build_id` equals the epoch `steady_state_build_id`

Closed epochs are queried by stored epoch row and remain queryable after detail
pruning.  Soak status reports counts for pass, fail, excluded, synthetic,
golden-status, scale-mismatch, and build-mismatch runs, first and last run
timestamps, recent golden metrics, live retrieval rollups, and telemetry health
(write failures, drops, truncation, and epoch completeness).  The query reports
thresholds as data and does not change retirement state.  A closed
pre-steady-state imported epoch reports its historical days and queries but
carries `soak_credit: false` and `eligible_for_new_soak: false`.

## Retirement readiness input

`ops retirement-readiness` accepts `--telemetry-db <path> --epoch <id>` to
derive the shadow gate from individual evaluation event rows for that epoch.
It loads the stored epoch row and re-applies the shared eligibility function;
it does not accept self-asserted soak totals.  The readiness report records the
telemetry database path, epoch id and state, build id, event source hash,
watermark, and eligibility counts.  The six readiness gates are unchanged.

`--dual-run-log` and `--telemetry-db` are mutually exclusive; supplying both
is rejected with `MIXED_SHADOW_EVIDENCE_INPUTS`.  `--epoch` requires
`--telemetry-db`, and `--telemetry-db` requires `--epoch`.  A closed epoch can
be supplied explicitly for historical review; a closed pre-steady-state epoch
marked ineligible for soak credit does not satisfy the shadow gate.  Legacy
`--dual-run-log` remains supported only for old evidence and rollback.

## Retention and rollups

- Retrieval detail: retain `detail_retention_days` (default 30) and cap total
  retrieval detail bytes at `max_detail_bytes` (default 512 MiB).  The byte cap
  prunes oldest retrieval detail first, records `detail_truncated`, and reports
  the retained span.
- Evaluation runs and per-query rows: retain `evaluation_retention_days`
  (default 730).  These rows are exempt from the detail byte cap.
- `telemetry_daily_rollup`: retain `rollup_retention_days` (default 365).
- `telemetry_soak_day` and epoch rows are never pruned automatically.

Rollup and soak-day derivation is idempotent per day: re-running replaces that
day's derived rows.  Rollup percentiles use nearest-rank p50 and p95 over
retrieval `latency_ms`.  Error rate counts error and timeout status or outcome;
degraded rate counts degraded status or the retrieval degraded flag; cache hit
ratio is hits divided by hits, misses, and partial states; route counts map
bounded route values to counts.  Golden metrics are averages over non-null
evaluation event fields, with leak counts summed.  Drop and write-failure
counters for a day are stored in a `telemetry` family row.

## Prometheus export

```bash
unified-context-core telemetry export-prometheus \
  --config <config.json> \
  --output <PROMETHEUS_TEXTFILE_DIR>/uc-telemetry.prom \
  --json
```

The exporter reads derived `telemetry_daily_rollup` rows, store counters,
configured retention and quota settings, and the selected soak epoch status.  It
renders deterministic Prometheus text and writes it atomically through a
same-directory temporary file, `fsync`, mode `0644`, and `os.replace`, matching
the existing ops metrics exporter pattern.  The output file and its parent
directory must not be symlinks.  A missing or corrupt telemetry database,
invalid config, unsafe label token, or write error fails closed with exit code 2
and never leaves a partial output file or overwrites an existing output on a
failed read.  The command is read-only against telemetry state; run
`telemetry rollup` first for the day being exported.

Metric families and semantics:

- `uc_telemetry_events_total`: counter of events in retained daily rollups,
  labelled by `event_family` and `build_id` (empty build ids use `none`).
- `uc_telemetry_write_failures_total`, `uc_telemetry_dropped_total`: store
  counters for failed telemetry writes and dropped retrieval queue events.
- `uc_retrieval_latency_p50_ms`, `uc_retrieval_latency_p95_ms`,
  `uc_retrieval_error_rate`, `uc_retrieval_degraded_rate`,
  `uc_cache_hit_ratio`, `uc_retrieval_route_total`: latest rollup day retrieval
  gauges and route counter, labelled by `day` and `build_id`.  Rates divide
  rollup counts; cache hit ratio uses the rollup cache hit ratio.
- `uc_golden_eval_recall_at_10`, `uc_golden_eval_ndcg_at_10`,
  `uc_golden_eval_precision_at_10`, `uc_golden_eval_latency_p95_ms`,
  `uc_golden_eval_leak_count`,
  `uc_golden_eval_negative_false_positive_rate`, `uc_golden_eval_runs_total`,
  `uc_golden_eval_pass_total`, `uc_golden_eval_fail_total`: latest rollup day
  evaluation metrics, labelled by `day` and `build_id`.
- `uc_telemetry_soak_eligible_days`, `uc_telemetry_soak_eligible_runs`,
  `uc_telemetry_soak_total_runs`,
  `uc_telemetry_soak_eligible_comparable_queries`,
  `uc_telemetry_soak_queries_executed`, `uc_telemetry_soak_runs_total`,
  `uc_telemetry_soak_credit`, `uc_telemetry_soak_eligible_for_new_soak`,
  `uc_telemetry_soak_required_comparable_count`,
  `uc_telemetry_soak_epoch_complete`: selected epoch soak status, labelled with
  `epoch_id`, `build_id`, and `state`; `uc_telemetry_soak_runs_total` adds a
  `category` label for pass, fail, eligible, and exclusion counts.
- `uc_quota_detail_bytes`, `uc_quota_detail_bytes_limit`,
  `uc_quota_detail_retention_days`, `uc_quota_evaluation_retention_days`,
  `uc_quota_rollup_retention_days`, `uc_quota_detail_truncated`: retention and
  quota state derived from config and stored counters.
- `uc_telemetry_rollup_days`, `uc_telemetry_rollup_rows`: retained rollup shape.

Labels are validated as bounded Prometheus tokens before rendering; values that
do not match the safe token set fail closed.  The exposition contains only
metric names, bounded labels, numeric values, and HELP/TYPE lines.  It never
contains query text, query fingerprints, key ids, event ids, run ids, tool
labels, client labels, config or database paths, or secrets.  An empty store
still emits every family with zero defaults and `none` labels.

Core does not install a service or timer.  A deployment may invoke this CLI from
a one-shot systemd service and timer that writes into the node-exporter textfile
collector directory it has configured, for example
`<PROMETHEUS_TEXTFILE_DIR>/uc-telemetry.prom`.  Keep that path distinct from the
existing ops metrics exporter output path.

## Historical comparison examples

Derive a day before comparing it.  Re-deriving a day replaces that day's rollup
and soak-day rows, so historical comparisons are stable for unchanged events.

```bash
unified-context-core telemetry rollup --config <config.json> --day 2026-12-27 --json
unified-context-core telemetry rollup --config <config.json> --day 2026-12-28 --json
```

Query a closed historical epoch directly; `source` is `events`, `soak_day`, or
`events+soak_day` so an operator can see which durable layer answered:

```bash
unified-context-core telemetry soak-status --config <config.json> \
  --epoch <historical-epoch-id> --json \
  | jq '{epoch_id, historical, source, eligible_days, eligible_comparable_queries,
         counts, first_run, last_run, retention_health: .telemetry_health}'
```

Closed epochs remain queryable after retrieval detail and daily rollup pruning
because `telemetry_soak_day` and `telemetry_epoch` rows are never pruned
automatically.  Default retention keeps 30 days of retrieval detail, 730 days of
evaluation runs and soak-day rows, and 365 days of daily rollups.  After detail
and rollup retention pruning removes old rows, `soak-status --epoch <id>` still
reports historical days and comparable queries from soak-day rows with
`source: "soak_day"`, and `export-prometheus --epoch <id>` still exports the
epoch gauges.

## Grafana query notes

The textfile exposition is a snapshot designed for existing Prometheus and
Grafana consumers, not a new dashboard product.  Useful PromQL examples:

```promql
# Latest rollup day retrieval latency and health by build.
uc_retrieval_latency_p95_ms
uc_retrieval_latency_p50_ms
uc_retrieval_error_rate
uc_retrieval_degraded_rate
uc_cache_hit_ratio

# Retained event totals by family.
sum by (event_family) (uc_telemetry_events_total)

# Selected epoch soak progress and health.
uc_telemetry_soak_eligible_days
uc_telemetry_soak_eligible_comparable_queries
uc_telemetry_soak_epoch_complete
max by (epoch_id) (uc_telemetry_soak_credit)

# Golden quality and telemetry loss.
uc_golden_eval_recall_at_10
uc_golden_eval_ndcg_at_10
uc_golden_eval_latency_p95_ms
uc_telemetry_write_failures_total
uc_telemetry_dropped_total

# Retrieval detail cap usage ratio.
uc_quota_detail_bytes / uc_quota_detail_bytes_limit
```

Notes for dashboard and alert panels:

- Filter epochs with `{epoch_id="<epoch-id>"}` and builds with
  `{build_id="<build-id>"}`.  Do not filter on query, client, or session data;
  those labels do not exist.
- Retrieval and golden gauges carry a `day` label for the latest derived rollup
  day.  Prometheus keeps prior day series in its time series database, but the
  textfile collector exposes only the current latest day per scrape; use the
  rollup CLI or exported JSON reports when exact offline comparison is needed.
- `uc_telemetry_soak_epoch_complete` is `1` only when write failures, drops, and
  detail truncation are all clear; pair it with the failure and drop counters
  rather than treating `1` as a retirement decision.
- The global failure and drop counters are cumulative snapshots.  Use
  `uc_telemetry_soak_epoch_complete` or the store counters for gating, and use
  Grafana range views for trend display rather than depending on `rate()` at
  low traffic.
- The exporter writes text only.  Prometheus scrape configuration and Grafana
  datasource or dashboard provisioning belong to the deployment and are not
  changed by this repository.

## Acceptance measurement

`scripts/measure_telemetry_rollup.py` runs a synthetic rollup and prune
benchmark entirely in a temporary directory, using no live telemetry database,
service, index, or host path.  Run it from the repository root with the core
package importable:

```bash
python scripts/measure_telemetry_rollup.py --days 3 --events-per-day 2000
```

The JSON output reports write throughput, rollup seconds and row counts,
soak-day row counts, prune seconds and deleted counts, `soak_days_preserved`,
and temporary database bytes.  Use `--days` and `--events-per-day` to scale to
representative traffic before enabling the exporter in production.

## Integration points

Event writers live in `unified_context_core.telemetry.writers` and reuse the
existing content-free audit path and command reports.

- Adapter tool calls: `StructuredAuditLog` is the single source for MCP
  tool-call events. Its sanitized audit record (`client_id`, `tool`, `outcome`,
  `error_code`, `latency_ms`, `source_instances`, `timestamp`,
  `index_build_id`, optional `silo`) is mapped to one retrieval event per
  tool call. The JSONL audit file remains an optional export. The adapter
  owns one long-lived sink and closes it on runtime shutdown.
- CLI `search`: one content-free retrieval event (`tool=cli_search`,
  `client=cli`) is emitted and flushed before the short-lived command exits.
  Raw query text is never stored; it is used only transiently for the keyed
  HMAC fingerprint when a key ring is configured.
- Golden `run`: when telemetry is enabled, one aggregate evaluation event and
  per-query rows are written synchronously through the fail-closed writer.
  The golden command verifies the returned event id is persisted before
  writing output, dual-run JSONL export, or metrics; a telemetry failure exits
  nonzero and produces no PASS report/output. Telemetry disabled keeps the
  previous behavior unchanged.
- Index paths: `index build` emits `build_start` and `build_finish`,
  `index validate` emits `validate`, `index activate` and `index rollback`
  emit `activate`/`rollback`, `index prune` emits `prune`, and
  `ops index-cycle` emits `index_cycle`. Writes are synchronous; failure is
  counted and never fails the index operation.
- Ops paths: backup (`backup`, `backup_stage`, `backup_tag`), restore drill
  (`restore_drill`), deletion canary (`deletion_canary`), and session
  enablement gates/approval/apply/rollback (`session_enablement`) emit
  synchronous ops events when the relevant command has a telemetry-enabled
  config. Commands without a config argument accept an optional `--config` for
  telemetry wiring. Ops writes are fail-open with failure counters.

## Writable paths and units

Telemetry is created under the configured `telemetry.path`. For systemd user
units that set `ProtectSystem=strict`, keep the telemetry database inside an
existing `ReadWritePaths` entry (for example the unified-context data
directory) or add only the telemetry directory to `ReadWritePaths`. The
adapter unit template does not broaden filesystem access; deployment config
must place `telemetry.path` inside the adapter's existing writable data path.
Do not add a new always-running telemetry service.

## Portability and privacy

Core code and documentation contain no deployment host names or absolute
deployment paths.  Telemetry files stay outside git and use private permissions.
Do not add telemetry to source dumps or backup staging unless the operator
explicitly requests it.  Rollup exports are compact and content-free.
