# Security policy

## Reporting a vulnerability

Do not open a public issue containing secrets, credentials, personal data, or exploit details. Report security issues privately to the repository owner through GitHub private vulnerability reporting or a private security advisory for `mrcawood/unified-context` when available.

Include the affected version or commit, the component (core, connector, adapter, MCP transport, storage, or validation tooling), reproduction steps using synthetic data, and the impact. Do not include live tokens, personal transcripts, database dumps, or private host details. Redact values before sharing logs.

## Scope and security contract

The security contract for the runtime and adapter-local controls is documented in [`docs/SECURITY.md`](docs/SECURITY.md). Adapter read-only, containment, screening, provenance, and fail-closed requirements are in [`docs/ADAPTER-AUTHORING.md`](docs/ADAPTER-AUTHORING.md). Deployment security checks and canary guidance are in [`docs/DEPLOYMENT-VALIDATION.md`](docs/DEPLOYMENT-VALIDATION.md).

Synthetic fixtures are required for tests, issues, and reproduction cases. Never copy real session transcripts, raw exports, credentials, or personal data into the repository.
