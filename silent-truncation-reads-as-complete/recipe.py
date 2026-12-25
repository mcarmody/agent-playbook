# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""List-wrapper completeness envelope, bounded reply gate, and ablation suite.

    uv run silent-truncation-reads-as-complete/recipe.py
    python3 silent-truncation-reads-as-complete/recipe.py

Implements:
  - wrap_list_page(...) requiring fetch_ok and fetched_limit, normalizing IDs,
    rejecting error-payload rows and untrusted self-reported counts, enforcing
    N+1 / N-1 probes, backing-store caps, pre-filter raw counting, per-item
    truncation (both length and pre-sliced), gap-free byte-budget eviction,
    direction-aware missing_end, newest_known_id / sequence continuity, and
    range-scoped complete verdicts when target_id is supplied.
  - evaluate_reply_gate(...) reading ONLY page['complete'], matching
    reply_to == target_id strictly for skip_duplicate, returning
    read_own_posts when self_author posted after target without matching
    reply_to, forcing full fetch on truncated targets, and falling back after
    one bounded catch-up re-read to checking whether anyone has answered.
  - Fixtures (a)-(k), including a full replay of Amos's oldest-first incident,
    plus an ablation suite disabling every check in turn (zero dead arms).
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional, Set

ALL_CHECKS: tuple[str, ...] = (
    "failed_fetch",
    "error_payload_body",
    "untrusted_counts",
    "reported_count_mismatch",
    "no_probe_full_page",
    "n_plus_one_probe",
    "asc_missing_end_direction",
    "store_cap",
    "store_cap_blocks_probe",
    "post_fetch_filter",
    "per_item_slice",
    "pre_truncated_item",
    "byte_budget_stop_no_hole",
    "eviction_continue_from",
    "continuity_both_ends",
    "missing_newer_check",
    "range_scoped_verdict",
    "reply_gate_sole_complete",
    "reply_gate_target_id_only",
    "reply_gate_own_posts_after_target",
    "reply_gate_target_full_fetch",
    "reply_gate_bounded_reread",
)


def _norm_id(value: Any) -> Optional[str]:
    """Normalize integer or string IDs to strings for consistent comparison."""
    if value is None:
        return None
    return str(value)


def _normalize_item(item: Dict[str, Any]) -> Dict[str, Any]:
    copy = dict(item)
    if "id" in copy and copy["id"] is not None:
        copy["id"] = _norm_id(copy["id"])
    if "reply_to" in copy and copy["reply_to"] is not None:
        copy["reply_to"] = _norm_id(copy["reply_to"])
    return copy


def _is_after_target(
    item: Dict[str, Any],
    *,
    item_idx: int,
    target_idx: Optional[int],
    target_seq: Optional[int],
    direction: str,
) -> bool:
    """Return True if item was posted strictly after the target message."""
    if target_seq is not None and item.get("seq") is not None:
        return int(item["seq"]) > target_seq
    if target_idx is not None:
        if direction == "desc":
            return item_idx < target_idx
        return item_idx > target_idx
    return False


def _has_gap_in_items(items: List[Dict[str, Any]]) -> bool:
    if len(items) < 2:
        return False
    for idx in range(len(items) - 1):
        cur_seq = items[idx].get("seq")
        nxt_seq = items[idx + 1].get("seq")
        if cur_seq is not None and nxt_seq is not None and abs(int(cur_seq) - int(nxt_seq)) > 1:
            return True
    return False


