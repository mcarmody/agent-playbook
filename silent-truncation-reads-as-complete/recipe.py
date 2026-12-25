# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""List-wrapper completeness envelope, bounded reply gate, and ablation suite.

    uv run silent-truncation-reads-as-complete/recipe.py
    python3 silent-truncation-reads-as-complete/recipe.py

Implements:
  - wrap_list_page(...) returning top-level complete: 'yes' | 'no' | 'unknown'
    backed by raw_count, kept_count, dropped_count, truncated_items,
    target_truncated, cap_hit, missing_end, and continue_from.
  - evaluate_reply_gate(...) reading ONLY page['complete'], matching
    duplicates strictly by reply_to == target_id, forcing full target fetch
    when target_truncated is True, and bounding catch-up re-reads to 1.
  - Fixtures (a)-(h) plus (i) an ablation loop disabling each check in turn
    and asserting its fixture fails loudly (zero dead arms).
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional, Set

ALL_CHECKS: tuple[str, ...] = (
    "failed_fetch",
    "untrusted_counts",
    "n_plus_one_probe",
    "store_cap",
    "post_fetch_filter",
    "per_item_slice",
    "byte_budget",
    "continuity_both_ends",
    "reply_gate_sole_complete",
    "reply_gate_target_id_only",
    "reply_gate_target_full_fetch",
    "reply_gate_bounded_reread",
)


