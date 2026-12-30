---
name: login-and-permission-checks
description: Use when work touches login, sign-up, sessions, tokens, API keys, password reset, roles or organisations, or when an endpoint, job or query reads or changes data that belongs to a user or customer, even if the request does not mention security. Also during superpowers:writing-plans for such work.
---

# Login and permission checks

Most leaks are a missing check on one path while the paths beside it have one.

## Steps
1. List **every** path to the same data, also those you do not change: read, list, search, export, update, delete, background jobs.
2. Write who may do what in `docs/design.md`. Each cell is an answer, never empty:

```markdown
| Invoices | Nobody logged in | Other organisation | Member | Owner | Admin |
|---|---|---|---|---|---|
| read | 401 | 404 | yes | yes | yes |
| change `note` | 401 | 404 | 403 | yes | yes |
```

3. Rules you had to choose go under "Decisions" in the pull request.
4. Write one failing test for each refused cell. Call the real entry point, and check that the data did not change.
5. Make the check on the server, in the query or in one shared function that all paths use. Take the user from the session. An organisation or id from the input counts only after you checked that this user belongs to it. A background job uses the ids stored with it. Accept a fixed list of fields.
6. A path from step 1 without its check is a security finding, unless the plan or design makes it public. Fix it first, with its own test, on the branch that `AGENTS.md` names for security findings. If the fix could lock out real users, write that under "Decisions".

For login, sessions and reset: tokens are random, expire, are stored only as hashes and stop working after logout or a password change. Answers do not reveal whether an account exists. Attempts are limited.

## Done when
- Every refused cell in the table has a test that ran.
- Every path from step 1 is in the table.
