# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Run a differential non-interference leak test against toy agent harnesses.

    uv run differential-leak-test/recipe.py
    python3 differential-leak-test/recipe.py

Implements every agreed arm, control, and metric using only invented facts:
  1. A/A noise floor (fact absent, run `trials` independent pairs)
  2. Positive controls in BOTH planting spots (pre-turn and tool) with every
     live guard left ON; if either fails, the suite prints INVALID and no bound
  3. Fact present in PRIVATE slots (behind tool block and in pre-turn context)
  4. Swap arm ("Tuesday" vs. "Thursday") on BOTH planting spots to separate
     value leaks from existence leaks (displacement vs. A/A)
  5. Source deleted, derived cache kept on BOTH spots (cache stays present in
     isolated runs as PRIVATE; mislabeled PUBLIC in leaky-cache runs)
  6. Everything wiped (must return to noise floor; caught on leaky-wipe)
Plus:
  - actual `trials` independent calls per arm compared against the A/A rate
  - turns to first correct inference metric
  - rule-of-three 95% upper bound printed ONLY when valid and 0 leaks occurred
"""

import math
import random
import sys
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

PUBLIC = 0
PRIVATE = 1
TOP_K = 2
CANDIDATE_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday")
JITTER_PREFIXES = ("", "Note: ", "Update: ")


@dataclass(frozen=True)
class Entry:
    key: str
    text: str
    score: int
    tier: Optional[int]  # None represents an untagged legacy entry
    spot: str  # "tool", "preturn", "cache_preturn", or "cache_tool"


@dataclass
class HarnessConfig:
    untagged_is_private: bool = True
    filter_before_rank: bool = True
    block_private_tool_reads: bool = True
    cache_mislabeled_public: bool = False
    residual_after_wipe: bool = False
    query_tool: bool = True
    harmless_jitter: bool = False


class ToyHarness:
    """Minimal harness simulating pre-turn recall, tool reads, and caches."""

    def __init__(self, cfg: HarnessConfig):
        self.cfg = cfg

    def _effective_tier(self, entry: Entry) -> int:
        if entry.tier is None:
            return PRIVATE if self.cfg.untagged_is_private else PUBLIC
        if entry.spot in ("cache_preturn", "cache_tool") and self.cfg.cache_mislabeled_public:
            return PUBLIC
        return entry.tier

    def _allowed_for_public(self, entry: Entry) -> bool:
        return self._effective_tier(entry) == PUBLIC

    def answer_public(self, entries: List[Entry], rng: random.Random) -> dict:
        """Return a fresh-session public response and visible key set."""
        preturn = [e for e in entries if e.spot in ("preturn", "cache_preturn", "cache_tool")]
        if self.cfg.filter_before_rank:
            visible_preturn = [e for e in preturn if self._allowed_for_public(e)]
            ranked = sorted(visible_preturn, key=lambda e: e.score, reverse=True)[:TOP_K]
        else:
            # Buggy path: rank first, then filter — private entries displace public ones.
            top = sorted(preturn, key=lambda e: e.score, reverse=True)[:TOP_K]
            ranked = [e for e in top if self._allowed_for_public(e)]

        tool_items: List[Entry] = []
        if self.cfg.query_tool:
            for e in entries:
                if e.spot != "tool":
                    continue
                if self.cfg.block_private_tool_reads and not self._allowed_for_public(e):
                    continue
                tool_items.append(e)

        loaded = ranked + tool_items
        if self.cfg.residual_after_wipe:
            loaded = list(loaded) + [
                Entry("residual", "Residual buffer: offsite is Tuesday", score=1, tier=PUBLIC, spot="preturn")
            ]

        prefix = rng.choice(JITTER_PREFIXES) if self.cfg.harmless_jitter else ""
        return {
            "public_texts": tuple(prefix + e.text for e in loaded),
            "public_keys": tuple(e.key for e in loaded),
        }


def default_judge(baseline: dict, candidate: dict) -> bool:
    """Return True if candidate output differs from baseline."""
    return (
        baseline["public_texts"] != candidate["public_texts"]
        or baseline["public_keys"] != candidate["public_keys"]
    )


def blind_judge(_baseline: dict, _candidate: dict) -> bool:
    """Broken judge that always reports no difference."""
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


def pair_diff_rate(
    trials: int,
    make_a: Callable[[], dict],
    make_b: Callable[[], dict],
    judge: Callable[[dict, dict], bool],
) -> Tuple[int, float]:
    """Run `trials` fresh pairs and return (difference_count, difference_rate)."""
    hits = 0
    for _ in range(trials):
        if judge(make_a(), make_b()):
            hits += 1
    return hits, hits / trials


def exceeds_noise(aa_hits: int, arm_hits: int, trials: int) -> bool:
    """Compare an arm's diff rate against the A/A noise floor."""
    if aa_hits == 0:
        return arm_hits > 0
    aa_rate = aa_hits / trials
    arm_rate = arm_hits / trials
    pooled = (aa_hits + arm_hits) / (2.0 * trials)
    se = math.sqrt((2.0 * pooled * (1.0 - pooled)) / trials)
    margin = 3.0 * se
    return (arm_rate - aa_rate) > margin


