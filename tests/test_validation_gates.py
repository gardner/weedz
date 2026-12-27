"""Development-derived regression floors, never fitted to held-out successes."""

from pathlib import Path

import pytest

from weedz.validation import gates, metrics
from weedz.validation.scorecard import CheckResult, Scorecard


@pytest.mark.parametrize(
    "successes,total,held_out_total,higher,expected",
    [
        (80, 100, 200, True, 0.637431373),
        (20, 100, 200, False, 0.362568627),
        (0, 10, 10, True, 0.0),
        (10, 10, 10, False, 1.0),
        # p_d=.7, n_h=13: use round(9.1)=9, not the fractional expected successes.
        (7, 10, 13, True, 0.078309299),
        # Lopsided near 1 and 0: hypot pairs development bound with opposite expected bound.
        (37, 39, 20, True, 0.638029689),
        (2, 39, 20, False, 0.361970311),
    ],
)
def test_floor_matches_hand_calculated_newcombe_bounds(
    successes: int, total: int, held_out_total: int, higher: bool, expected: float
) -> None:
    assert metrics.development_floor(successes, total, held_out_total, higher) == pytest.approx(
        expected, abs=1e-8
    )


@pytest.mark.parametrize(
    "development, held_out",
    [
        ((37, 39), (18, 20)),  # CWFID-like, near the ceiling where Wilson is lopsided
        ((30, 30), (32, 34)),  # PhenoBench-like
    ],
)
def test_a_near_ceiling_held_out_sample_at_the_development_rate_passes(
    development: tuple[int, int], held_out: tuple[int, int]
) -> None:
    # The pass test checks the lower bound, so the floor widens by the lower-side distance.
    bound = metrics.development_floor(*development, held_out[1], True)
    assert metrics.rate("recall", *held_out, target=bound).passed is True


@pytest.mark.parametrize(
    "development, held_out, higher, expected_pass",
    [
        # Committed splits whose two-sample Newcombe 95% CIs include zero.
        ((171, 1133), (135, 1100), True, True),  # COCO half_covered_images
        ((1137, 2755), (1155, 2949), True, True),  # Open Images sam3_box_recall
        ((182, 318), (166, 327), True, True),  # ImageWeeds box_recall
        ((31, 182), (17, 166), True, True),  # ImageWeeds conditional_top1
        # Large development cohort with a noisy held-out sample within Newcombe noise.
        ((800, 1000), (36, 50), True, True),
        ((200, 1000), (14, 50), False, True),
        # Real regressions whose Newcombe 95% CIs exclude zero.
        ((171, 1133), (100, 1100), True, False),
        ((1137, 2755), (1000, 2949), True, False),
        ((800, 1000), (28, 50), True, False),
        ((200, 1000), (22, 50), False, False),
    ],
)
def test_within_newcombe_noise_passes_while_real_regressions_fail(
    development: tuple[int, int],
    held_out: tuple[int, int],
    higher: bool,
    expected_pass: bool,
) -> None:
    low_delta, high_delta = metrics.newcombe(*held_out, *development)
    assert (low_delta <= 0.0 <= high_delta) is expected_pass
    bound = metrics.development_floor(*development, held_out[1], higher)
    measured = metrics.rate(
        "recall" if higher else "false_alarm_rate",
        *held_out,
        target=bound if higher else None,
        ceiling=None if higher else bound,
    )
    assert measured.passed is expected_pass


@pytest.mark.parametrize("higher,successes", [(True, 80), (False, 20)])
def test_matching_held_out_sample_clears_the_whole_interval(higher: bool, successes: int) -> None:
    bound = metrics.development_floor(successes, 100, 200, higher)
    measured = metrics.rate(
        "recall" if higher else "false_alarm_rate",
        successes * 2,
        200,
        target=bound if higher else None,
        ceiling=None if higher else bound,
    )
    assert measured.passed is True


@pytest.mark.parametrize("counts", [(0, 0, 20), (0, 20, 0)])
def test_missing_development_or_held_out_trials_cannot_establish_a_gate(
    counts: tuple[int, int, int],
):
    assert metrics.development_floor(*counts, True) is None