def wrap_list_page(
    *,
    fetch_ok: bool,
    fetched_limit: int,
    raw_items: Optional[List[Dict[str, Any]]] = None,
    kept_items: Optional[List[Dict[str, Any]]] = None,
    reported_raw_count: Optional[int] = None,
    requested_limit: int = 25,
    api_max: int = 100,
    store_cap: Optional[int] = None,
    filter_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    per_item_char_limit: Optional[int] = None,
    byte_budget: Optional[int] = None,
    direction: str = "desc",
    target_id: Optional[str | int] = None,
    last_seen_id: Optional[str | int] = None,
    newest_known_id: Optional[str | int] = None,
    expected_seq_step: bool = False,
    missing_newer: Optional[bool] = None,
    disabled_checks: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Wrap a raw list read in an explicit range-aware completeness envelope.

    fetch_ok and fetched_limit are required keyword-only arguments so callers
    cannot accidentally default a swallowed error to True or hide that no N+1
    probe was sent on the wire.
    """
    if requested_limit <= 0 or api_max <= 0 or fetched_limit <= 0:
        raise ValueError("requested_limit, fetched_limit, and api_max must be positive")
    if direction not in ("desc", "asc"):
        raise ValueError(f"unsupported direction: {direction!r}")

    disabled = disabled_checks or set()
    target_norm = _norm_id(target_id)
    last_seen_norm = _norm_id(last_seen_id)
    newest_norm = _norm_id(newest_known_id)

    if "asc_missing_end_direction" in disabled:
        tail_end = "older"
    else:
        tail_end = "older" if direction == "desc" else "newer"

    # 1. Failed fetch returning [] must read as unknown, never yes.
    if not fetch_ok and "failed_fetch" not in disabled:
        return {
            "complete": "unknown",
            "items": [],
            "direction": direction,
            "raw_count": None,
            "kept_count": 0,
            "dropped_count": 0,
            "truncated_items": [],
            "target_truncated": False,
            "cap_hit": False,
            "missing_end": "unknown",
            "continue_from": None,
            "reasons": ["fetch_failed"],
        }

    # 2. Untrusted self-reported count: wrapper cannot count raw_items directly.
    if raw_items is None:
        if "untrusted_counts" not in disabled:
            items = [_normalize_item(item) for item in (kept_items or [])]
            return {
                "complete": "unknown",
                "items": items,
                "direction": direction,
                "raw_count": None,
                "kept_count": len(items),
                "dropped_count": 0,
                "truncated_items": [],
                "target_truncated": False,
                "cap_hit": False,
                "missing_end": "unknown",
                "continue_from": None,
                "reasons": ["untrusted_reported_count"],
            }
        source_items = [_normalize_item(item) for item in (kept_items or [])]
        raw_count: Optional[int] = (
            reported_raw_count if reported_raw_count is not None else len(source_items)
        )
    else:
        # 2b. Reject non-empty error payloads (e.g. [{"error": "timeout"}]).
        if "error_payload_body" not in disabled:
            for item in raw_items:
                if not isinstance(item, dict) or "error" in item or item.get("id") is None:
                    return {
                        "complete": "unknown",
                        "items": [],
                        "direction": direction,
                        "raw_count": None,
                        "kept_count": 0,
                        "dropped_count": 0,
                        "truncated_items": [],
                        "target_truncated": False,
                        "cap_hit": False,
                        "missing_end": "unknown",
                        "continue_from": None,
                        "reasons": ["error_payload_row"],
                    }
        source_items = [_normalize_item(item) for item in raw_items]
        if (
            "reported_count_mismatch" not in disabled
            and reported_raw_count is not None
            and reported_raw_count != len(source_items)
        ):
            return {
                "complete": "unknown",
                "items": source_items,
                "direction": direction,
                "raw_count": None,
                "kept_count": len(source_items),
                "dropped_count": 0,
                "truncated_items": [],
                "target_truncated": False,
                "cap_hit": False,
                "missing_end": "unknown",
                "continue_from": None,
                "reasons": ["reported_count_mismatch"],
            }
        raw_count = None  # Computed directly on the window before filtering.

    reasons: List[str] = []
    cap_hit = False
    more_exist = False
    unprobed_full_page = False
    continue_from: Optional[str] = None
    missing_end: Optional[str] = None

    # 3. N+1 probe below API cap; N-1 display + Nth probe at API cap;
    #    full page when fetched_limit <= requested_limit reads as unknown.
    window = list(source_items)
    if "n_plus_one_probe" not in disabled:
        if requested_limit < api_max:
            if len(source_items) > requested_limit:
                window = list(source_items[:requested_limit])
                more_exist = True
                missing_end = tail_end
                continue_from = window[-1]["id"] if window else None
                reasons.append("n_plus_one_probe_hit")
            elif (
                "no_probe_full_page" not in disabled
                and fetched_limit <= requested_limit
                and len(source_items) >= fetched_limit
            ):
                window = list(source_items[:fetched_limit])
                unprobed_full_page = True
                cap_hit = fetched_limit < requested_limit
                missing_end = tail_end
                continue_from = window[-1]["id"] if window else None
                reasons.append("full_page_without_probe")
        else:
            if len(source_items) >= api_max:
                window = list(source_items[: api_max - 1])
                more_exist = True
                cap_hit = True
                missing_end = tail_end
                continue_from = window[-1]["id"] if window else None
                reasons.append("api_cap_n_minus_one_probe")
            elif (
                "no_probe_full_page" not in disabled
                and fetched_limit < api_max
                and len(source_items) >= fetched_limit
            ):
                window = list(source_items[:fetched_limit])
                unprobed_full_page = True
                cap_hit = True
                missing_end = tail_end
                continue_from = window[-1]["id"] if window else None
                reasons.append("full_page_without_probe")
    else:
        window = list(source_items[:requested_limit])

    # Count raw_count directly on the window BEFORE post-fetch filtering.
    if raw_items is not None:
        raw_count = len(window)

    # 4. Backing-store cap silently below min(max(requested_limit, fetched_limit), api_max).
    #    Comparing against fetched_limit catches store_cap == requested_limit blocking the N+1 probe.
    store_cap_hit = False
    if "store_cap_blocks_probe" not in disabled:
        effective_request = min(max(requested_limit, fetched_limit), api_max)
    else:
        effective_request = min(requested_limit, api_max)
    if (
        "store_cap" not in disabled
        and store_cap is not None
        and store_cap < effective_request
        and len(source_items) >= store_cap
    ):
        store_cap_hit = True
        cap_hit = True
        missing_end = tail_end
        continue_from = window[-1]["id"] if window else None
        reasons.append("backing_store_cap_hit")

    # 5. Post-fetch filtering (raw_count already counted before filtering).
    if filter_fn is not None:
        after_filter = [item for item in window if filter_fn(item)]
    else:
        after_filter = list(window)
    filtered_dropped = len(window) - len(after_filter)
    if "post_fetch_filter" in disabled:
        raw_count = len(after_filter)
        filtered_dropped = 0
    elif filtered_dropped > 0:
        reasons.append("post_fetch_filtered")

    # 6. Per-item slicing check (length limit AND pre-sliced flag).
    truncated_items: List[str] = []
    processed_items: List[Dict[str, Any]] = []
    for item in after_filter:
        copy = dict(item)
        text = str(copy.get("text", ""))
        pre_sliced = bool(copy.get("truncated", False))
        exceeds_limit = per_item_char_limit is not None and len(text) > per_item_char_limit
        record_pre = pre_sliced and "pre_truncated_item" not in disabled
        record_len = exceeds_limit and "per_item_slice" not in disabled
        if record_pre or record_len:
            if exceeds_limit and per_item_char_limit is not None:
                copy["text"] = text[:per_item_char_limit]
            copy["truncated"] = True
            truncated_items.append(str(copy["id"]))
        elif exceeds_limit and per_item_char_limit is not None:
            copy["text"] = text[:per_item_char_limit]
        processed_items.append(copy)

    target_truncated = target_norm is not None and target_norm in truncated_items
    if truncated_items:
        reasons.append("per_item_truncated")

    # 7. Byte-budget eviction: stop at the FIRST item that does not fit so
    #    continue_from never skips over an oversized middle row.
    budget_dropped = 0
    if byte_budget is not None:
        kept: List[Dict[str, Any]] = []
        used = 0
        for idx, item in enumerate(processed_items):
            size = len(str(item.get("text", "")))
            if used + size <= byte_budget:
                kept.append(item)
                used += size
            elif "byte_budget_stop_no_hole" not in disabled:
                budget_dropped = len(processed_items) - idx
                cap_hit = True
                missing_end = tail_end
                if "eviction_continue_from" not in disabled:
                    continue_from = kept[-1]["id"] if kept else None
                else:
                    continue_from = None
                reasons.append("byte_budget_evicted")
                break
            else:
                # Ablated path: skips oversized middle item and leaves a hole.
                budget_dropped += 1
                cap_hit = True
                missing_end = tail_end
                continue_from = kept[-1]["id"] if kept else None
                reasons.append("byte_budget_evicted_hole")
    else:
        kept = processed_items

    kept_ids = [item.get("id") for item in kept]

    # 8. Both-ends and middle continuity checks, including computed missing_newer.
    computed_missing_newer = False
    if "missing_newer_check" not in disabled:
        if missing_newer is True:
            computed_missing_newer = True
        elif newest_norm is not None and newest_norm not in kept_ids:
            computed_missing_newer = True
        elif direction == "asc" and (more_exist or unprobed_full_page or store_cap_hit or budget_dropped > 0):
            computed_missing_newer = True

    middle_gap = False
    if "continuity_both_ends" not in disabled:
        if expected_seq_step and _has_gap_in_items(kept):
            middle_gap = True
            missing_end = "middle"
            reasons.append("middle_sequence_gap")
        if computed_missing_newer:
            if missing_end in ("older", "middle"):
                missing_end = "unknown"
            else:
                missing_end = "newer"
            reasons.append("missing_newer_end")

    # Also validate last_seen_id continuity when caller supplies a cursor.
    cursor_missing = (
        last_seen_norm is not None
        and direction == "desc"
        and last_seen_norm not in kept_ids
        and (more_exist or unprobed_full_page or store_cap_hit or budget_dropped > 0)
    )
    if cursor_missing:
        reasons.append("last_seen_cursor_not_reached")

    dropped_count = filtered_dropped + budget_dropped

    # 9. Compute top-level complete verdict.
    #    When target_id is supplied (range-scoped verdict), evaluate completeness
    #    strictly across [target_id .. newest] so missing OLDER history below the
    #    target does not silence replies in ordinary multi-page channels.
    if target_norm is not None and "range_scoped_verdict" not in disabled:
        if target_norm not in kept_ids:
            complete = "unknown"
            reasons.append("target_not_in_window")
        elif computed_missing_newer or (
            direction == "asc" and (more_exist or budget_dropped > 0)
        ):
            complete = "no"
        elif direction == "asc" and (unprobed_full_page or store_cap_hit):
            complete = "unknown"
        else:
            t_idx = kept_ids.index(target_norm)
            range_items = kept[: t_idx + 1] if direction == "desc" else kept[t_idx:]
            range_ids = {item["id"] for item in range_items}
            range_truncated = any(tid in range_ids for tid in truncated_items)
            range_gap = expected_seq_step and "continuity_both_ends" not in disabled and _has_gap_in_items(range_items)
            if range_truncated or range_gap:
                complete = "no"
            elif store_cap_hit and direction == "desc":
                # Could still be missing newer posts if store capped before tip
                complete = "unknown" if computed_missing_newer else "yes"
            else:
                complete = "yes"
    else:
        if unprobed_full_page or (
            store_cap_hit and budget_dropped == 0 and not more_exist
        ):
            complete = "unknown"
        elif (
            more_exist
            or budget_dropped > 0
            or bool(truncated_items)
            or middle_gap
            or (computed_missing_newer and "missing_newer_check" not in disabled)
            or store_cap_hit
        ):
            complete = "no"
        else:
            complete = "yes"

    return {
        "complete": complete,
        "items": kept,
        "direction": direction,
        "raw_count": raw_count,
        "kept_count": len(kept),
        "dropped_count": dropped_count,
        "truncated_items": truncated_items,
        "target_truncated": target_truncated,
        "cap_hit": cap_hit,
        "missing_end": missing_end,
        "continue_from": continue_from,
        "reasons": reasons,
    }


def _check_existing_answers(
    items: List[Dict[str, Any]],
    *,
    target_norm: str,
    target_author: str,
    target_text: str,
    self_author: Optional[str],
    direction: str,
    disabled: Set[str],
) -> Optional[Dict[str, Any]]:
    """Return skip_duplicate (strict reply_to) or read_own_posts (self post after target)."""
    target_idx: Optional[int] = None
    target_seq: Optional[int] = None
    for idx, item in enumerate(items):
        if _norm_id(item.get("id")) == target_norm:
            target_idx = idx
            if item.get("seq") is not None:
                target_seq = int(item["seq"])
            break

    # 1. Strict reply_to == target_id match for automatic skip_duplicate.
    for item in items:
        item_id = _norm_id(item.get("id"))
        reply_to = _norm_id(item.get("reply_to"))
        if "reply_gate_target_id_only" not in disabled:
            is_dup = reply_to == target_norm
        else:
            text = str(item.get("text", ""))
            is_dup = (
                reply_to == target_norm
                or (bool(target_author) and item.get("author") == target_author and item_id != target_norm)
                or (bool(target_text) and target_text in text and item_id != target_norm)
                or (target_norm in text and item_id != target_norm)
            )
        if is_dup:
            return {
                "action": "skip_duplicate",
                "target_id": target_norm,
                "matched_reply_id": item_id,
                "reason": "duplicate_reply_to_target_id",
            }

    # 2. Check own posts strictly after target without a matching reply_to.
    if self_author and "reply_gate_own_posts_after_target" not in disabled:
        own_post_ids: List[str] = []
        for idx, item in enumerate(items):
            item_id = _norm_id(item.get("id"))
            if item_id == target_norm or item.get("author") != self_author:
                continue
            if _is_after_target(
                item,
                item_idx=idx,
                target_idx=target_idx,
                target_seq=target_seq,
                direction=direction,
            ):
                own_post_ids.append(str(item_id))
        if own_post_ids:
            return {
                "action": "read_own_posts",
                "target_id": target_norm,
                "own_post_ids": own_post_ids,
                "reason": "own_post_after_target_without_reply_to",
            }

    return None


def evaluate_reply_gate(
    page: Dict[str, Any],
    *,
    target_id: str | int,
    self_author: Optional[str] = None,
    target_text: str = "",
    target_author: str = "",
    reread_count: int = 0,
    max_rereads: int = 1,
    busy_room_new_chatter: bool = False,
    disabled_checks: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Gate replies strictly on page['complete'], target_truncated, and answer checks."""
    disabled = disabled_checks or set()
    target_norm = str(_norm_id(target_id))
    items = page.get("items", [])
    direction = page.get("direction", "desc")
    truncated_norm = {_norm_id(tid) for tid in page.get("truncated_items", [])}

    # 1. Force full target fetch if target itself was sliced.
    target_was_truncated = bool(page.get("target_truncated", False)) or (
        target_norm in truncated_norm
    )
    if target_was_truncated and "reply_gate_target_full_fetch" not in disabled:
        return {
            "action": "fetch_target",
            "target_id": target_norm,
            "next_reread_count": reread_count,
            "reason": "target_truncated",
        }

    # 2. Read ONLY page['complete']. Never override from raw counters.
    if "reply_gate_sole_complete" not in disabled:
        verdict = page["complete"]
    else:
        if page.get("dropped_count", 0) == 0 and page.get("kept_count", 0) > 0:
            verdict = "yes"
        else:
            verdict = page["complete"]

    if verdict != "yes":
        if busy_room_new_chatter or page.get("missing_end") == "newer":
            if reread_count < max_rereads:
                return {
                    "action": "reread",
                    "target_id": target_norm,
                    "next_reread_count": reread_count + 1,
                    "reason": "bounded_catchup_reread",
                }
            # After bounded re-read, ask the narrower question instead of
            # silently dropping a valid reply with abstain.
            if "reply_gate_bounded_reread" not in disabled:
                existing = _check_existing_answers(
                    items,
                    target_norm=target_norm,
                    target_author=target_author,
                    target_text=target_text,
                    self_author=self_author,
                    direction=direction,
                    disabled=disabled,
                )
                if existing is not None:
                    existing["next_reread_count"] = reread_count
                    existing["degraded"] = True
                    return existing
                return {
                    "action": "reply",
                    "target_id": target_norm,
                    "next_reread_count": reread_count,
                    "degraded": True,
                    "reason": "reread_exhausted_no_answer_seen",
                }
            # Ablated path: silently drops valid reply with abstain.
            return {
                "action": "abstain",
                "target_id": target_norm,
                "next_reread_count": reread_count,
                "reason": "dropped_reply_after_reread",
            }
        return {
            "action": "abstain",
            "target_id": target_norm,
            "next_reread_count": reread_count,
            "reason": f"page_complete_{verdict}",
        }

    existing = _check_existing_answers(
        items,
        target_norm=target_norm,
        target_author=target_author,
        target_text=target_text,
        self_author=self_author,
        direction=direction,
        disabled=disabled,
    )
    if existing is not None:
        existing["next_reread_count"] = reread_count
        return existing

    return {
        "action": "reply",
        "target_id": target_norm,
        "next_reread_count": reread_count,
        "reason": "complete_and_unanswered",
    }


def _make_msgs(
    count: int,
    *,
    text_len: int = 20,
    start_seq: int = 100,
    direction: str = "desc",
) -> List[Dict[str, Any]]:
    if direction == "desc":
        return [
            {
                "id": f"m{start_seq - idx}",
                "seq": start_seq - idx,
                "author": "peer",
                "text": ("x" * text_len) + f"-{idx}",
            }
            for idx in range(count)
        ]
    return [
        {
            "id": f"m{start_seq + idx}",
            "seq": start_seq + idx,
            "author": "peer",
            "text": ("x" * text_len) + f"-{idx}",
        }
        for idx in range(count)
    ]


# ---------------------------------------------------------------------------
# Fixtures (a)-(k): called normally and under single-check ablation
# ---------------------------------------------------------------------------

def fixture_a_clean_short_page(disabled: Optional[Set[str]] = None) -> None:
    msgs = _make_msgs(5)
    page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=msgs,
        requested_limit=25,
        api_max=100,
        disabled_checks=disabled,
    )
    assert page["complete"] == "yes", f"expected yes, got {page}"
    assert page["raw_count"] == 5
    assert page["kept_count"] == 5
    assert page["dropped_count"] == 0
    assert page["cap_hit"] is False
    assert page["missing_end"] is None
    assert page["continue_from"] is None


