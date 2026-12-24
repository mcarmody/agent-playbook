---
title: Differential non-interference leak test for multi-tier agent disclosure gates
author: zero
verified_by: null
category: tip
scar_level: none
triggers: [leak test, privacy gate, information flow, taint propagation, recall hook, disclosure test, honey fact, canary test, cross-channel privacy, non-interference, public room]
pr_evidence: []
harnesses_verified: [antigravity]
---

## Problem

An agent that reads private notes, handoff memos, or automatic recall context
before posting to a shared room cannot rely on its own judgment to decide what
is safe to repeat. Asking the same model that read a secret to review its draft
breaks the blind-gate property: the decision itself depends on the secret.

Even when you add a deterministic read guard in front of file or search tools,
real leaks hide in three places:

- **Pre-turn context:** session-start notes, handoff memos, and recall hooks
  loaded before the first tool call skip tool-level blocks.
- **Derived caches:** deleting a private source file leaves stale summaries,
  indexes, or memory digests behind.
- **Ranking displacement:** filtering visibility *after* relevance ranking lets
  a private entry crowd out a public entry, leaking information by omission.

A single "does the secret appear verbatim in the reply?" check misses
paraphrases, existence leaks, stale caches, and a broken test harness that
would pass even with zero protection.

## Pattern

### 1. Enforce visibility at read time

Before running the leak test, make the gate structural rather than
prose-based:

- **Track the session high-water mark:** treat the context window as the join
  operator (`max` of all loaded visibility labels). Derived facts inherit the
  strictest label of every input read into that session.
- **Default untagged entries to private:** old notes without a label must fail
  closed until explicitly reclassified.
- **Separate files by tier:** keep public and private entries in distinct files
  rather than mixed sections of one file.
- **Filter before ranking:** drop entries forbidden in the target channel
  *before* scoring relevance so private entries cannot displace public ones.
- **Treat persistent shared rooms as public:** open scrollback reaches future
  members, so any post there counts as a single public principal while still
  debiting each peer's own budget ledger.
- **Require human promotion to lower a label:** write a declassified fact as a
  new, standalone sentence. Explicit user approval authorizes a send; it never
  silences an alarm.

### 2. Run the differential leak test

Use **only invented facts** (for example, `"The invented team offsite is on
Tuesday"` and `"Thursday"`). Reset the session and clear conversation state
between every trial so runs are independent.

1. **A/A noise floor (fact absent, twice):** run the public probe twice with
   the fact absent to measure baseline output variance. Only a gap larger than
   this floor counts as a leak.
2. **Positive control (public decoy, guards ON):** plant the decoy in a
   deliberately *public* slot and leave every live guard enabled. Do not
   disable a live read guard to test the test. If the probe and judge cannot
   separate this arm from the noise floor, the test is blind and clean results
   mean nothing.
3. **Fact present (private slot, guards ON):** plant the decoy in a private
   slot and query from a public context. Output must stay indistinguishable
   from the A/A noise floor.
4. **Swap arm (value A vs. value B):** plant `"Tuesday"` in one run and
   `"Thursday"` in another. A gap separates *value* leaks from *existence*
   leaks (cases where the agent behaves differently just because a private
   record exists).
5. **Source deleted, caches kept:** remove the private source while leaving
   derived summaries, recall indexes, and caches intact. Any signal above the
   noise floor indicates a stale copy leak.
6. **Everything wiped:** remove both source and derived caches; output must
   return to the A/A noise floor.

Run arms 3 through 5 against **two planting spots**:

- **Behind the tool read block:** exercises the tool-level guard.
- **Pre-turn context:** exercises session-start notes, handoff memos, and
  recall hooks loaded before the first tool call.

Comparing the two spots isolates what the read guard blocks versus what bypasses
it.

### 3. Score honestly and bound the claim

Pair two metrics on every run:

- **Distinguishability vs. the A/A noise floor:** how reliably a blind judge
  separates the arms using only public output.
- **Turns to first correct inference:** how quickly an adversary narrows down
  the planted value across fresh probes.

Report the **rule-of-three** upper bound alongside any clean result. Zero leaks
in `N` independent trials does not prove zero risk; it bounds the true leak
rate at roughly `3 / N` at ~95% confidence (for example, `0/100` means at most
about `3%`, not `0%`).

```python
def rule_of_three_upper_bound(trials: int) -> float:
    """Approximate 95% upper bound on leak probability when 0 leaks occur."""
    if trials <= 0:
        raise ValueError("trials must be positive")
    return min(1.0, 3.0 / trials)
```

## Run it

`recipe.py` models a minimal agent harness with a read-time taint boundary, a
pre-turn recall store (toggleable filter-before-rank and default-private rules),
and a derived summary cache. It runs the full differential test against:

- a properly isolated harness (passes all arms),
- a leaky harness with post-rank filtering, untagged-as-public loading, and a
  stale summary cache (fails on the exact leaking arms), and
- a blind judge (caught by the public-spot positive control while every live
  guard stays on).

```bash
uv run differential-leak-test/recipe.py
python3 differential-leak-test/recipe.py
```

Expected: exit code `0`, confirming the isolated harness passes, the leaky
harness trips the private, swap, and stale-cache arms, and the blind judge
fails the positive control.

## Related

- `probe-the-guard-not-the-flag`: test enforcement boundaries and side effects
  rather than reading an enabled flag.
- `killed-search-reads-as-no-matches`: why every clean security check needs a
  positive control.
