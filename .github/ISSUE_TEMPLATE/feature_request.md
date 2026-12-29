---
name: Feature or adapter request
about: Propose a capability, adapter, documentation, or validation improvement
title: "[feature] "
labels: enhancement
assignees: ""
---

## Goal

What problem should this solve, and for which deployment or workflow?

## Proposed scope

Describe the proposed behavior, affected connector or adapter, screening or validation implications, and the work package in `docs/ROADMAP.md` if applicable. For a new first-party adapter, name the source harness, candidate read-only artifact, supported version, record projection, and exclusions.

## Safety and data boundary

Explain how the proposal stays read-only, content-safe, and fail-closed. List synthetic fixtures or validation checks you expect. Do not include real data, secrets, or private host details.

## Alternatives

Describe alternatives considered or why the current adapters and workflows are insufficient.

## Acceptance criteria

- [ ] Behavior and error handling are specified.
- [ ] Tests use synthetic fixtures only.
- [ ] Documentation and changelog updates are identified.
- [ ] Any operator decision or source-format decision is called out.