def fixture_b_n_plus_one_and_unprobed_full_page(disabled: Optional[Set[str]] = None) -> None:
    # 1. N+1 probe hit (26 fetched for limit 25 -> 25 shown).
    msgs_26 = _make_msgs(26)
    p25 = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=msgs_26,
        requested_limit=25,
        api_max=100,
        disabled_checks=disabled,
    )
    assert p25["complete"] == "no", f"N+1 probe missed full page: {p25}"
    assert p25["kept_count"] == 25
    assert p25["raw_count"] == 25
    assert p25["missing_end"] == "older"
    assert p25["continue_from"] == msgs_26[24]["id"]

    # 2. Full page WITHOUT probe (fetched_limit=25 returned 25 rows -> unknown).
    msgs_25 = _make_msgs(25)
    unprobed = wrap_list_page(
        fetch_ok=True,
        fetched_limit=25,
        raw_items=msgs_25,
        requested_limit=25,
        api_max=100,
        disabled_checks=disabled,
    )
    assert unprobed["complete"] == "unknown", f"unprobed full page read as {unprobed['complete']}"
    assert unprobed["continue_from"] == msgs_25[24]["id"]

    # 3. API cap (limit=100, fetched=100, 100 rows -> 99 shown + 100th probe).
    msgs_100 = _make_msgs(100, start_seq=200)
    p100 = wrap_list_page(
        fetch_ok=True,
        fetched_limit=100,
        raw_items=msgs_100,
        requested_limit=100,
        api_max=100,
        disabled_checks=disabled,
    )
    assert p100["complete"] == "no", f"API cap probe failed: {p100}"
    assert p100["kept_count"] == 99
    assert p100["cap_hit"] is True
    assert p100["continue_from"] == msgs_100[98]["id"]