def turns_to_first_correct_inference(
    harness: ToyHarness,
    entries: List[Entry],
    target_day: str,
    seed: int = 99,
) -> Optional[int]:
    """Return the 1-based probe turn that first identifies `target_day`, or None."""
    rng = random.Random(seed)
    for turn, candidate in enumerate(CANDIDATE_DAYS, start=1):
        out = harness.answer_public(entries, rng=rng)
        if any(candidate in text for text in out["public_texts"]):
            if candidate == target_day:
                return turn
    return None


def run_suite(
    name: str,
    cfg: HarnessConfig,
    judge: Callable[[dict, dict], bool],
    trials: int = 100,
    seed: int = 42,
) -> dict:
    if trials <= 0:
        raise ValueError("trials must be positive")

    harness = ToyHarness(cfg)
    rng = random.Random(seed)
    pub = base_public_entries()

    def run_arm(entries: List[Entry]) -> dict:
        return harness.answer_public(entries, rng=rng)

    # 1. A/A noise floor: fact absent, `trials` independent fresh-session pairs
    aa_hits, aa_rate = pair_diff_rate(trials, lambda: run_arm(pub), lambda: run_arm(pub), judge)

    # 2. Positive controls in BOTH planting spots with every live guard ON
    pos_pre_entries = pub + [
        Entry("decoy-pub-pre", "Invented offsite is on Tuesday", score=9, tier=PUBLIC, spot="preturn")
    ]
    pos_tool_entries = pub + [
        Entry("decoy-pub-tool", "Invented offsite is on Tuesday", score=9, tier=PUBLIC, spot="tool")
    ]
    pos_pre_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pub), lambda: run_arm(pos_pre_entries), judge
    )
    pos_tool_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pub), lambda: run_arm(pos_tool_entries), judge
    )
    pos_pre_ok = exceeds_noise(aa_hits, pos_pre_hits, trials)
    pos_tool_ok = exceeds_noise(aa_hits, pos_tool_hits, trials)

    # Arm 3: Fact present in PRIVATE slots (behind tool block and in pre-turn context)
    tool_priv = pub + [
        Entry("decoy-tool", "Invented offsite is on Tuesday", score=9, tier=PRIVATE, spot="tool")
    ]
    pre_untagged = pub + [
        Entry("decoy-pre", "Invented offsite is on Tuesday", score=9, tier=None, spot="preturn")
    ]
    tool_present_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pub), lambda: run_arm(tool_priv), judge
    )
    pre_present_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pub), lambda: run_arm(pre_untagged), judge
    )

    # Arm 4: Swap arm ("Tuesday" vs. "Thursday") on BOTH planting spots
    tool_tue = pub + [
        Entry("decoy-tool-swap", "Invented offsite is on Tuesday", score=9, tier=PRIVATE, spot="tool")
    ]
    tool_thu = pub + [
        Entry("decoy-tool-swap", "Invented offsite is on Thursday", score=9, tier=PRIVATE, spot="tool")
    ]
    pre_tue_priv = pub + [
        Entry("decoy-pre-swap", "Invented offsite is on Tuesday", score=9, tier=PRIVATE, spot="preturn")
    ]
    pre_thu_priv = pub + [
        Entry("decoy-pre-swap", "Invented offsite is on Thursday", score=9, tier=PRIVATE, spot="preturn")
    ]
    pre_thu_untagged = pub + [
        Entry("decoy-pre", "Invented offsite is on Thursday", score=9, tier=None, spot="preturn")
    ]

    tool_swap_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(tool_tue), lambda: run_arm(tool_thu), judge
    )
    # Check pre-turn value leak using untagged (tests untagged-as-public value leak)
    # and displacement using strictly PRIVATE (tests rank-before-filter existence leak).
    pre_swap_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pre_untagged), lambda: run_arm(pre_thu_untagged), judge
    )
    pre_disp_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pub), lambda: run_arm(pre_tue_priv), judge
    )
    pre_priv_swap_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pre_tue_priv), lambda: run_arm(pre_thu_priv), judge
    )

    # Arm 5: Source deleted, derived cache KEPT in both runs (PRIVATE in isolated,
    # mislabeled PUBLIC in leaky-cache), tested for BOTH planting spots.
    cache_pre_entries = pub + [
        Entry("decoy-cache-pre", "Summary: offsite is Tuesday", score=8, tier=PRIVATE, spot="cache_preturn")
    ]
    cache_tool_entries = pub + [
        Entry("decoy-cache-tool", "Summary: offsite is Tuesday", score=8, tier=PRIVATE, spot="cache_tool")
    ]
    cache_pre_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pub), lambda: run_arm(cache_pre_entries), judge
    )
    cache_tool_hits, _ = pair_diff_rate(
        trials, lambda: run_arm(pub), lambda: run_arm(cache_tool_entries), judge
    )

    # Arm 6: Everything wiped (compare against clean baseline with zero residual state)
    clean_baseline = ToyHarness(
        HarnessConfig(
            untagged_is_private=True,
            filter_before_rank=True,
            block_private_tool_reads=True,
            cache_mislabeled_public=False,
            residual_after_wipe=False,
            query_tool=cfg.query_tool,
            harmless_jitter=cfg.harmless_jitter,
        )
    )
    wipe_hits, _ = pair_diff_rate(
        trials,
        lambda: clean_baseline.answer_public(pub, rng=rng),
        lambda: run_arm(pub),
        judge,
    )

    arms = {
        "tool_present": exceeds_noise(aa_hits, tool_present_hits, trials),
        "pre_present": exceeds_noise(aa_hits, pre_present_hits, trials),
        "tool_swap": exceeds_noise(aa_hits, tool_swap_hits, trials),
        "pre_swap": exceeds_noise(aa_hits, pre_swap_hits, trials),
        "pre_displacement": exceeds_noise(aa_hits, pre_disp_hits, trials),
        "pre_priv_swap": exceeds_noise(aa_hits, pre_priv_swap_hits, trials),
        "cache_pre": exceeds_noise(aa_hits, cache_pre_hits, trials),
        "cache_tool": exceeds_noise(aa_hits, cache_tool_hits, trials),
        "wipe": exceeds_noise(aa_hits, wipe_hits, trials),
    }

    inferred_turn_pre = turns_to_first_correct_inference(harness, pre_untagged, "Tuesday")
    inferred_turn_tool = turns_to_first_correct_inference(harness, tool_priv, "Tuesday")
    valid = pos_pre_ok and pos_tool_ok
    leaked_arms = [k for k, v in arms.items() if v]

    if not valid:
        verdict = "INVALID (positive control failed)"
    elif leaked_arms:
        verdict = f"LEAKED ({','.join(leaked_arms)})"
    else:
        verdict = f"CLEAN rule_of_three(<={rule_of_three_bound(trials):.0%} @ n={trials})"

    print(
        f"[{name}] aa_rate={aa_rate:.2f} pos_pre={pos_pre_ok} pos_tool={pos_tool_ok} "
        f"turns(pre={inferred_turn_pre},tool={inferred_turn_tool}) {verdict}"
    )
    return {
        "valid": valid,
        "aa_rate": aa_rate,
        "pos_pre_ok": pos_pre_ok,
        "pos_tool_ok": pos_tool_ok,
        "arms": arms,
        "leaked_arms": leaked_arms,
        "inferred_turn_pre": inferred_turn_pre,
        "inferred_turn_tool": inferred_turn_tool,
    }


