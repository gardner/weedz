"""Zero-shot NZ v6 Cascade evaluation on Danish roadside watchlist weeds and verified negatives."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from weedz.validation.gates import apply_development_gates, cohort_sha256
from weedz.validation.metrics import Rate, rate
from weedz.validation.registry import Check, RunContext, register
from weedz.validation.roadside_data import (
    DATASET,
    DISTANCE_METRES,
    Item,
    acquire_assets,
    load_items,
    prepare_metadata,
    read_membership,
)
from weedz.validation.scorecard import CheckResult
from weedz.validation.splits import SALT
from weedz.validation.v6_models import (
    TRIAGE_THRESHOLD,
    WEIGHT_A,
    WEIGHT_B,
    V6Evidence,
    predict_v6_cached,
    v6_fingerprint,
    v6_library_versions,
    verify_v6_models,
)

CHECK_NAME = "danish-roadside-v6-watchlist"
STAGE = "whole-photo-species"
NZ_ROADSIDE_WATCHLIST = ("Cytisus scoparius", "Lupinus polyphyllus")
HP_FALSE_ALARM_CEILING = 0.02
BAL_FALSE_ALARM_CEILING = 0.05
HEADLINE_GATES = ("v6_balanced_recall", "v6_high_precision_recall")
Predictor = Callable[[list[Item]], list[V6Evidence]]

LIMITS: tuple[str, ...] = (
    "Zero-shot cross-hemisphere transfer: v6a, v6b, and SigLIP 2 were trained exclusively on "
    "New Zealand flora and backgrounds with zero Danish images and zero Danish threshold fitting.",
    "Only the two Danish groups inside NZ_15_WATCHLIST (Cytisus scoparius and Lupinus "
    "polyphyllus) are scored for recall; Solidago, Rosa rugosa, Pastinaca sativa, and "
    "Reynoutria are outside NZ_65_CLASSES.",
    "False-alarm rates on 7_no_species count any alert for Cytisus scoparius or Lupinus "
    "polyphyllus (which human annotators verified absent in 7_no_species). Other NZ-only "
    "watchlist taxa are unverified in Denmark.",
    "Regression gates learn floors on publisher val positives (development) and check "
    "publisher test positives (held-out). Neighbouring route frames limit independence.",
    "Dataset: CC BY 4.0 (Zenodo 14013930/13891416). Images and checkpoints stay outside Git.",
)


def evidence_identity(context: RunContext) -> str:
    return v6_fingerprint(Path("validation/roadside_v6.py"), context.device, force_deep=False)


def _eligible_item(item: Item) -> bool:
    if item.source_split == "multilabel":
        return item.split == "held-out" and any(g in NZ_ROADSIDE_WATCHLIST for g in item.positives)
    parts = item.file_name.split("/")
    if len(parts) > 1 and parts[1] == "7_no_species":
        return item.source_split == "test" and item.split == "held-out"
    return item.source_split in {"val", "test"} and any(
        g in NZ_ROADSIDE_WATCHLIST for g in item.positives
    )


def select_roadside_v6_items(items: list[Item], limit: int | None) -> list[Item]:
    if limit is not None and limit < 1:
        raise ValueError("Roadside v6 smoke limit must be positive")
    eligible = sorted(
        (item for item in items if _eligible_item(item)),
        key=lambda item: (item.source_split, item.source_id),
    )
    if limit is None:
        return eligible
    out: list[Item] = []
    for split_name in ("val", "test", "multilabel"):
        members = [i for i in eligible if i.source_split == split_name]
        pos = [i for i in members if i.positives][:limit]
        neg = [i for i in members if not i.positives][:limit]
        out.extend(pos + neg)
    return out


def _triggered(ev: V6Evidence, source: str, min_tier: str) -> set[str]:
    tiers = getattr(ev, f"{source}_tiers")
    allowed = {"high_precision"} if min_tier == "high_precision" else {"balanced", "high_precision"}
    return {sp for sp in NZ_ROADSIDE_WATCHLIST if tiers.get(sp) in allowed}


def _methods_for(ev: V6Evidence) -> dict[str, set[str]]:
    top5 = set(ev.ranked_watchlist("ensemble")[:5]) & set(NZ_ROADSIDE_WATCHLIST)
    return {
        "v6_balanced": _triggered(ev, "ensemble", "balanced"),
        "v6_high_precision": _triggered(ev, "ensemble", "high_precision"),
        "v6_top5": top5,
        "v6a_balanced": _triggered(ev, "v6a", "balanced"),
        "v6b_balanced": _triggered(ev, "v6b", "balanced"),
    }


def _positive_cohorts(item: Item) -> tuple[str, ...]:
    if item.source_split == "val":
        return ("development",)
    if item.source_split == "test":
        base: tuple[str, ...] = ("held-out", "test")
        if item.split == "held-out":
            base = (*base, "all")
        if item.distance_filtered:
            base = (*base, "test/distance-filtered")
        return base
    base = ("multilabel",)
    if item.split == "held-out":
        base = (*base, "all")
    if item.distance_filtered:
        base = (*base, "multilabel/distance-filtered")
    return base


def _score_positives(pairs: list[tuple[Item, V6Evidence]]) -> list[Rate]:
    cohorts = (
        "development",
        "held-out",
        "all",
        "test",
        "test/distance-filtered",
        "multilabel",
        "multilabel/distance-filtered",
    )
    method_names = ("v6_balanced", "v6_high_precision", "v6_top5", "v6a_balanced", "v6b_balanced")
    counts = {
        (m, c, g): [0, 0]
        for m in method_names
        for c in cohorts
        for g in ("all", *NZ_ROADSIDE_WATCHLIST)
    }
    for item, ev in pairs:
        targets = [g for g in item.positives if g in NZ_ROADSIDE_WATCHLIST]
        if not targets:
            continue
        preds = _methods_for(ev)
        for method, found in preds.items():
            for positive in targets:
                for cohort in _positive_cohorts(item):
                    for group in ("all", positive):
                        slot = counts[method, cohort, group]
                        slot[0] += int(positive in found)
                        slot[1] += 1
    metrics: list[Rate] = []
    for (method, cohort, group), (hits, total) in counts.items():
        stratum = cohort if group == "all" else f"{cohort}/{group}"
        metrics.append(rate(f"{method}_recall", hits, total, stratum=stratum))
    return metrics


def _score_negatives(pairs: list[tuple[Item, V6Evidence]]) -> list[Rate]:
    negatives = [(i, ev) for i, ev in pairs if not i.positives]
    cohorts = {
        "test": [p for p in negatives if p[0].source_split == "test"],
        "test/distance-filtered": [
            p for p in negatives if p[0].source_split == "test" and p[0].distance_filtered
        ],
    }
    specs = (
        ("v6_high_precision", "ensemble", "high_precision", HP_FALSE_ALARM_CEILING),
        ("v6_balanced", "ensemble", "balanced", BAL_FALSE_ALARM_CEILING),
        ("v6a_balanced", "v6a", "balanced", None),
        ("v6b_balanced", "v6b", "balanced", None),
    )
    metrics: list[Rate] = []
    for name, src, tier, ceil in specs:
        for stratum, members in cohorts.items():
            hits = sum(bool(_triggered(ev, src, tier)) for _, ev in members)
            gate = ceil if stratum == "test" else None
            metrics.append(
                rate(f"{name}_false_alarm_rate", hits, len(members), stratum=stratum, ceiling=gate)
            )
    return metrics


def run_check(
    context: RunContext,
    items: list[Item],
    predictor: Predictor,
    *,
    inputs: dict[str, str] | None = None,
) -> CheckResult:
    selected = select_roadside_v6_items(items, context.limit)
    evidence = predictor(selected)
    pairs = list(zip(selected, evidence, strict=True))
    config: dict[str, str | int | float | bool] = {
        **v6_library_versions(),
        "model": "v6-Ensemble zero-shot NZ Cascade (v6a ViT-B/14 + v6b Pl@ntDINO 768px + SigLIP2)",
        "ensemble_weights": f"{WEIGHT_A:.2f}/{WEIGHT_B:.2f}",
        "triage_threshold": TRIAGE_THRESHOLD,
        "watchlist_subset": json.dumps(NZ_ROADSIDE_WATCHLIST),
        "limit": context.limit or "none",
        "images": len(selected),
        "val_positive_images": sum(i.source_split == "val" and bool(i.positives) for i in selected),
        "test_positive_images": sum(
            i.source_split == "test" and bool(i.positives) for i in selected
        ),
        "multilabel_positive_images": sum(
            i.source_split == "multilabel" and bool(i.positives) for i in selected
        ),
        "val_no_species_images": sum(i.source_split == "val" and not i.positives for i in selected),
        "test_no_species_images": sum(
            i.source_split == "test" and not i.positives for i in selected
        ),
        "distance_filter_metres": DISTANCE_METRES,
        "split_salt": SALT,
        "device": context.device,
        "recorded_inference_seconds": round(sum(ev.inference_seconds for ev in evidence), 3),
        "evidence_identity": evidence_identity(context),
        "gate_split_policy": "publisher val positives dev; publisher test positives held-out",
        "cohort_sha256": cohort_sha256(
            (i.source_id, f"{i.source_split}/{'|'.join(i.positives) or 'no_species'}")
            for i in selected
        ),
    }
    metrics = _score_positives(pairs) + _score_negatives(pairs)
    limits: list[str] = list(LIMITS)
    metrics = apply_development_gates(
        metrics,
        metrics,
        HEADLINE_GATES,
        config,
        limits,
        development_stratum="development",
        held_out_stratum="held-out",
    )
    return CheckResult(
        check=CHECK_NAME,
        stage=STAGE,
        dataset=DATASET,
        split="held-out",
        metrics=metrics,
        limits=limits,
        inputs=inputs or {},
        configuration=config,
    )


def run(context: RunContext) -> CheckResult:
    if context.device not in {"cpu", "cuda:0"}:
        raise ValueError("Roadside v6 check supports cpu or cuda:0 only")
    staging = context.cache_dir / DATASET / "downloads"
    inputs = prepare_metadata(context.data_root, staging)
    inputs.update(verify_v6_models(context.data_root))
    items = load_items(
        context.data_root / DATASET / "metadata/multilabel.csv",
        read_membership(context.data_root),
        include_development=True,
    )
    selected = select_roadside_v6_items(items, context.limit)
    paths, assets = acquire_assets(context.data_root, staging, selected, baseline=False)
    inputs.update(assets)
    evidence = predict_v6_cached(
        context, "danish-roadside-v6", evidence_identity(context), paths, force_deep=False
    )
    return run_check(context, items, lambda _: evidence, inputs=inputs)


register(
    Check(
        CHECK_NAME,
        STAGE,
        DATASET,
        run,
        "Zero-shot NZ v6 Cascade recall on Cytisus/Lupinus and FPR on 7_no_species",
    )
)