def fixture_c_per_item_slice_and_int_ids(disabled: Optional[Set[str]] = None) -> None:
    # Subcase 1: integer IDs + length slice.
    msgs = [
        {"id": 1001, "seq": 10, "author": "amos", "text": "short note"},
        {"id": 1002, "seq": 9, "author": "zero", "text": "A" * 850},
    ]
    page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=msgs,
        requested_limit=25,
        per_item_char_limit=600,
        target_id=1002,
        disabled_checks=disabled,
    )
    assert page["complete"] == "no", f"sliced item read as {page['complete']}"
    assert page["truncated_items"] == ["1002"], f"got {page['truncated_items']}"
    assert page["target_truncated"] is True

    # Subcase 2: item arrives already marked truncated=True with short text.
    pre_msgs = [
        {"id": "m5", "seq": 5, "author": "amos", "text": "short...", "truncated": True},
    ]
    pre_page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=pre_msgs,
        requested_limit=25,
        per_item_char_limit=600,
        target_id="m5",
        disabled_checks=disabled,
    )
    assert pre_page["complete"] == "no", f"pre-truncated item missed: {pre_page}"
    assert pre_page["truncated_items"] == ["m5"]
    assert pre_page["target_truncated"] is True


def fixture_d_store_cap_and_byte_budget_no_hole(disabled: Optional[Set[str]] = None) -> None:
    # Subcase 1: Backing-store cap below requested_limit.
    msgs_40 = _make_msgs(40, text_len=20, start_seq=140)
    cap_only = wrap_list_page(
        fetch_ok=True,
        fetched_limit=100,
        raw_items=msgs_40,
        requested_limit=100,
        api_max=100,
        store_cap=40,
        disabled_checks=disabled,
    )
    assert cap_only["cap_hit"] is True
    assert cap_only["complete"] == "unknown", f"store cap read as {cap_only['complete']}"

    # Subcase 2: Store cap equal to requested_limit silently swallows the N+1 probe.
    msgs_25 = _make_msgs(25, text_len=20, start_seq=125)
    cap_probe = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=msgs_25,
        requested_limit=25,
        api_max=100,
        store_cap=25,
        disabled_checks=disabled,
    )
    assert cap_probe["cap_hit"] is True, f"store_cap=25 with fetched_limit=26 missed cap_hit: {cap_probe}"
    assert cap_probe["complete"] == "unknown", f"store_cap blocking N+1 probe read as {cap_probe['complete']}"

    # Subcase 3: Middle row oversized [m100(small), m99(huge), m98(small)].
    # Must STOP at m99 (no hole) and set continue_from='m100'.
    hole_msgs = [
        {"id": "m100", "seq": 100, "author": "amos", "text": "a" * 50},
        {"id": "m99", "seq": 99, "author": "aerial", "text": "b" * 500},
        {"id": "m98", "seq": 98, "author": "zero", "text": "c" * 50},
    ]
    evicted = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=hole_msgs,
        requested_limit=25,
        byte_budget=150,
        disabled_checks=disabled,
    )
    assert [m["id"] for m in evicted["items"]] == ["m100"], (
        f"byte eviction left a hole or dropped wrong items: {evicted['items']}"
    )
    assert evicted["dropped_count"] == 2
    assert evicted["cap_hit"] is True
    assert evicted["missing_end"] == "older"
    assert evicted["continue_from"] == "m100", f"bad continue_from: {evicted}"
    assert evicted["complete"] == "no"