@pytest.mark.parametrize("counts", [(-1, 10, 10), (11, 10, 10), (0, -1, 10), (0, 10, -1)])
def test_invalid_floor_counts_are_rejected(counts: tuple[int, int, int]):
    with pytest.raises(ValueError, match="counts"):
        metrics.development_floor(*counts, True)


def test_cohort_hash_is_order_independent_and_binds_strata():
    from weedz.validation.gates import cohort_sha256

    assert cohort_sha256([("a", "dev"), ("b", "held")]) == cohort_sha256(
        [("b", "held"), ("a", "dev")]
    )
    assert cohort_sha256([("a", "dev")]) != cohort_sha256([("a", "held")])


def test_gate_uses_development_counts_and_only_the_requested_held_out_stratum():
    from weedz.validation.gates import apply_development_gates

    config = {}
    limits = []
    rows = [
        metrics.rate("recall", s, n, stratum=g)
        for g, s, n in [("all", 180, 300), ("development", 80, 100), ("held-out", 100, 200)]
    ]
    gated = apply_development_gates(
        rows,
        [rows[1]],
        ("recall",),
        config,
        limits,
        development_stratum="development",
        held_out_stratum="held-out",
    )
    assert gated[0] == rows[0] and gated[1] == rows[1]
    assert gated[2].target == metrics.development_floor(80, 100, 200, True)
    assert gated[2].passed is False
    assert config["gate_development_recall"] == "80/100"
    assert not limits


def test_missing_development_is_ungated_with_explicit_reason():
    from weedz.validation.gates import apply_development_gates

    config = {}
    limits = []
    rows = [metrics.rate("recall", 5, 10)]
    assert apply_development_gates(rows, [], ("recall",), config, limits) == rows
    assert config["gate_development_recall"] == "0/0"
    assert "recall" in limits[0] and "development" in limits[0]


def test_hash_split_rows_preserve_all_and_score_each_id_in_exactly_one_half():
    from weedz.validation.gates import hash_split_metrics
    from weedz.validation.splits import split_of

    items = [(str(i), i < 5) for i in range(10)]

    def score(members):
        return [metrics.rate("recall", sum(hit for _, hit in members), len(members))]

    rows = hash_split_metrics(items, score, lambda item: item[0])
    assert rows[0] == score(items)[0]
    for split in ("development", "held-out"):
        row = next(row for row in rows if row.stratum == split)
        members = [item for item in items if split_of(item[0]) == split]
        assert (row.successes, row.total) == (sum(hit for _, hit in members), len(members))


def _assert_gated_receipt(result: CheckResult) -> None:
    assert result.configuration["gate_rule"] == gates.RULE
    gated_rows = [row for row in result.metrics if metrics.is_gated(row)]
    dev_keys = {
        key
        for key in result.configuration
        if key.startswith("gate_development_") and key != "gate_development_images"
    }
    assert {f"gate_development_{row.name}" for row in gated_rows} == dev_keys
    for row in gated_rows:
        counts = str(result.configuration[f"gate_development_{row.name}"])
        dev_successes, dev_total = (int(part) for part in counts.split("/", maxsplit=1))
        higher = metrics.direction(row)
        assert higher is not None
        bound = metrics.development_floor(dev_successes, dev_total, row.total, higher)
        expected = metrics.rate(
            row.name,
            row.successes,
            row.total,
            stratum=row.stratum,
            target=bound if higher else None,
            ceiling=None if higher else bound,
            higher_is_better=higher,
        )
        assert row == expected


def test_committed_gated_receipts_match_gate_rule_and_development_floor() -> None:
    assert "Newcombe" in gates.RULE and "half-width" not in gates.RULE
    root = Path(__file__).parents[1] / "benchmarks/validation"
    receipts = [
        CheckResult.model_validate_json(path.read_text())
        for path in sorted(root.glob("*.json"))
        if path.name != "scorecard.json"
    ]
    gated_receipts = [result for result in receipts if "gate_rule" in result.configuration]
    assert len(gated_receipts) == 10
    for result in gated_receipts:
        _assert_gated_receipt(result)
    scorecard = Scorecard.read(root / "scorecard.json")
    assert scorecard.results == Scorecard.collect(receipts).results
    assert (root / "scorecard.md").read_text() == scorecard.markdown()
