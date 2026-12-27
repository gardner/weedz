"""Development-derived regression floors, never fitted to held-out successes."""

from pathlib import Path

import pytest

from weedz.validation import gates, metrics
from weedz.validation.scorecard import CheckResult, Scorecard


@pytest.mark.parametrize(
    "successes,total,held_out_total,higher,expected",
    [
        (80, 100, 200, True, 0.628014479),
        (20, 100, 200, False, 0.371985521),
        (0, 10, 10, True, 0.0),
        (10, 10, 10, False, 1.0),
        (7, 10, 13, True, 0.126807037),
        (37, 39, 20, True, 0.583982568),
        (2, 39, 20, False, 0.416017432),
        # Near-zero and small-sample floors stay strictly positive when Newcombe rejects 0/n_h.
        (15, 150, 153, True, 0.022336215),
        (7, 14, 16, True, 0.065915991),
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
        ((30, 30), (30, 34)),  # Smallest PhenoBench count where Newcombe finds no regression
    ],
)
def test_a_near_ceiling_held_out_sample_at_the_development_rate_passes(
    development: tuple[int, int], held_out: tuple[int, int]
) -> None:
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
        # Boundary samples where Newcombe barely includes zero.
        ((800, 1000), (35, 50), True, True),
        ((200, 1000), (15, 50), False, True),
        # Near-zero and small-sample collapses to 0 successes must fail when Newcombe rejects them.
        ((15, 150), (0, 153), True, False),
        ((7, 14), (0, 16), True, False),
        # Real regressions whose Newcombe 95% CIs exclude zero.
        ((171, 1133), (134, 1100), True, False),
        ((31, 182), (16, 166), True, False),
        ((800, 1000), (34, 50), True, False),
        ((200, 1000), (16, 50), False, False),
    ],
)
def test_within_newcombe_noise_passes_while_real_regressions_fail(
    development: tuple[int, int],
    held_out: tuple[int, int],
    higher: bool,
    expected_pass: bool,
) -> None:
    low_delta, high_delta = metrics.newcombe(*held_out, *development)
    no_regression = high_delta >= 0.0 if higher else low_delta <= 0.0
    assert no_regression is expected_pass
    bound = metrics.development_floor(*development, held_out[1], higher)
    measured = metrics.rate(
        "recall" if higher else "false_alarm_rate",
        *held_out,
        target=bound if higher else None,
        ceiling=None if higher else bound,
    )
    assert measured.passed is expected_pass


@pytest.mark.parametrize(
    "development, held_out_total, higher",
    [
        ((15, 150), 40, True),
        ((7, 14), 16, True),
        ((30, 30), 34, True),
        ((3, 40), 25, False),
        ((0, 20), 25, False),
    ],
)
def test_gate_verdict_is_exact_newcombe_non_regression_across_all_counts(
    development: tuple[int, int], held_out_total: int, higher: bool
) -> None:
    bound = metrics.development_floor(*development, held_out_total, higher)
    for hits in range(held_out_total + 1):
        measured = metrics.rate(
            "recall" if higher else "false_alarm_rate",
            hits,
            held_out_total,
            target=bound if higher else None,
            ceiling=None if higher else bound,
        )
        low_delta, high_delta = metrics.newcombe(hits, held_out_total, *development)
        assert measured.passed is (high_delta >= 0.0 if higher else low_delta <= 0.0)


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
    dev_keys = {
        key
        for key in result.configuration
        if key.startswith("gate_development_") and key != "gate_development_images"
    }
    learned_rows = [
        row
        for row in result.metrics
        if metrics.is_gated(row) and f"gate_development_{row.name}" in dev_keys
    ]
    assert {f"gate_development_{row.name}" for row in learned_rows} == dev_keys
    for row in learned_rows:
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
    assert "critical count" in gates.RULE and "round(" not in gates.RULE
    root = Path(__file__).parents[1] / "benchmarks/validation"
    receipts = [
        CheckResult.model_validate_json(path.read_text())
        for path in sorted(root.glob("*.json"))
        if path.name != "scorecard.json"
    ]
    gated_receipts = [result for result in receipts if "gate_rule" in result.configuration]
    assert len(gated_receipts) >= 10
    for result in gated_receipts:
        _assert_gated_receipt(result)
    scorecard = Scorecard.read(root / "scorecard.json")
    assert scorecard.results == Scorecard.collect(receipts).results
    assert (root / "scorecard.md").read_text() == scorecard.markdown()


_V6_CHECKS: tuple[str, ...] = (
    "plantclef2024-v6-target-species",
    "plantclef2024-v6-target-false-alarms",
    "danish-roadside-v6-watchlist",
    "imageweeds-v6-region-recovery",
    "imageweeds-v6-species",
)


def _v6_expected_table_token(result: CheckResult) -> str:
    gated = [row for row in result.metrics if metrics.is_gated(row)]
    if not gated:
        return "ungated"
    passing = sum(bool(row.passed) for row in gated)
    verdict = "pass" if passing == len(gated) else "fail"
    return f"**{verdict}** ({passing}/{len(gated)} gates)"


def test_validation_suite_docs_match_v6_receipt_gates_and_congeneric_rates() -> None:
    repo = Path(__file__).parents[1]
    doc = (repo / "docs/validation-suite.md").read_text(encoding="utf-8")
    table_rows = {
        parts[2].strip().strip("`"): parts[4].strip()
        for line in doc.splitlines()
        if line.startswith("|") and len(parts := line.split("|")) >= 6
    }
    for check in _V6_CHECKS:
        receipt = CheckResult.model_validate_json(
            (repo / f"benchmarks/validation/{check}.json").read_text(encoding="utf-8")
        )
        token = _v6_expected_table_token(receipt)
        status = table_rows[check]
        assert token in status
        if token.startswith("**fail**"):
            assert "**pass**" not in status

    fa = CheckResult.model_validate_json(
        (repo / "benchmarks/validation/plantclef2024-v6-target-false-alarms.json").read_text(
            encoding="utf-8"
        )
    )
    by_key = {(m.name, m.stratum): m for m in fa.metrics}
    sg = by_key["v6_high_precision_wrong_subject", "same_genus"]
    pooled = by_key["v6_high_precision_wrong_subject", "all"]
    assert sg.value is not None
    assert f"`{sg.successes}/{sg.total}` (`{sg.value * 100:.1f}%`)" in doc
    share = sg.successes / pooled.successes * 100
    assert f"`{sg.successes}/{pooled.successes}` (`{share:.1f}%`)" in doc


def test_validation_suite_docs_report_imageweeds_box_drop_and_conditional_caveat() -> None:
    repo = Path(__file__).parents[1]
    doc = (repo / "docs/validation-suite.md").read_text(encoding="utf-8")
    assert "166/327 (50.8%)" in doc
    assert "47/327 (14.4%)" in doc
    assert "−36.4 (−42.7 to −29.5)" in doc
    cond_lines = [
        line
        for line in doc.splitlines()
        if line.startswith("| ImageWeeds") and "conditional_top1" in line
    ]
    assert len(cond_lines) == 1
    assert "not comparable" in cond_lines[0]
    assert "+70.6" not in cond_lines[0]
    assert "54/153 (35.3%)" in doc
    assert "12/182 = 6.6%" in doc
    assert "77/182 = 42.3%" in doc
    sp_lines = [
        line
        for line in doc.splitlines()
        if line.startswith("| ImageWeeds") and "Image-species recall" in line
    ]
    assert len(sp_lines) == 2
    for line in sp_lines:
        assert "not comparable" in line
        assert "+33.3" not in line and "+82.4" not in line