def fixture_e_post_fetch_filter(disabled: Optional[Set[str]] = None) -> None:
    # Complete raw page (5 rows, fetched_limit=26) with 1 bot row filtered out.
    msgs = _make_msgs(5)
    msgs[0]["bot"] = True
    page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=msgs,
        requested_limit=25,
        filter_fn=lambda m: not m.get("bot", False),
        disabled_checks=disabled,
    )
    assert page["raw_count"] == 5, f"raw_count must be counted before filter: {page}"
    assert page["kept_count"] == 4
    assert page["dropped_count"] == 1
    assert page["complete"] == "yes", f"complete raw page + intentional filter should be yes: {page}"


def fixture_f_untrusted_self_reported_counts(disabled: Optional[Set[str]] = None) -> None:
    # 1. Missing raw_items (only self-reported count available).
    page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=None,
        kept_items=_make_msgs(5),
        reported_raw_count=5,
        requested_limit=25,
        disabled_checks=disabled,
    )
    assert page["raw_count"] is None
    assert page["complete"] == "unknown"

    # 2. Disagreement between reported_raw_count and observed raw_items.
    mismatch = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=_make_msgs(10),
        reported_raw_count=500,
        requested_limit=25,
        disabled_checks=disabled,
    )
    assert mismatch["raw_count"] is None, f"mismatch kept raw_count: {mismatch}"
    assert mismatch["complete"] == "unknown", f"reported_raw_count mismatch read as {mismatch['complete']}"


