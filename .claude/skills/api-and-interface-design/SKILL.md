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
- **Sent twice:** `Idempotency-Key` is required, 400 without it. The same key returns the first refund; the same key with other input is refused
- **Size limit:** none (lists: page size, maximum and how to get the next page)
- **Existing callers:** new, nothing breaks
```

2. **Sent twice:** callers repeat a request after a timeout. An operation that creates something, moves money or sends a message needs an answer that prevents a second effect. In a new operation the key is required: an optional key does not protect the caller who forgets it.
3. **Size limit:** every list has a maximum from its first version. Adding one later breaks callers.
4. **Existing callers:** a removed, renamed or retyped field, a new required input, or a new meaning breaks them. Keep the old one working beside the new one, mark it deprecated, and put its removal under "Decisions" in the pull request. This also holds when a request says "rename". Only when the approved milestone itself says that the old one goes away, remove it.
5. Write one test for each error and for each of the lines "Sent twice", "Size limit" and "Existing callers" that is not `none`.

## Done when
- The code answers as the contract says, and each of those tests ran.
- The tests of the old contract still pass. Only a security fix or the approved milestone may change one, and the pull request names it.