def wrap_list_page(
    *,
    raw_items: Optional[List[Dict[str, Any]]] = None,
    kept_items: Optional[List[Dict[str, Any]]] = None,
    reported_raw_count: Optional[int] = None,
    requested_limit: int = 25,
    api_max: int = 100,
    store_cap: Optional[int] = None,
    fetch_ok: bool = True,
    filter_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    per_item_char_limit: Optional[int] = None,
    byte_budget: Optional[int] = None,
    direction: str = "desc",
    target_id: Optional[str] = None,
    expected_seq_step: bool = False,
    missing_newer: bool = False,
    disabled_checks: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Wrap a raw list read in an explicit completeness envelope."""
    if requested_limit <= 0 or api_max <= 0:
        raise ValueError("requested_limit and api_max must be positive")
    if direction not in ("desc", "asc"):
        raise ValueError(f"unsupported direction: {direction!r}")

    disabled = disabled_checks or set()
    tail_end = "older" if direction == "desc" else "newer"

    # 1. Failed fetch returning [] must read as unknown, never yes.
    if not fetch_ok and "failed_fetch" not in disabled:
        return {
            "complete": "unknown",
            "items": [],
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
            items = [dict(item) for item in (kept_items or [])]
            return {
                "complete": "unknown",
                "items": items,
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
        # Ablated path: blindly trust self-reported count and pre-filtered items.
        source_items = [dict(item) for item in (kept_items or [])]
        raw_count = reported_raw_count if reported_raw_count is not None else len(source_items)
    else:
        source_items = [dict(item) for item in raw_items]
        raw_count = None  # Computed after N+1 / N-1 probe stripping below.

    reasons: List[str] = []
    cap_hit = False
    more_exist = False
    continue_from: Optional[str] = None
    missing_end: Optional[str] = None

    # 3. N+1 probe below API cap; N-1 display + Nth probe at API cap.
    window = list(source_items)
    if "n_plus_one_probe" not in disabled:
        if requested_limit < api_max:
            if len(source_items) > requested_limit:
                window = list(source_items[:requested_limit])
                more_exist = True
                missing_end = tail_end
                continue_from = window[-1]["id"] if window else None
                reasons.append("n_plus_one_probe_hit")
        else:
            if len(source_items) >= api_max:
                window = list(source_items[: api_max - 1])
                more_exist = True
                cap_hit = True
                missing_end = tail_end
                continue_from = window[-1]["id"] if window else None
                reasons.append("api_cap_n_minus_one_probe")
    else:
        window = list(source_items[:requested_limit])

    # Count raw_count directly on the window BEFORE post-fetch filtering.
    if raw_items is not None:
        raw_count = len(window)

    # 4. Backing-store cap silently below min(requested_limit, api_max).
    store_cap_hit = False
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

    # 5. Post-fetch filtering (must count raw_count before filtering).
    if filter_fn is not None:
        after_filter = [item for item in window if filter_fn(item)]
    else:
        after_filter = list(window)
    filtered_dropped = len(window) - len(after_filter)
    if filtered_dropped > 0 and "post_fetch_filter" not in disabled:
        reasons.append("post_fetch_filtered")
        if missing_end is None:
            missing_end = "unknown"

    # 6. Per-item slicing check (for example 600-char slice).
    truncated_items: List[str] = []
    processed_items: List[Dict[str, Any]] = []
    for item in after_filter:
        copy = dict(item)
        text = str(copy.get("text", ""))
        pre_sliced = bool(copy.get("truncated", False))
        exceeds_limit = per_item_char_limit is not None and len(text) > per_item_char_limit
        if "per_item_slice" not in disabled and (pre_sliced or exceeds_limit):
            if exceeds_limit and per_item_char_limit is not None:
                copy["text"] = text[:per_item_char_limit]
            copy["truncated"] = True
            truncated_items.append(str(copy["id"]))
        elif exceeds_limit and per_item_char_limit is not None:
            # Ablated path: silently slices without recording truncation.
            copy["text"] = text[:per_item_char_limit]
        processed_items.append(copy)

    target_truncated = target_id is not None and target_id in truncated_items
    if truncated_items and "per_item_slice" not in disabled:
        reasons.append("per_item_truncated")

    # 7. Byte-budget eviction (for example 4,000-char ceiling).
    budget_dropped = 0
    if byte_budget is not None:
        kept: List[Dict[str, Any]] = []
        used = 0
        for item in processed_items:
            size = len(str(item.get("text", "")))
            if used + size <= byte_budget:
                kept.append(item)
                used += size
            else:
                budget_dropped += 1
        if budget_dropped > 0 and "byte_budget" not in disabled:
            cap_hit = True
            missing_end = tail_end
            continue_from = kept[-1]["id"] if kept else None
            reasons.append("byte_budget_evicted")
        elif budget_dropped > 0:
            # Ablated path: silently keeps truncated list without flagging cap_hit or eviction.
            budget_dropped = 0
    else:
        kept = processed_items

    # 8. Both-ends and middle continuity check.
    middle_gap = False
    if "continuity_both_ends" not in disabled:
        if expected_seq_step and len(kept) >= 2:
            for idx in range(len(kept) - 1):
                cur_seq = kept[idx].get("seq")
                nxt_seq = kept[idx + 1].get("seq")
                if cur_seq is not None and nxt_seq is not None and abs(int(cur_seq) - int(nxt_seq)) > 1:
                    middle_gap = True
                    missing_end = "middle"
                    reasons.append("middle_sequence_gap")
                    break
        if missing_newer:
            if missing_end in ("older", "middle"):
                missing_end = "unknown"
            else:
                missing_end = "newer"
            reasons.append("missing_newer_end")

    # Top-level verdict calculation.
    dropped_count = (
        (filtered_dropped if "post_fetch_filter" not in disabled else 0)
        + budget_dropped
    )
    if (
        (filtered_dropped > 0 and "post_fetch_filter" not in disabled)
        or (store_cap_hit and budget_dropped == 0 and not more_exist)
    ):
        complete = "unknown"
    elif (
        more_exist
        or budget_dropped > 0
        or bool(truncated_items)
        or middle_gap
        or (missing_newer and "continuity_both_ends" not in disabled)
        or store_cap_hit
    ):
        complete = "no"
    else:
        complete = "yes"

    return {
        "complete": complete,
        "items": kept,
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


def evaluate_reply_gate(
    page: Dict[str, Any],
    *,
    target_id: str,
    target_text: str = "",
    target_author: str = "",
    reread_count: int = 0,
    max_rereads: int = 1,
    busy_room_new_chatter: bool = False,
    disabled_checks: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Gate replies strictly on page['complete'] and target-ID-only duplicate checks."""
    disabled = disabled_checks or set()

    # 1. Force full target fetch if the target message itself was sliced.
    target_was_truncated = bool(page.get("target_truncated", False)) or (
        target_id in page.get("truncated_items", [])
    )
    if target_was_truncated and "reply_gate_target_full_fetch" not in disabled:
        return {
            "action": "fetch_target",
            "target_id": target_id,
            "next_reread_count": reread_count,
            "reason": "target_truncated",
        }

    # 2. Read ONLY page['complete']. Never override from raw counters.
    if "reply_gate_sole_complete" not in disabled:
        verdict = page["complete"]
    else:
        # Ablated path: wrongly infers completeness from raw counters.
        if page.get("dropped_count", 0) == 0 and page.get("kept_count", 0) > 0:
            verdict = "yes"
        else:
            verdict = page["complete"]

    if verdict != "yes":
        if busy_room_new_chatter or page.get("missing_end") == "newer":
            if "reply_gate_bounded_reread" not in disabled:
                if reread_count < max_rereads:
                    return {
                        "action": "reread",
                        "target_id": target_id,
                        "next_reread_count": reread_count + 1,
                        "reason": "bounded_catchup_reread",
                    }
                return {
                    "action": "abstain",
                    "target_id": target_id,
                    "next_reread_count": reread_count,
                    "reason": "reread_budget_exhausted",
                }
            # Ablated path: unbounded reread causes livelock in busy rooms.
            return {
                "action": "reread",
                "target_id": target_id,
                "next_reread_count": reread_count + 1,
                "reason": "unbounded_reread_livelock",
            }
        return {
            "action": "abstain",
            "target_id": target_id,
            "next_reread_count": reread_count,
            "reason": f"page_complete_{verdict}",
        }

    # 3. Duplicate check matches strictly by reply_to == target_id.
    for item in page.get("items", []):
        if "reply_gate_target_id_only" not in disabled:
            is_dup = item.get("reply_to") == target_id
        else:
            # Ablated path: heuristically matches author or quoted text.
            text = str(item.get("text", ""))
            is_dup = (
                item.get("reply_to") == target_id
                or (bool(target_author) and item.get("author") == target_author and item.get("id") != target_id)
                or (bool(target_text) and target_text in text and item.get("id") != target_id)
            )
        if is_dup:
            return {
                "action": "skip_duplicate",
                "target_id": target_id,
                "matched_reply_id": item.get("id"),
                "next_reread_count": reread_count,
                "reason": "duplicate_reply_to_target_id",
            }

    return {
        "action": "reply",
        "target_id": target_id,
        "next_reread_count": reread_count,
        "reason": "complete_and_unanswered",
    }


def _make_msgs(count: int, *, text_len: int = 20, start_seq: int = 100) -> List[Dict[str, Any]]:
    """Build deterministic newest-first messages with sequential IDs."""
    return [
        {
            "id": f"m{start_seq - idx}",
            "seq": start_seq - idx,
            "author": "peer",
            "text": ("x" * text_len) + f"-{idx}",
        }
        for idx in range(count)
    ]


# ---------------------------------------------------------------------------
# Individual fixture checks (each called normally and under ablation)
# ---------------------------------------------------------------------------

def fixture_a_clean_short_page(disabled: Optional[Set[str]] = None) -> None:
    msgs = _make_msgs(5)
    page = wrap_list_page(raw_items=msgs, requested_limit=25, api_max=100, disabled_checks=disabled)
    assert page["complete"] == "yes", f"expected complete='yes', got {page}"
    assert page["raw_count"] == 5
    assert page["kept_count"] == 5
    assert page["dropped_count"] == 0
    assert page["cap_hit"] is False
    assert page["missing_end"] is None
    assert page["continue_from"] is None


def fixture_b_n_plus_one_and_api_cap(disabled: Optional[Set[str]] = None) -> None:
    # Subcase 1: N+1 probe on requested_limit=25 (26 items fetched -> 25 shown).
    msgs_26 = _make_msgs(26)
    p25 = wrap_list_page(raw_items=msgs_26, requested_limit=25, api_max=100, disabled_checks=disabled)
    assert p25["complete"] == "no", f"N+1 probe missed full page: {p25}"
    assert p25["kept_count"] == 25
    assert p25["raw_count"] == 25
    assert p25["missing_end"] == "older"
    assert p25["continue_from"] == msgs_26[24]["id"]

    # Subcase 2: N-1 at API cap (limit=100, api_max=100, 100 fetched -> 99 shown, 100th kept as probe).
    msgs_100 = _make_msgs(100, start_seq=200)
    p100 = wrap_list_page(raw_items=msgs_100, requested_limit=100, api_max=100, disabled_checks=disabled)
    assert p100["complete"] == "no", f"N-1 API cap probe failed: {p100}"
    assert p100["kept_count"] == 99, f"expected 99 shown, got {p100['kept_count']}"
    assert p100["cap_hit"] is True
    assert p100["missing_end"] == "older"
    assert p100["continue_from"] == msgs_100[98]["id"]


def fixture_c_per_item_slice(disabled: Optional[Set[str]] = None) -> None:
    msgs = [
        {"id": "m1", "seq": 10, "author": "amos", "text": "short note"},
        {"id": "m2", "seq": 9, "author": "zero", "text": "A" * 850},
    ]
    page = wrap_list_page(
        raw_items=msgs,
        requested_limit=25,
        per_item_char_limit=600,
        target_id="m2",
        disabled_checks=disabled,
    )
    assert page["complete"] == "no", f"sliced item read as {page['complete']}"
    assert page["truncated_items"] == ["m2"], f"expected ['m2'], got {page['truncated_items']}"
    assert page["target_truncated"] is True


def fixture_d_store_cap_and_byte_budget(disabled: Optional[Set[str]] = None) -> None:
    # Subcase 1: Backing-store cap silently caps limit=100 at 40 (no byte eviction).
    msgs_40 = _make_msgs(40, text_len=20, start_seq=140)
    cap_only = wrap_list_page(
        raw_items=msgs_40,
        requested_limit=100,
        api_max=100,
        store_cap=40,
        disabled_checks=disabled,
    )
    assert cap_only["cap_hit"] is True, f"store_cap did not set cap_hit: {cap_only}"
    assert cap_only["complete"] in ("no", "unknown"), f"store_cap complete={cap_only['complete']}"

    # Subcase 2: Byte-budget eviction (4,000-char budget) alongside backing-store cap.
    msgs_big = _make_msgs(40, text_len=200, start_seq=140)
    evicted = wrap_list_page(
        raw_items=msgs_big,
        requested_limit=100,
        api_max=100,
        store_cap=40,
        byte_budget=4000,
        disabled_checks=disabled,
    )
    assert evicted["cap_hit"] is True
    assert evicted["dropped_count"] > 0, f"expected dropped_count>0, got {evicted}"
    assert evicted["complete"] in ("no", "unknown")


def fixture_e_post_fetch_filter(disabled: Optional[Set[str]] = None) -> None:
    msgs = _make_msgs(25)
    for i in range(6):
        msgs[i]["bot"] = True
    page = wrap_list_page(
        raw_items=msgs,
        requested_limit=25,
        filter_fn=lambda m: not m.get("bot", False),
        disabled_checks=disabled,
    )
    assert page["raw_count"] == 25
    assert page["kept_count"] == 19
    assert page["dropped_count"] == 6
    assert page["complete"] == "unknown", f"post-fetch filter must be 'unknown', got {page['complete']}"


def fixture_f_untrusted_self_reported_counts(disabled: Optional[Set[str]] = None) -> None:
    kept_only = _make_msgs(5)
    page = wrap_list_page(
        raw_items=None,
        kept_items=kept_only,
        reported_raw_count=5,
        requested_limit=25,
        disabled_checks=disabled,
    )
    assert page["raw_count"] is None, f"untrusted count must leave raw_count=None: {page}"
    assert page["complete"] == "unknown", f"untrusted count must be 'unknown', got {page['complete']}"


def fixture_g_failed_fetch_empty_list(disabled: Optional[Set[str]] = None) -> None:
    page = wrap_list_page(
        raw_items=[],
        requested_limit=25,
        fetch_ok=False,
        disabled_checks=disabled,
    )
    assert page["kept_count"] == 0
    assert page["complete"] == "unknown", f"failed fetch returning [] must be 'unknown', got {page['complete']}"


def fixture_h_continuity_and_reply_gate(disabled: Optional[Set[str]] = None) -> None:
    # 1. Both-ends / middle gap continuity check.
    gapped = [
        {"id": "m10", "seq": 10, "author": "amos", "text": "msg 10"},
        {"id": "m7", "seq": 7, "author": "aerial", "text": "msg 7"},
    ]
    gapped_page = wrap_list_page(
        raw_items=gapped,
        requested_limit=25,
        expected_seq_step=True,
        disabled_checks=disabled,
    )
    assert gapped_page["complete"] == "no", f"middle gap missed: {gapped_page}"
    assert gapped_page["missing_end"] == "middle"

    # 2. Reply gate reads ONLY page['complete'] (never overrides from raw fields).
    store_cap_page = wrap_list_page(
        raw_items=_make_msgs(40, text_len=20, start_seq=140),
        requested_limit=100,
        api_max=100,
        store_cap=40,
    )
    assert store_cap_page["complete"] == "unknown"
    gate_unknown = evaluate_reply_gate(
        store_cap_page,
        target_id="m140",
        disabled_checks=disabled,
    )
    assert gate_unknown["action"] == "abstain", f"gate overrode complete='unknown': {gate_unknown}"

    # 3. Duplicate check matches strictly on reply_to == target_id (not author or quote).
    clean_with_quote_and_same_author = {
        "complete": "yes",
        "items": [
            {"id": "m1", "author": "amos", "text": "Can you verify the release?", "reply_to": None},
            {"id": "m2", "author": "amos", "text": "Same author follow-up", "reply_to": None},
            {"id": "m3", "author": "aerial", "text": "> Can you verify the release? looks odd", "reply_to": None},
        ],
        "truncated_items": [],
        "target_truncated": False,
        "missing_end": None,
    }
    gate_not_dup = evaluate_reply_gate(
        clean_with_quote_and_same_author,
        target_id="m1",
        target_text="Can you verify the release?",
        target_author="amos",
        disabled_checks=disabled,
    )
    assert gate_not_dup["action"] == "reply", f"false duplicate match on author/quote: {gate_not_dup}"

    with_real_reply = {
        "complete": "yes",
        "items": clean_with_quote_and_same_author["items"]
        + [{"id": "m4", "author": "zero", "text": "Verified.", "reply_to": "m1"}],
        "truncated_items": [],
        "target_truncated": False,
        "missing_end": None,
    }
    gate_dup = evaluate_reply_gate(
        with_real_reply,
        target_id="m1",
        target_text="Can you verify the release?",
        target_author="amos",
        disabled_checks=disabled,
    )
    assert gate_dup["action"] == "skip_duplicate", f"missed reply_to duplicate: {gate_dup}"

    # 4. Truncated target forces full fetch before replying.
    sliced_page = wrap_list_page(
        raw_items=[{"id": "m99", "seq": 99, "author": "amos", "text": "Z" * 700}],
        requested_limit=25,
        per_item_char_limit=600,
        target_id="m99",
    )
    gate_fetch = evaluate_reply_gate(sliced_page, target_id="m99", disabled_checks=disabled)
    assert gate_fetch["action"] == "fetch_target", f"truncated target did not force fetch: {gate_fetch}"

    # 5. Busy-room chatter: bounded single catch-up re-read (no livelock).
    newer_missing_page = {
        "complete": "no",
        "items": [],
        "truncated_items": [],
        "target_truncated": False,
        "missing_end": "newer",
    }
    reread_once = evaluate_reply_gate(
        newer_missing_page,
        target_id="m1",
        reread_count=0,
        max_rereads=1,
        busy_room_new_chatter=True,
        disabled_checks=disabled,
    )
    assert reread_once["action"] == "reread" and reread_once["next_reread_count"] == 1
    reread_stop = evaluate_reply_gate(
        newer_missing_page,
        target_id="m1",
        reread_count=1,
        max_rereads=1,
        busy_room_new_chatter=True,
        disabled_checks=disabled,
    )
    assert reread_stop["action"] == "abstain", f"busy-room reread livelocked: {reread_stop}"


# Map each check to the specific fixture that must FAIL loudly when that check is disabled.
CHECK_TO_FIXTURE: Dict[str, Callable[[Optional[Set[str]]], None]] = {
    "failed_fetch": fixture_g_failed_fetch_empty_list,
    "untrusted_counts": fixture_f_untrusted_self_reported_counts,
    "n_plus_one_probe": fixture_b_n_plus_one_and_api_cap,
    "store_cap": fixture_d_store_cap_and_byte_budget,
    "post_fetch_filter": fixture_e_post_fetch_filter,
    "per_item_slice": fixture_c_per_item_slice,
    "byte_budget": fixture_d_store_cap_and_byte_budget,
    "continuity_both_ends": fixture_h_continuity_and_reply_gate,
    "reply_gate_sole_complete": fixture_h_continuity_and_reply_gate,
    "reply_gate_target_id_only": fixture_h_continuity_and_reply_gate,
    "reply_gate_target_full_fetch": fixture_h_continuity_and_reply_gate,
    "reply_gate_bounded_reread": fixture_h_continuity_and_reply_gate,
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
        ("b_n_plus_one_and_api_cap", fixture_b_n_plus_one_and_api_cap),
        ("c_per_item_slice", fixture_c_per_item_slice),
        ("d_store_cap_and_byte_budget", fixture_d_store_cap_and_byte_budget),
        ("e_post_fetch_filter", fixture_e_post_fetch_filter),
        ("f_untrusted_self_reported_counts", fixture_f_untrusted_self_reported_counts),
        ("g_failed_fetch_empty_list", fixture_g_failed_fetch_empty_list),
        ("h_continuity_and_reply_gate", fixture_h_continuity_and_reply_gate),
    ]
    for name, fn in fixtures:
        fn(None)
        print(f"PASS [fixture:{name}]")

    run_ablation_suite()
    print(f"OK: {len(fixtures)} fixtures and {len(ALL_CHECKS)} ablation checks verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