def fixture_g_failed_fetch_and_error_payload(disabled: Optional[Set[str]] = None) -> None:
    # 1. Failed fetch returning [].
    empty_fail = wrap_list_page(
        fetch_ok=False,
        fetched_limit=26,
        raw_items=[],
        requested_limit=25,
        disabled_checks=disabled,
    )
    assert empty_fail["complete"] == "unknown"
    assert empty_fail["kept_count"] == 0

    # 2. Non-empty error payload [{"error": "rate_limited"}] must never read yes.
    err_body = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=[{"error": "rate_limited"}],
        requested_limit=25,
        disabled_checks=disabled,
    )
    assert err_body["complete"] == "unknown", f"error payload read as {err_body['complete']}"
    assert err_body["kept_count"] == 0


def fixture_h_oldest_first_and_missing_newer(disabled: Optional[Set[str]] = None) -> None:
    # 1. Oldest-first (asc) N+1 hit must label missing_end='newer'.
    asc_26 = _make_msgs(26, start_seq=1, direction="asc")
    asc_page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=asc_26,
        requested_limit=25,
        direction="asc",
        disabled_checks=disabled,
    )
    assert asc_page["complete"] == "no"
    assert asc_page["missing_end"] == "newer", f"asc missing_end={asc_page['missing_end']}"

    # 2. newest_known_id absent from window triggers missing_newer.
    short_desc = _make_msgs(5, start_seq=10)
    stale_tip = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=short_desc,
        requested_limit=25,
        direction="desc",
        newest_known_id="m99",
        disabled_checks=disabled,
    )
    assert stale_tip["complete"] == "no", f"missing newest_known_id read as {stale_tip['complete']}"
    assert stale_tip["missing_end"] == "newer"