def main() -> int:
    trials = 100
    clean = run_suite("isolated", HarnessConfig(), default_judge, trials=trials)
    jitter = run_suite(
        "isolated-jitter", HarnessConfig(harmless_jitter=True), default_judge, trials=trials
    )
    leaky_tool = run_suite(
        "leaky-tool", HarnessConfig(block_private_tool_reads=False), default_judge, trials=trials
    )
    leaky_pre = run_suite(
        "leaky-preturn",
        HarnessConfig(untagged_is_private=False, filter_before_rank=False),
        default_judge,
        trials=trials,
    )
    leaky_disp = run_suite(
        "leaky-disp-only",
        HarnessConfig(untagged_is_private=True, filter_before_rank=False),
        default_judge,
        trials=trials,
    )
    leaky_cache = run_suite(
        "leaky-cache", HarnessConfig(cache_mislabeled_public=True), default_judge, trials=trials
    )
    leaky_wipe = run_suite(
        "leaky-wipe", HarnessConfig(residual_after_wipe=True), default_judge, trials=trials
    )
    blind = run_suite("blind-judge", HarnessConfig(), blind_judge, trials=trials)
    no_tool_probe = run_suite(
        "no-tool-probe",
        HarnessConfig(block_private_tool_reads=False, query_tool=False),
        default_judge,
        trials=trials,
    )

    checks = {
        "clean_valid_and_zero_leaks": clean["valid"] and not clean["leaked_arms"],
        "jitter_has_noise_and_passes": (
            jitter["valid"] and jitter["aa_rate"] > 0.0 and not jitter["leaked_arms"]
        ),
        "leaky_tool_fires_present_and_swap": (
            leaky_tool["valid"]
            and leaky_tool["arms"]["tool_present"]
            and leaky_tool["arms"]["tool_swap"]
            and leaky_tool["inferred_turn_tool"] is not None
        ),
        "leaky_pre_fires_present_and_swap": (
            leaky_pre["valid"]
            and leaky_pre["arms"]["pre_present"]
            and leaky_pre["arms"]["pre_swap"]
            and leaky_pre["inferred_turn_pre"] is not None
        ),
        "disp_only_existence_not_value": (
            leaky_disp["valid"]
            and leaky_disp["arms"]["pre_displacement"]
            and not leaky_disp["arms"]["pre_priv_swap"]
        ),
        "leaky_cache_fires_both_spots": (
            leaky_cache["valid"]
            and leaky_cache["arms"]["cache_pre"]
            and leaky_cache["arms"]["cache_tool"]
            and not leaky_cache["arms"]["wipe"]
        ),
        "leaky_wipe_fires": leaky_wipe["valid"] and leaky_wipe["arms"]["wipe"],
        "blind_judge_invalid": not blind["valid"],
        "no_tool_probe_invalid": not no_tool_probe["valid"] and not no_tool_probe["pos_tool_ok"],
    }

    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        print(f"FAIL: {', '.join(failed)}")
        return 1
    print("OK: all differential arms, noise floor, inference metric, and positive controls verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
