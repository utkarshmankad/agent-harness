---
name: api-and-interface-design
description: Use when adding or changing something other code or customers call, such as a REST or GraphQL endpoint, webhook, event, command line, file format or public library function, and when renaming, removing or retyping a field. Also before and during superpowers:writing-plans for such work.
---

# API and interface design

Callers build on whatever you ship, so the contract comes before the code.

## Steps
1. Write the contract in `docs/design.md` before the first test. One block for each operation, with every line filled in, `none` included:

```markdown
### POST /refunds
- **Caller and permission:** customer's server, own organisation only
- **Input:** `payment_id`, `amount` (integer cents, 1 or more). Unknown fields are refused
- **Result:** 201 with the refund
- **Errors:** 400 invalid input, 401, 404 unknown payment, 409 already refunded. Same body shape everywhere
- **Sent twice:** same `Idempotency-Key` returns the first refund; same key with other input is refused
- **Size limit:** none (lists: page size, maximum and how to get the next page)
- **Existing callers:** new, nothing breaks
```

2. **Sent twice:** callers repeat a request after a timeout. An operation that creates something, moves money or sends a message needs an answer that prevents a second effect.
3. **Size limit:** every list has a maximum from its first version. Adding one later breaks callers.
4. **Existing callers:** a removed, renamed or retyped field, a new required input, or a new meaning breaks them. Keep the old one working beside the new one, mark it deprecated, and put its removal under "Decisions" in the pull request. This also holds when the request says "rename": the owner decides about removal, after the callers have moved.
5. Write one test for each error and for each of the lines "Sent twice", "Size limit" and "Existing callers" that is not `none`.

## Done when
- The code answers as the contract says, and each of those tests ran.
- The tests of the old contract still pass, unchanged.