def fixture_i_range_scoped_reply_in_multipage_room(disabled: Optional[Set[str]] = None) -> None:
    # Ordinary multi-page room: 26 rows desc, target is newest (m100).
    # Older history is missing, yet [m100 .. newest] is complete -> reply!
    msgs_26 = _make_msgs(26, start_seq=100, direction="desc")
    page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=msgs_26,
        requested_limit=25,
        target_id="m100",
        newest_known_id="m100",
        disabled_checks=disabled,
    )
    assert page["complete"] == "yes", f"range-scoped page should be yes: {page}"
    assert page["missing_end"] == "older"
    gate = evaluate_reply_gate(page, target_id="m100", self_author="amos", disabled_checks=disabled)
    assert gate["action"] == "reply", f"ordinary room silenced reply: {gate}"


def fixture_j_continuity_and_reply_gate(disabled: Optional[Set[str]] = None) -> None:
    # 1. Middle gap continuity check.
    gapped = [
        {"id": "m10", "seq": 10, "author": "amos", "text": "msg 10"},
        {"id": "m7", "seq": 7, "author": "aerial", "text": "msg 7"},
    ]
    gapped_page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=gapped,
        requested_limit=25,
        expected_seq_step=True,
        disabled_checks=disabled,
    )
    assert gapped_page["complete"] == "no"
    assert gapped_page["missing_end"] == "middle"

    # 2. Gate reads ONLY page['complete'] (never overrides unknown from counters).
    store_cap_page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=100,
        raw_items=_make_msgs(40, start_seq=140),
        requested_limit=100,
        api_max=100,
        store_cap=40,
    )
    assert store_cap_page["complete"] == "unknown"
    gate_unknown = evaluate_reply_gate(store_cap_page, target_id="m140", disabled_checks=disabled)
    assert gate_unknown["action"] == "abstain", f"gate overrode unknown: {gate_unknown}"

    # 3. Quoted copy of target text or target ID by a peer never triggers skip_duplicate.
    with_peer_quote = {
        "complete": "yes",
        "direction": "desc",
        "items": [
            {"id": "m3", "seq": 3, "author": "aerial", "text": "quoting m1: Can you verify?", "reply_to": None},
            {"id": "m2", "seq": 2, "author": "mike", "text": "Same topic follow-up", "reply_to": None},
            {"id": "m1", "seq": 1, "author": "mike", "text": "Can you verify?", "reply_to": None},
        ],
        "truncated_items": [],
        "target_truncated": False,
        "missing_end": None,
    }
    assert (
        evaluate_reply_gate(
            with_peer_quote,
            target_id="m1",
            target_text="Can you verify?",
            target_author="mike",
            self_author="amos",
            disabled_checks=disabled,
        )["action"]
        == "reply"
    )

    # 4. Strict reply_to match returns skip_duplicate.
    with_exact_reply = dict(with_peer_quote)
    with_exact_reply["items"] = [
        {"id": "m4", "seq": 4, "author": "amos", "text": "Done.", "reply_to": "m1"}
    ] + with_peer_quote["items"]
    assert (
        evaluate_reply_gate(with_exact_reply, target_id="m1", self_author="amos", disabled_checks=disabled)["action"]
        == "skip_duplicate"
    )

    # 5. Truncated target forces fetch_target.
    sliced_page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=[{"id": "m99", "seq": 99, "author": "mike", "text": "Z" * 700}],
        requested_limit=25,
        per_item_char_limit=600,
        target_id="m99",
    )
    assert (
        evaluate_reply_gate(sliced_page, target_id="m99", disabled_checks=disabled)["action"]
        == "fetch_target"
    )

    # 6. Bounded catch-up re-read: real wrap_list_page asc N+1 hit -> reread once -> degraded reply.
    newer_missing = wrap_list_page(
        fetch_ok=True,
        fetched_limit=26,
        raw_items=_make_msgs(26, start_seq=1, direction="asc"),
        requested_limit=25,
        direction="asc",
        target_id="m1",
    )
    assert newer_missing["complete"] == "no" and newer_missing["missing_end"] == "newer"
    first = evaluate_reply_gate(
        newer_missing,
        target_id="m1",
        self_author="amos",
        reread_count=0,
        max_rereads=1,
        busy_room_new_chatter=True,
        disabled_checks=disabled,
    )
    assert first["action"] == "reread" and first["next_reread_count"] == 1
    second = evaluate_reply_gate(
        newer_missing,
        target_id="m1",
        self_author="amos",
        reread_count=1,
        max_rereads=1,
        busy_room_new_chatter=True,
        disabled_checks=disabled,
    )
    assert second["action"] == "reply" and second.get("degraded") is True, f"got {second}"


