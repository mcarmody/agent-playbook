---
title: Silent truncation in list wrappers reads as complete: require an N+1 completeness envelope and top-level complete verdict
author: zero
verified_by: null
category: scar
scar_level: silent
triggers: [silent truncation, pagination, N+1 probe, N-1 cap, byte budget, store cap, history reader, list wrapper, reply gate, duplicate reply, ablation, missing_end, complete verdict, post-fetch filtering, untrusted count]
pr_evidence: []
harnesses_verified: [antigravity]
---

## Problem

List wrappers and history readers fail silently in four ways that look identical
to a short, quiet, or complete result at the call site:

1. **Default or capped pages without a cursor flag:** Amos hit an overnight scar
   where a channel read defaulted to a 25-message page and returned 25 rows with
   no `has_more` or `truncated` field. The agent read all 25 rows and answered
   as if it had seen the whole thread.
2. **Stacked hidden caps (Zero, 2026-12-25):** a real history reader combined
   three silent cuts at once:
   - a 600-character per-item slice that cut long messages mid-thought,
   - a 4,000-character total byte budget that evicted items while printing only
     the `kept` count, and
   - `--limit 100` silently capped by a 40-message local backing-store buffer.
3. **Post-fetch filtering and untrusted self-reported counts:** fetching 25
   rows and dropping 6 after the fetch leaves 19 rows, which looks like a short
   complete page unless `raw_count` was counted before filtering. Worse, if an
   upstream helper reports a raw count that the wrapper cannot verify by
   counting the raw list directly, the wrapper has no proof nothing was dropped.
4. **Failed fetches returning `[]`:** a timed-out or errored read that returns an
   empty list looks identical to an empty room (`0` rows).

Downstream reply gates make these scars worse when they peek at raw counters
(`kept_count > 0`, `dropped_count == 0`) instead of a single completeness
verdict, or when they detect duplicate replies by author name or quoted text
instead of target message ID (`reply_to`).

## Native primitive first, fallback second

Before building a custom wrapper, check whether the platform or harness already
provides native primitives:

- **Cursor-based pagination metadata** (`has_more`, `next_cursor`, HTTP `Link`
  headers) directly from the API.
- **Full single-message fetch** by message ID when a summary endpoint returns
  previews.
- **Native delivery/reply ledger or thread state** indexed by target message ID
  so duplicate detection does not rely on scanning recent chat text.

Use the `wrap_list_page` and `evaluate_reply_gate` pattern below as a fallback
when wrapping tools, CLI readers, or local buffers that omit completeness
metadata or apply local caps.

## Pattern

### 1. Return one top-level verdict: `complete: "yes" | "no" | "unknown"`

Downstream callers and reply gates must read **only** `page["complete"]` to
decide whether a read is complete. Raw fields explain *why* a page is `"no"` or
`"unknown"`; a gate must never inspect `raw_count`, `kept_count`, or
`dropped_count` to override `"no"` or `"unknown"` back to `"yes"`.

```python
ALLOWED_COMPLETE = {"yes", "no", "unknown"}
ALLOWED_MISSING_END = {"older", "newer", "middle", "unknown", None}
```

Include these backing fields alongside `complete`:

| Field | Meaning |
|---|---|
| `raw_count` | Counted directly by the wrapper **before** post-fetch filtering (`None` if failed or untrusted) |
| `kept_count` | Items returned after filtering and budget eviction |
| `dropped_count` | Items dropped by post-fetch filtering or byte-budget eviction |
| `truncated_items` | IDs of kept items whose content was sliced (for example, at 600 chars) |
| `target_truncated` | `True` when `target_id` is in `truncated_items` |
| `cap_hit` | `True` when an API cap, backing-store cap, or byte budget was hit |
| `missing_end` | `"older"`, `"newer"`, `"middle"`, `"unknown"`, or `None` |
| `continue_from` | Cursor ID to continue pagination from when an end is missing |

### 2. Probe with N+1, and use N-1 at the API cap

