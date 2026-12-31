# Examples

Portable, synthetic examples for Unified Context. They contain no real data,
credentials, hostnames, or deployment paths.

- `config.example.json` — minimal config using the built-in `generic-v1`
  policy and the synthetic conformance fixtures.
- `config.full.example.json` — config with a data policy pack, restore-receipt
  selection, and a single Markdown KB source.
- `policy/` — policy pack (`example-v1.json`) and policy descriptor example.
- `reduction/` — ChatGPT and Gmail reduction rule packs, synthetic dry-run
  review artifact, and text-only enablement fragment.
- `raw_chatgpt/` — runbook and templates for reduced raw ChatGPT ingest.
- `archive/` — synthetic archive citation decision record.
- `session/` — session enablement settings and text-only enable/rollback
  fragments.
- `mcp_adapter/` — loopback MCP adapter config, token template, client
  snippets, and a service unit template.
- `adapter_skeleton/` — installable synthetic adapter wiring skeleton.
- `validation/` — synthetic golden set and benchmark query examples.

Copy any example outside the repository before adding deployment-specific
values.

## Restore receipts

`config.full.example.json` sets `restore_receipt_selection: "latest_valid"`
and a placeholder `restore_receipts_dir` (`../restore-receipts`, resolved
relative to the config file) so a scheduled `ops index-cycle` can reach the
restore-receipt gate once you create and populate that private directory.

Before enabling `latest_valid` selection:

1. Point `restore_receipts_dir` at an operator-owned directory outside all
   source roots and create it with mode `0700`. Receipt files are written
   `0600`.
2. Create a private HMAC key file (mode `0600`/`0400`) and set
   `restore_receipt_key_file` to its path. The key is optional but is
   required for adversarial-write protection: without a key, receipts use a
   deterministic `sha256:` canonical digest that detects field tampering but
   does not authenticate against someone who can rewrite the directory and
   recompute the digest.

Both paths are validated by config loading: `restore_receipts_dir` must be a
private non-group/world-writable directory outside source roots when present,
and `restore_receipt_key_file` must exist with `0600`/`0400` permissions. The
key file is never committed to git.
