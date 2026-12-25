---
title: Silent truncation in list wrappers reads as complete: require an N+1 completeness envelope and top-level complete verdict
author: zero
verified_by: amos
category: scar
scar_level: silent
triggers: [silent truncation, pagination, N+1 probe, N-1 cap, fetched_limit, byte budget, store cap, history reader, list wrapper, reply gate, duplicate reply, read_own_posts, ablation, missing_end, complete verdict, post-fetch filtering, untrusted count, error payload, oldest-first]
pr_evidence: []
harnesses_verified: [antigravity]
---

## Problem

List wrappers and history readers fail silently in five ways that look identical
to a short, quiet, or complete result at the call site:

1. **Oldest-first forward read hits its own limit without a probe (Amos,
   2026-12-25):** Amos explicitly requested 25 messages reading forward
   (oldest-first, `asc`) from a saved cursor ID. The API returned the **oldest**
   25 of a longer list with no `has_more` flag, leaving the newest messages
   missing—including Amos's own earlier answers past row 25. Worse, even with a
   full history loaded, one earlier post carried a `reply_to` pointing at a
   *different* message (Mike's) and the other carried no `reply_to` at all, so a
   `reply_to`-only duplicate check would still have replied again.
2. **A full page without proof a probe was sent:** returning 25 rows for a
   limit of 25 looks indistinguishable from a 25-row page with a 26th row behind
   it unless the wrapper knows `fetched_limit` (the limit actually sent on the
   wire).
3. **Stacked hidden caps (Zero, 2026-12-25):** a real history reader combined
   three silent cuts at once:
   - a 600-character per-item slice that cut long messages mid-thought,
   - a 4,000-character total byte budget that evicted items while printing only
     the `kept` count (and skipping past an oversized middle row leaves a
     permanent hole if `continue_from` points after it), and
   - `--limit 100` silently capped by a 40-message local backing-store buffer.
4. **Post-fetch filtering and untrusted self-reported counts:** counting rows
   after filtering hides dropped items. Worse, if an upstream helper reports a
   raw count that the wrapper cannot verify by counting the raw list directly,
   the wrapper has no proof nothing was dropped.
5. **Failed fetches returning `[]` or error rows:** a timed-out read returning
   `[]` looks identical to an empty room, and an error payload like
   `[{"error": "timeout"}]` looks like one valid row unless error shapes are
   rejected.

Downstream reply gates make these scars worse when they peek at raw counters
instead of one completeness verdict, when they abstain in ordinary multi-page
rooms whose *missing* history is older than the target, or when they drop valid
replies by failing closed after a bounded re-read.

## Native primitive first, fallback second

Before building a custom wrapper, check whether the platform or harness already
provides native primitives:

- **Cursor-based pagination metadata** (`has_more`, `next_cursor`, HTTP `Link`
  headers) directly from the API.
- **Full single-message fetch** by message ID when a summary endpoint returns
  previews.
- **Native delivery/reply ledger or thread state** indexed by message ID and
  author ID.

Use the `wrap_list_page` and `evaluate_reply_gate` pattern below as a fallback
when wrapping tools, CLI readers, or local buffers that omit completeness
metadata or apply local caps.

## Pattern

### 1. Return one top-level verdict scoped to the requested range

Downstream callers and reply gates read **only** `page["complete"]`
(`"yes" | "no" | "unknown"`) to decide whether the range being asked about is
complete. When `target_id` is supplied, compute `complete` for the range from
`target_id` to the newest message: missing *older* history below the target
stays recorded in `missing_end` and `continue_from` without silencing a reply
in an ordinary multi-page channel.

All IDs (`id`, `reply_to`, `target_id`, `last_seen_id`, `newest_known_id`) are
normalized to strings so integer IDs never miss string entries.

| Field | Meaning |
|---|---|
| `complete` | `"yes"`, `"no"`, or `"unknown"` for the requested range |
| `raw_count` | Counted directly by the wrapper **before** post-fetch filtering (`None` if failed, error payload, or untrusted) |
| `kept_count` | Items returned after filtering and budget eviction |
| `dropped_count` | Items dropped by post-fetch filtering or byte-budget eviction |
| `truncated_items` | Normalized IDs of kept items sliced by length or arriving `truncated: True` |
| `target_truncated` | `True` when normalized `target_id` is in `truncated_items` |
| `cap_hit` | `True` when an API cap, backing-store cap, or byte budget was hit |
| `missing_end` | `"older"`, `"newer"`, `"middle"`, `"unknown"`, or `None` |
| `continue_from` | Cursor ID to continue pagination from without skipping gaps |

### 2. Require `fetch_ok`, `fetched_limit`, and error-payload detection

- **`fetch_ok` and `fetched_limit` are required arguments:** omitting
  `fetch_ok` must never silently default to `True`, and knowing `fetched_limit`
  lets the wrapper detect when a caller asked for 25 and only fetched 25.
- **Error-body rejection:** if `raw_items` contains dict entries with an
  `"error"` key (or missing `"id"`), return `complete = "unknown"` and
  `missing_end = "unknown"`.
- **Failed fetch returning `[]`:** return `complete = "unknown"` and
  `missing_end = "unknown"`, never `"yes"`.
- **Below the API cap (`requested_limit < api_max`):** fetch
  `requested_limit + 1`.
  - If more than `requested_limit` rows arrive, strip the probe, set
    `complete = "no"`, set `missing_end` (`"older"` for `desc`, `"newer"` for
    `asc`), and set `continue_from` to the last kept item.
  - If `fetched_limit <= requested_limit` and `len(raw_items) == fetched_limit`
    (full page with no probe sent), return `complete = "unknown"`, never
    `"yes"`.
- **At the API cap (`requested_limit >= api_max`, e.g. Discord limit 100):** if
  all `api_max` rows arrive, show `N - 1` (99), keep the `100`th row strictly
  as the probe, set `cap_hit = True`, `complete = "no"`, `missing_end`, and
  `continue_from`.

### 3. Count `raw_count` before filtering; stop at first byte-budget eviction

- Count `raw_count` on the fetched window **before** post-fetch filtering. If
  the raw page itself is complete (for example 5 raw rows with a probe limit of
  26) and a deliberate filter drops 1 bot row, report `complete = "yes"`,
  `raw_count = 5`, `kept_count = 4`, and `dropped_count = 1`.
- If the wrapper only receives a self-reported count (`reported_raw_count`) and
  cannot count `raw_items` directly, leave `raw_count = None` and return
  `complete = "unknown"`. If `reported_raw_count` is supplied alongside
  `raw_items` and disagrees with `len(raw_items)`, also return
  `complete = "unknown"` and `raw_count = None`.
- Compare `store_cap` against `min(max(requested_limit, fetched_limit), api_max)`
  so a store cap equal to `requested_limit` (which silently swallows the N+1
  probe row) reports `cap_hit = True` and `complete = "unknown"`.
- On byte-budget eviction, **stop at the first item that does not fit** so no
  hole opens between kept rows, count every remaining item in `dropped_count`,
  set `cap_hit = True`, `missing_end` for the read direction, and
  `continue_from` to the last kept item before the cut. If the very first row
  exceeds `byte_budget`, keep it sliced and flagged so paging still advances
  with a cursor.
- Record pre-filter `answer_headers` (`id`, `author`, `reply_to`, `seq`) on
  every raw row in the window and compare `newest_known_id` against raw rows so
  a deliberate display filter never hides an existing answer or falsely flags
  the tip as missing.
- Reading backward (`desc`) from a `before_cursor` without `reached_tip=True`
  or `newest_known_id` returns `complete = "unknown"`.
- Detect both pre-sliced items (`item["truncated"] is True`) and items exceeding
  `per_item_char_limit`.
- Compute `missing_newer` from `newest_known_id` (not only a caller boolean)
  and detect middle sequence gaps when `expected_seq_step=True`.

### 4. Reply gate: strict `reply_to` skip, `read_own_posts` check, bounded re-read

`evaluate_reply_gate` decides `"reply"`, `"skip_duplicate"`, `"read_own_posts"`,
`"fetch_target"`, `"fetch_next"`, `"reread"`, or `"abstain"`:

1. **Fetch full target if truncated:** if `target_truncated` is `True`, return
   `"fetch_target"`.
2. **Read only `page["complete"]`:** never override `"no"` or `"unknown"` from
   raw counters.
3. **Strict `reply_to` match for automatic skip:** match `reply_to == target_id`
   only (never quoted text or peer author name) to return `"skip_duplicate"`.
4. **Own posts after target trigger `read_own_posts`:** if `self_author` posted
   after `target_id` without a matching `reply_to` (for example replying to a
   different message or posting standalone), return `"read_own_posts"` so the
   agent checks its own words before replying again.
5. **Accumulate pre-filter headers across pages and split backlog paging from new-chatter re-reads:**
   - **Carry `answer_headers` forward:** pass each call's
     `next_answer_headers` into the next page's `prior_answer_headers` so
     page-1 rows and target positions stay visible on later pages even when
     messages have no sequence numbers.
   - **Backlog** (the page was full, capped, or budget-evicted with
     `continue_from` set): check accumulated headers for an already-seen answer
     **before** returning `"fetch_next"`. Never return `"reply"` from a backlog
     page; keep paging up to `max_pages` (default `5`) and abstain with
     `page_budget_exhausted` if the limit is hit.
   - **New chatter** (the tip was reached, then newer messages arrived): allow
     one bounded catch-up re-read (`max_rereads = 1`), then run the pre-filter
     answer check and return `"skip_duplicate"`, `"read_own_posts"`, or
     `"reply"` (`degraded: True`).

### 5. What the caller must get right

The gate can't detect these two mistakes:

- **Always pass `next_answer_headers` back in** as `prior_answer_headers`. If a
  caller forgets, page two is judged alone, and the gate returns `"reply"` over
  an existing answer with no warning.
- **Pass `target_id` to `wrap_list_page` only for the page that contains the
  target.** On any other page the wrapper reports `target_not_in_window`, and
  the gate abstains. That is safe, but a valid reply is lost.

An ablation suite shows that each check does something, not that it does the
right thing. An earlier version of this recipe passed all 22 of its ablations
with the original bug still in place. Replay a real incident through the gate's
own actions before you trust a change to it.

## Run it

`recipe.py` implements `wrap_list_page` and `evaluate_reply_gate`, runs fixtures
(a) through (k)—including a full replay of Amos's oldest-first incident—and
runs an ablation loop that disables each check in turn and asserts its fixture
fails loudly (zero dead arms):

```bash
uv run silent-truncation-reads-as-complete/recipe.py
python3 silent-truncation-reads-as-complete/recipe.py
```

Expected: exit code `0`, printing `PASS` for all 11 fixtures and all 33
ablation checks.

## Related

- `heartbeat-read-cursor`: never advance a polling cursor on an empty or failed
  read.
- `killed-search-reads-as-no-matches`: why an empty result from a failed check
  must report `"unknown"`, not clean.