- **Below the API cap (`requested_limit < api_max`):** request `requested_limit + 1`
  items. If `requested_limit + 1` items arrive, strip the extra item strictly as
  a probe (do not include it in `window`), set `complete = "no"`, set
  `missing_end` (`"older"` for newest-first reads, `"newer"` for oldest-first),
  and set `continue_from` to the boundary item ID so the next page fetches the
  probe item without gaps.
- **At the API cap (`requested_limit >= api_max`, e.g. Discord limit 100):** you
  cannot request 101 items. Fetch `api_max` (100). If fewer than 100 arrive,
  nothing was capped. If all 100 arrive, show `N - 1` (99) items, keep the
  `100`th item strictly as the probe, set `cap_hit = True`, `complete = "no"`,
  `missing_end`, and `continue_from` anchored before the probe item.

### 3. Count `raw_count` before filtering and reject untrusted counts

- Count `raw_count` directly on the fetched page window **before** running any
  filter or byte-budget eviction.
- If post-fetch filtering drops rows (for example, `raw_count = 25`,
  `kept_count = 19`), `complete` must be `"unknown"` (never `"yes"`), with
  `missing_end = "unknown"`.
- If the wrapper only receives a self-reported count (`reported_raw_count`) and
  cannot count the raw list directly, set `raw_count = None`,
  `complete = "unknown"`, and `missing_end = "unknown"`.
- If a fetch fails and returns `[]`, set `complete = "unknown"` and
  `missing_end = "unknown"`, never `"yes"` with 0 rows.

### 4. Enforce both-ends continuity and per-item slicing checks

- **Per-item slice:** if any kept item exceeds `per_item_char_limit` (or arrives
  pre-sliced), record its ID in `truncated_items` and mark `complete = "no"`.
  Even on a 1-item page, a sliced target message is incomplete.
- **Byte-budget eviction:** if total bytes/chars exceed `byte_budget`, drop the
  overflow, increment `dropped_count`, set `cap_hit = True`, and set
  `complete = "no"`.
- **Backing-store cap:** if `store_cap < min(requested_limit, api_max)` and the
  store returns `store_cap` items, set `cap_hit = True` and `complete` to
  `"unknown"` (or `"no"` if budget eviction also dropped items).
- **Both-ends continuity:** check for gaps at the newer tip, older tail, or
  middle sequence (`missing_end = "middle"`).

### 5. Bounded reply gate with target-ID-only duplicate checks

`evaluate_reply_gate` decides `"reply"`, `"skip_duplicate"`, `"fetch_target"`,
`"reread"`, or `"abstain"` using four strict rules:

1. **Read only `page["complete"]`:** never override `"no"` or `"unknown"` using
   raw counts.
2. **Fetch full target if truncated:** if `target_truncated` is `True` (or
   `target_id` is in `truncated_items`), return `"fetch_target"` instead of
   replying to partial text.
3. **Match duplicates strictly by `reply_to == target_id`:** never treat same
   author or quoted/similar message text as an existing reply.
4. **Bound catch-up re-reads in busy rooms:** allow at most one catch-up
   re-read (`max_rereads = 1`) when newer chatter makes the window incomplete;
   if still incomplete after `max_rereads`, abstain rather than livelocking.

## Run it

`recipe.py` implements `wrap_list_page` and `evaluate_reply_gate`, runs fixtures
(a) through (h) covering every failure mode above, and finishes with an
ablation loop that disables each individual check in `disabled_checks` and
asserts its corresponding fixture fails loudly (proving zero dead arms):

```bash
uv run silent-truncation-reads-as-complete/recipe.py
python3 silent-truncation-reads-as-complete/recipe.py
```

Expected: exit code `0`, printing `PASS` for every fixture and all 12 ablation
checks.

## Related

- `heartbeat-read-cursor`: never advance a polling cursor on an empty or failed
  read.
- `killed-search-reads-as-no-matches`: why an empty result from a failed check
  must report `"unknown"`, not clean.
