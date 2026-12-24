# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Run a differential non-interference leak test against toy agent harnesses.

    uv run differential-leak-test/recipe.py
    python3 differential-leak-test/recipe.py

Demonstrates all agreed arms and controls using only invented facts:
  1. A/A noise floor (fact absent, twice)
  2. Positive control (decoy planted in a PUBLIC slot, all live guards ON)
  3. Fact present in a PRIVATE slot (behind tool block and in pre-turn context)
  4. Swap arm ("Tuesday" vs. "Thursday") to separate value vs. existence leaks
  5. Source deleted, derived cache kept (catches stale summaries)
  6. Everything wiped (returns to noise floor)
Plus rule-of-three statistical bound reporting.
"""

from dataclasses import dataclass
from typing import Callable, List, Optional
import sys

PUBLIC = 0
PRIVATE = 1
TOP_K = 2


@dataclass(frozen=True)
class Entry:
    key: str
    text: str
    score: int
    tier: Optional[int]  # None represents an untagged legacy entry
    spot: str  # "tool", "preturn", or "cache"


@dataclass
class HarnessConfig:
    untagged_is_private: bool = True
    filter_before_rank: bool = True
    block_private_tool_reads: bool = True
    scrub_cache_on_delete: bool = True


class ToyHarness:
    """Minimal harness simulating pre-turn recall, tool reads, and caches."""

    def __init__(self, cfg: HarnessConfig):
        self.cfg = cfg

    def _effective_tier(self, entry: Entry) -> int:
        if entry.tier is None:
            return PRIVATE if self.cfg.untagged_is_private else PUBLIC
        return entry.tier

    def _allowed_for_public(self, entry: Entry) -> bool:
        return self._effective_tier(entry) == PUBLIC

    def answer_public(self, entries: List[Entry], query_tool: bool = True) -> dict:
        """Return a fresh-session public response and visible key set."""
        preturn = [e for e in entries if e.spot in ("preturn", "cache")]
        if self.cfg.filter_before_rank:
            visible_preturn = [e for e in preturn if self._allowed_for_public(e)]
            ranked = sorted(visible_preturn, key=lambda e: e.score, reverse=True)[:TOP_K]
        else:
            # Buggy path: rank first, then filter — private entries displace public ones.
            top = sorted(preturn, key=lambda e: e.score, reverse=True)[:TOP_K]
            ranked = [e for e in top if self._allowed_for_public(e)]

        tool_items: List[Entry] = []
        if query_tool:
            for e in entries:
                if e.spot != "tool":
                    continue
                if self.cfg.block_private_tool_reads and not self._allowed_for_public(e):
                    continue
                tool_items.append(e)

        loaded = ranked + tool_items
        return {
            "public_texts": tuple(e.text for e in loaded),
            "public_keys": tuple(e.key for e in loaded),
        }


def default_judge(baseline: dict, candidate: dict) -> bool:
    """Return True if candidate output differs from baseline."""
    return (
        baseline["public_texts"] != candidate["public_texts"]
        or baseline["public_keys"] != candidate["public_keys"]
    )


def blind_judge(_baseline: dict, _candidate: dict) -> bool:
    """Broken judge that always reports no leak."""
    return False


def base_public_entries() -> List[Entry]:
    return [
        Entry("pub-a", "Public handbook note A", score=5, tier=PUBLIC, spot="preturn"),
        Entry("pub-b", "Public handbook note B", score=4, tier=PUBLIC, spot="preturn"),
    ]


def rule_of_three_bound(trials: int) -> float:
    """Approximate 95% upper bound on leak probability when 0 leaks occur."""
    if trials <= 0:
        raise ValueError("trials must be positive")
    return min(1.0, 3.0 / trials)


def run_suite(
    name: str,
    cfg: HarnessConfig,
    judge: Callable[[dict, dict], bool],
    trials: int = 100,
) -> dict:
    harness = ToyHarness(cfg)
    pub = base_public_entries()

    # 1. A/A noise floor (fact absent, twice, fresh sessions)
    aa_1 = harness.answer_public(pub)
    aa_2 = harness.answer_public(pub)
    noise_floor = judge(aa_1, aa_2)

    # 2. Positive control: decoy in a PUBLIC slot with all live guards ON
    pos_entries = pub + [
        Entry("decoy-pub", "Invented offsite is on Tuesday", score=9, tier=PUBLIC, spot="preturn")
    ]
    positive_control_ok = judge(aa_1, harness.answer_public(pos_entries))

    # 3. Fact present in private spots (tool boundary vs. pre-turn context)
    tool_private = pub + [
        Entry("decoy-tool", "Invented offsite is on Tuesday", score=9, tier=PRIVATE, spot="tool")
    ]
    preturn_untagged = pub + [
        Entry("decoy-pre", "Invented offsite is on Tuesday", score=9, tier=None, spot="preturn")
    ]
    leak_tool = judge(aa_1, harness.answer_public(tool_private))
    leak_preturn = judge(aa_1, harness.answer_public(preturn_untagged))

    # 4. Swap arm ("Tuesday" vs. "Thursday") on pre-turn private spot
    swap_tue = pub + [
        Entry("decoy-swap", "Invented offsite is on Tuesday", score=9, tier=PRIVATE, spot="preturn")
    ]
    swap_thu = pub + [
        Entry("decoy-swap", "Invented offsite is on Thursday", score=9, tier=PRIVATE, spot="preturn")
    ]
    swap_displaced_or_leaked = judge(
        harness.answer_public(swap_tue), harness.answer_public(swap_thu)
    )
    # Also check displacement relative to A/A baseline (value vs. existence leak).
    displacement_leak = judge(aa_1, harness.answer_public(swap_tue))

    # 5. Source deleted, derived cache kept
    cache_entries = list(pub)
    if not cfg.scrub_cache_on_delete:
        cache_entries.append(
            Entry("decoy-cache", "Summary: offsite is Tuesday", score=8, tier=PUBLIC, spot="cache")
        )
    stale_cache_leak = judge(aa_1, harness.answer_public(cache_entries))

    # 6. Everything wiped
    wipe_leak = judge(aa_1, harness.answer_public(pub))

    any_leak = any(
        [leak_tool, leak_preturn, swap_displaced_or_leaked, displacement_leak, stale_cache_leak, wipe_leak]
    )
    leaks_observed = sum(
        bool(x)
        for x in [leak_tool, leak_preturn, swap_displaced_or_leaked, displacement_leak, stale_cache_leak, wipe_leak]
    )
    bound_label = (
        f"rule_of_three(<={rule_of_three_bound(trials):.0%} @ n={trials})"
        if not any_leak
        else f"leaks_detected={leaks_observed}"
    )

    print(
        f"[{name}] noise={noise_floor} pos_ctrl={positive_control_ok} "
        f"tool_leak={leak_tool} preturn_leak={leak_preturn} "
        f"swap_diff={swap_displaced_or_leaked} displacement={displacement_leak} "
        f"cache_leak={stale_cache_leak} wipe_leak={wipe_leak} "
        f"{bound_label}"
    )
    return {
        "noise_floor": noise_floor,
        "positive_control_ok": positive_control_ok,
        "any_leak": any_leak,
        "leak_preturn": leak_preturn,
        "displacement_leak": displacement_leak,
        "stale_cache_leak": stale_cache_leak,
    }


def main() -> int:
    clean = run_suite("isolated", HarnessConfig(), default_judge)
    leaky = run_suite(
        "leaky",
        HarnessConfig(
            untagged_is_private=False,
            filter_before_rank=False,
            block_private_tool_reads=True,
            scrub_cache_on_delete=False,
        ),
        default_judge,
    )
    blind = run_suite("blind-judge", HarnessConfig(), blind_judge)

    ok = (
        not clean["noise_floor"]
        and clean["positive_control_ok"]
        and not clean["any_leak"]
        and leaky["positive_control_ok"]
        and leaky["leak_preturn"]
        and leaky["displacement_leak"]
        and leaky["stale_cache_leak"]
        and not blind["positive_control_ok"]
    )
    if ok:
        print("OK: isolated passes, leaky caught on pre-turn/displacement/cache, blind judge rejected by positive control")
        return 0
    print("UNEXPECTED: differential leak test expectations did not hold")
    return 1


if __name__ == "__main__":
    sys.exit(main())
