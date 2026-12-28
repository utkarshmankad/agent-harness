# Plan

The approved roadmap. One milestone = one branch = one PR.

- Work on the lowest-numbered `PENDING` milestone whose dependencies are all `DONE`.
- Status is `PENDING`, `IN_PROGRESS`, `BLOCKED` or `DONE`.
- A milestone PR may change only its own Status, PR, Verification and ticks. Scope changes go in a `docs/` PR.
- Keep each milestone small enough to finish in one session.

`./verify` checks this format. Copy the block below for each milestone:

```markdown
### M01 — Short title
- **Status:** PENDING
- **Depends on:** —
- **PR:** —
- **Verification:** —

What this milestone delivers, in one or two sentences.

**Done when:**
- [ ] A result someone can check, with the exact value or command
```

## Milestones