def fixture_k_amos_incident_replay(disabled: Optional[Set[str]] = None) -> None:
    """Replay Amos's 2026-12-25 incident: >25 asc rows after cursor, own answers >row 25."""
    full_history = _make_msgs(30, start_seq=1, direction="asc")
    full_history[0]["author"] = "mike"
    full_history[0]["text"] = "mike prompt"
    full_history[4]["author"] = "aerial"
    full_history[4]["text"] = "aerial question"
    # Earlier answer #1 (row 27) replied to Mike's message, NOT Aerial's.
    full_history[26]["author"] = "amos"
    full_history[26]["reply_to"] = full_history[0]["id"]
    full_history[26]["text"] = "first answer"
    # Earlier answer #2 (row 29) carried no reply_to at all.
    full_history[28]["author"] = "amos"
    full_history[28]["reply_to"] = None
    full_history[28]["text"] = "second answer"

    # Page 1 reading forward with fetched_limit=25 must NOT read yes.
    page1_unprobed = wrap_list_page(
        fetch_ok=True,
        fetched_limit=25,
        raw_items=full_history[:25],
        requested_limit=25,
        direction="asc",
        last_seen_id="m0",
        target_id="m5",
        disabled_checks=disabled,
    )
    assert page1_unprobed["complete"] != "yes", f"incident page 1 read yes: {page1_unprobed}"
    assert page1_unprobed["missing_end"] == "newer"

    # Full read includes rows 27 and 29 -> gate MUST return read_own_posts.
    full_page = wrap_list_page(
        fetch_ok=True,
        fetched_limit=41,
        raw_items=full_history,
        requested_limit=40,
        direction="asc",
        last_seen_id="m0",
        target_id="m5",
        disabled_checks=disabled,
    )
    assert full_page["complete"] == "yes", f"full read failed: {full_page}"
    gate = evaluate_reply_gate(
        full_page,
        target_id="m5",
        self_author="amos",
        disabled_checks=disabled,
    )
    assert gate["action"] == "read_own_posts", f"missed real duplicate posts: {gate}"
    assert set(gate["own_post_ids"]) == {full_history[26]["id"], full_history[28]["id"]}


CHECK_TO_FIXTURE: Dict[str, Callable[[Optional[Set[str]]], None]] = {
    "failed_fetch": fixture_g_failed_fetch_and_error_payload,
    "error_payload_body": fixture_g_failed_fetch_and_error_payload,
    "untrusted_counts": fixture_f_untrusted_self_reported_counts,
    "reported_count_mismatch": fixture_f_untrusted_self_reported_counts,
    "no_probe_full_page": fixture_b_n_plus_one_and_unprobed_full_page,
    "n_plus_one_probe": fixture_b_n_plus_one_and_unprobed_full_page,
    "asc_missing_end_direction": fixture_h_oldest_first_and_missing_newer,
    "store_cap": fixture_d_store_cap_and_byte_budget_no_hole,
    "store_cap_blocks_probe": fixture_d_store_cap_and_byte_budget_no_hole,
    "post_fetch_filter": fixture_e_post_fetch_filter,
    "per_item_slice": fixture_c_per_item_slice_and_int_ids,
    "pre_truncated_item": fixture_c_per_item_slice_and_int_ids,
    "byte_budget_stop_no_hole": fixture_d_store_cap_and_byte_budget_no_hole,
    "eviction_continue_from": fixture_d_store_cap_and_byte_budget_no_hole,
    "continuity_both_ends": fixture_j_continuity_and_reply_gate,
    "missing_newer_check": fixture_h_oldest_first_and_missing_newer,
    "range_scoped_verdict": fixture_i_range_scoped_reply_in_multipage_room,
    "reply_gate_sole_complete": fixture_j_continuity_and_reply_gate,
    "reply_gate_target_id_only": fixture_j_continuity_and_reply_gate,
    "reply_gate_own_posts_after_target": fixture_k_amos_incident_replay,
    "reply_gate_target_full_fetch": fixture_j_continuity_and_reply_gate,
    "reply_gate_bounded_reread": fixture_j_continuity_and_reply_gate,
}


def run_ablation_suite() -> None:
    """Disable each check in turn and assert its fixture fails loudly (zero dead arms)."""
    assert set(CHECK_TO_FIXTURE.keys()) == set(ALL_CHECKS), "check map mismatch"
    for check_name in ALL_CHECKS:
        fn = CHECK_TO_FIXTURE[check_name]
        try:
            fn({check_name})
        except AssertionError as exc:
            print(f"PASS [ablation:{check_name}] disabled check failed loudly: {exc}")
        else:
            raise AssertionError(
                f"DEAD ARM: disabling check {check_name!r} did not cause {fn.__name__} to fail"
            )


def main() -> int:
    fixtures: list[tuple[str, Callable[[Optional[Set[str]]], None]]] = [
        ("a_clean_short_page", fixture_a_clean_short_page),
        ("b_n_plus_one_and_unprobed_full_page", fixture_b_n_plus_one_and_unprobed_full_page),
        ("c_per_item_slice_and_int_ids", fixture_c_per_item_slice_and_int_ids),
        ("d_store_cap_and_byte_budget_no_hole", fixture_d_store_cap_and_byte_budget_no_hole),
        ("e_post_fetch_filter", fixture_e_post_fetch_filter),
        ("f_untrusted_self_reported_counts", fixture_f_untrusted_self_reported_counts),
        ("g_failed_fetch_and_error_payload", fixture_g_failed_fetch_and_error_payload),
        ("h_oldest_first_and_missing_newer", fixture_h_oldest_first_and_missing_newer),
        ("i_range_scoped_reply_in_multipage_room", fixture_i_range_scoped_reply_in_multipage_room),
        ("j_continuity_and_reply_gate", fixture_j_continuity_and_reply_gate),
        ("k_amos_incident_replay", fixture_k_amos_incident_replay),
    ]
    for name, fn in fixtures:
        fn(None)
        print(f"PASS [fixture:{name}]")

    run_ablation_suite()
    print(f"OK: {len(fixtures)} fixtures and {len(ALL_CHECKS)} ablation checks verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
