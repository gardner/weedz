"""PlantCLEF 2024 publisher val/test target recall and wrong-subject false alarms for v6 Cascade."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

from weedz.validation.gates import apply_development_gates, cohort_sha256, prefixed
from weedz.validation.inat2021 import CUE_CEILING, WORST_SPECIES
from weedz.validation.inat2021_data import NEGATIVE_STRATA, TARGETS, subject_stratum
from weedz.validation.metrics import Rate, rate
from weedz.validation.plantclef2024_data import (
    IMAGE_BASE,
    LABELS_PATH,
    LABELS_SHA256,
    SAMPLE_SALT,
    Photo,
    labels_file,
    load_photos,
    prepare_images,
    select_photos,
)
from weedz.validation.registry import Check, RunContext, register
from weedz.validation.scorecard import CheckResult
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

SPECIES_ID = "plantclef2024-v6-target-species"
FALSE_ALARMS = "plantclef2024-v6-target-false-alarms"
DATASET = "PlantCLEF 2024 single-plant publisher val/test"
STAGES = {SPECIES_ID: "species-identification", FALSE_ALARMS: "target-false-alarms"}
FAMILY_SAMPLE_SALT = "weedz-plantclef2024-same-family-v1"
FAMILY_BUDGET = 500
OTHER_BUDGET_V6 = 500
HEADLINE_RECALL = ("v6_balanced_recall", "v6_high_precision_recall")
HEADLINE_FALSE_ALARMS = ("v6_balanced_wrong_subject",)
Predictor = Callable[[list[Photo]], list[V6Evidence]]

LIMITS: tuple[str, ...] = (
    "Labels identify the photographed subject, not every plant in the frame. A different "
    "labelled subject supports a wrong-subject target suggestion, never scene-level absence.",
    "Publisher learn_tag train photos are excluded. Development regression gates are fitted on "
    "publisher val and evaluated on publisher test.",
    "v6a reuses the PlantCLEF2024 DINOv2 ViT-B/14 backbone (trained by organisers on learn_tag "
    "train only) and v6b reuses Pl@ntDINO ViT-L/16-290M. Both heads were fine-tuned on New "
    "Zealand iNaturalist flora (NZ_65_CLASSES) with SigLIP 2 Stage-2 non-plant verification.",
    "Only 20 val/test photos per target species (10 val, 10 test). Single-plant European "
    "portraits do not measure New Zealand multi-species clutter or deployment prevalence.",
    "The false-alarm cohort includes all 20 lookalikes, all 214 same-genus subjects, plus "
    "deterministic salted-hash samples of 500 same-family and 500 other-plant subjects.",
    "The publisher supplies no per-image checksums. First HTTPS downloads establish local "
    "SHA-256 receipts; every replay verifies those bytes and all six v6 model checksums.",
)

RECALL_METHODS: dict[str, Callable[[V6Evidence], str | None]] = {
    "v6_ensemble_top1": lambda ev: next(iter(ev.ranked_watchlist("ensemble")), None),
    "v6_balanced": lambda ev: ev.top_alert("ensemble", min_tier="balanced"),
    "v6_high_precision": lambda ev: ev.top_alert("ensemble", min_tier="high_precision"),
    "v6a_balanced": lambda ev: ev.top_alert("v6a", min_tier="balanced"),
    "v6b_balanced": lambda ev: ev.top_alert("v6b", min_tier="balanced"),
}
FALSE_ALARM_METHODS: dict[str, Callable[[V6Evidence], str | None]] = {
    "v6_balanced": lambda ev: ev.top_alert("ensemble", min_tier="balanced"),
    "v6_high_precision": lambda ev: ev.top_alert("ensemble", min_tier="high_precision"),
    "v6a_balanced": lambda ev: ev.top_alert("v6a", min_tier="balanced"),
    "v6b_balanced": lambda ev: ev.top_alert("v6b", min_tier="balanced"),
}


def evidence_identity(context: RunContext) -> str:
    return v6_fingerprint(Path("validation/plantclef2024_v6.py"), context.device, force_deep=True)


def select_v6_photos(photos: list[Photo], *, targets: bool) -> list[Photo]:
    if targets:
        return select_photos(photos, targets=True)
    groups: dict[str, list[Photo]] = defaultdict(list)
    for photo in photos:
        groups[subject_stratum(photo.item)].append(photo)
    others = sorted(
        groups["other_plants"],
        key=lambda p: hashlib.sha256(f"{SAMPLE_SALT}:{p.item.source_id}".encode()).digest(),
    )[:OTHER_BUDGET_V6]
    same_family = sorted(
        groups["same_family"],
        key=lambda p: hashlib.sha256(f"{FAMILY_SAMPLE_SALT}:{p.item.source_id}".encode()).digest(),
    )[:FAMILY_BUDGET]
    combined = groups["lookalike"] + groups["same_genus"] + same_family + others
    return sorted(combined, key=lambda p: p.item.source_id)


def _score_species(rows: list[tuple[Photo, V6Evidence]]) -> list[Rate]:
    positives = [(p, ev) for p, ev in rows if subject_stratum(p.item) == "target"]
    lookalikes = [(p, ev) for p, ev in rows if subject_stratum(p.item) == "lookalike"]
    by_taxon: dict[str, list[tuple[Photo, V6Evidence]]] = defaultdict(list)
    for p, ev in positives:
        by_taxon[p.item.taxon].append((p, ev))
    by_look: dict[str, list[tuple[Photo, V6Evidence]]] = defaultdict(list)
    for p, ev in lookalikes:
        by_look[p.item.taxon].append((p, ev))

    metrics: list[Rate] = []
    for stratum, members in [("all", positives), *((t, by_taxon[t]) for t in TARGETS)]:
        for name, suggest in RECALL_METHODS.items():
            hits = sum(suggest(ev) == p.item.taxon for p, ev in members)
            metrics.append(rate(f"{name}_recall", hits, len(members), stratum=stratum))
    for name, suggest in RECALL_METHODS.items():
        for stratum, members in [("all", lookalikes), *sorted(by_look.items())]:
            hits = sum(suggest(ev) in TARGETS for _, ev in members)
            metrics.append(rate(f"{name}_confusion", hits, len(members), stratum=stratum))
    return metrics


def _score_false_alarms(rows: list[tuple[Photo, V6Evidence]], *, gate_ceiling: bool) -> list[Rate]:
    negatives = [(p, ev) for p, ev in rows if subject_stratum(p.item) != "target"]
    by_stratum: dict[str, list[tuple[Photo, V6Evidence]]] = defaultdict(list)
    by_taxon: dict[str, list[tuple[Photo, V6Evidence]]] = defaultdict(list)
    for p, ev in negatives:
        by_stratum[subject_stratum(p.item)].append((p, ev))
        by_taxon[p.item.taxon].append((p, ev))

    metrics: list[Rate] = []
    for name, suggest in FALSE_ALARM_METHODS.items():
        ceiling = CUE_CEILING if (gate_ceiling and name == "v6_high_precision") else None
        all_hits = sum(suggest(ev) in TARGETS for _, ev in negatives)
        metrics.append(
            rate(f"{name}_wrong_subject", all_hits, len(negatives), stratum="all", ceiling=ceiling)
        )
        for group in NEGATIVE_STRATA:
            members = by_stratum[group]
            hits = sum(suggest(ev) in TARGETS for _, ev in members)
            group_ceil = (
                CUE_CEILING
                if (gate_ceiling and name == "v6_high_precision" and group == "other_plants")
                else None
            )
            metrics.append(
                rate(f"{name}_wrong_subject", hits, len(members), stratum=group, ceiling=group_ceil)
            )
        worst = [
            rate(
                f"{name}_worst_species",
                sum(suggest(ev) in TARGETS for _, ev in members),
                len(members),
                stratum=taxon,
            )
            for taxon, members in by_taxon.items()
        ]
        metrics.extend(
            sorted((m for m in worst if m.successes), key=lambda m: (-m.successes, m.stratum))[
                :WORST_SPECIES
            ]
        )
    return metrics


def _split_metrics(rows: list[tuple[Photo, V6Evidence]], *, targets: bool) -> list[Rate]:
    metrics = _score_species(rows) if targets else _score_false_alarms(rows, gate_ceiling=True)
    for tag in ("val", "test"):
        members = [(p, ev) for p, ev in rows if p.publisher_split == tag]
        sub = (
            _score_species(members)
            if targets
            else _score_false_alarms(members, gate_ceiling=(tag == "test"))
        )
        metrics.extend(prefixed(sub, tag))
    return metrics


def run_check(
    check: str,
    context: RunContext,
    photos: list[Photo],
    predictor: Predictor,
    *,
    inputs: dict[str, str] | None = None,
) -> CheckResult:
    if context.limit is not None and context.limit < 1:
        raise ValueError("PlantCLEF v6 smoke limit must be positive")
    targets = check == SPECIES_ID
    selected = select_v6_photos(photos, targets=targets)[: context.limit]
    evidence = predictor(selected)
    rows = list(zip(selected, evidence, strict=True))
    counts = Counter(f"{p.publisher_split}/{subject_stratum(p.item)}" for p in selected)
    config: dict[str, str | int | float | bool] = {
        **v6_library_versions(),
        "model": "v6-Ensemble (0.40 PlantCLEF ViT-B/14 518px + 0.60 Pl@ntDINO 768px + SigLIP2)",
        "ensemble_weights": f"{WEIGHT_A:.2f}/{WEIGHT_B:.2f}",
        "triage_threshold": TRIAGE_THRESHOLD,
        "force_deep_multiscale": True,
        "publisher_split": "val development; test held-out",
        "image_backup_url_base": IMAGE_BASE,
        "targets": json.dumps(TARGETS),
        "other_plants_budget": OTHER_BUDGET_V6,
        "other_plants_sample_salt": SAMPLE_SALT,
        "same_family_budget": FAMILY_BUDGET,
        "same_family_sample_salt": FAMILY_SAMPLE_SALT,
        "wrong_subject_cue_ceiling": CUE_CEILING,
        "device": context.device,
        "sample_limit_applied": context.limit is not None,
        "scored_subjects": len(selected),
        "scored_observations": len({p.observation_id for p in selected}),
        "scored_cohort_counts": json.dumps(counts, sort_keys=True),
        "recorded_inference_seconds": round(sum(ev.inference_seconds for ev in evidence), 3),
        "evidence_identity": evidence_identity(context),
        "gate_split_policy": "publisher val development; publisher test held-out",
        "cohort_sha256": cohort_sha256(
            (p.item.source_id, f"{p.publisher_split}/{p.item.taxon}") for p in selected
        ),
    }
    metrics = _split_metrics(rows, targets=targets)
    limits: list[str] = list(LIMITS)
    metrics = apply_development_gates(
        metrics,
        metrics,
        HEADLINE_RECALL if targets else HEADLINE_FALSE_ALARMS,
        config,
        limits,
        development_stratum="val",
        held_out_stratum="test",
    )
    return CheckResult(
        check=check,
        stage=STAGES[check],
        dataset=DATASET,
        split="validation",
        metrics=metrics,
        inputs=inputs or {},
        configuration=config,
        limits=limits,
    )


def _run(check: str, context: RunContext) -> CheckResult:
    csv_path = labels_file(context.data_root)
    inputs = {str(LABELS_PATH): LABELS_SHA256, **verify_v6_models(context.data_root)}
    photos = load_photos(csv_path)
    cache = context.cache_dir / "plantclef2024"

    def predictor(selected: list[Photo]) -> list[V6Evidence]:
        inputs["plantclef2024/scored images (SHA-256 of per-file digests)"] = prepare_images(
            cache, selected, delay=0.15
        )
        paths = [cache / p.item.file_name for p in selected]
        return predict_v6_cached(
            context, "plantclef2024-v6", evidence_identity(context), paths, force_deep=True
        )

    return run_check(check, context, photos, predictor, inputs=inputs)


register(
    Check(
        SPECIES_ID,
        STAGES[SPECIES_ID],
        DATASET,
        lambda ctx: _run(SPECIES_ID, ctx),
        "Target recall and lookalike confusion for v6 Cascade on PlantCLEF 2024 val/test",
    )
)
register(
    Check(
        FALSE_ALARMS,
        STAGES[FALSE_ALARMS],
        DATASET,
        lambda ctx: _run(FALSE_ALARMS, ctx),
        "Wrong-subject target alarms for v6 Cascade on PlantCLEF 2024 val/test non-targets",
    )
)
