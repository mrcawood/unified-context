## Summary

Describe the change, the problem it solves, and any affected work package in `docs/ROADMAP.md`.

## Scope and safety

- [ ] Changes are limited to the approved scope and contain no unrelated edits.
- [ ] Source handles remain read-only, fail closed, and emit content-safe errors.
- [ ] Tests and fixtures use synthetic data only; no secrets, raw transcripts, personal identifiers, private hostnames, or absolute host paths are included.
- [ ] Docs, `CHANGELOG.md`, and `docs/ROADMAP.md` status notes are updated when needed.
- [ ] No generated build output, caches, or bytecode are included.

## Validation

List exact commands run and their results.

```text
ruff check .
python -m compileall -q src scripts
python scripts/scan_sanitized.py --source-tree .
python -m pytest -q
```

If an adapter or validation path changed, also note targeted tests and golden or sanitizer checks.

## Risks and rollback

Describe operational, compatibility, privacy, or migration risks and how to roll back. For destructive or irreversible actions, include explicit rollback steps.

## Operator or reviewer notes

Call out any open decision, source-format question, or follow-up work that remains.
