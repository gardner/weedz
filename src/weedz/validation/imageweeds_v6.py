"""ImageWeeds v2 primary138 benchmark for development-fitted Patch-MIL + point-seeded SAM 2.1."""

from __future__ import annotations

from collections.abc import Sequence

from PIL import Image

from weedz.contract import Annotation
from weedz.region_evaluation.geometry import Box, box_iou
from weedz.region_evaluation.matching import Matching, match_regions
from weedz.segmentation import sam2 as sam2_meta
from weedz.validation.agri import Tallies, configuration
from weedz.validation.gates import cohort_sha256, hash_split_metrics
from weedz.validation.imageweeds import BUDGET, IOU, LIMITS, Item, load_items
from weedz.validation.imageweeds_v6_models import (
    IMAGEWEEDS_SPECIES,
    NMS_IOU,
    PEAK_PER_SPECIES,
    PEAK_PROPOSAL_FLOOR,
    PROPOSAL_CAP,
    ImageWeedsV6Evidence,
    PeakProposal,
    predict_items,
    verify_models,
)
from weedz.validation.metrics import Rate
from weedz.validation.registry import Check, RunContext, register
from weedz.validation.scorecard import CheckResult
from weedz.validation.splits import split_of

REGIONS_V6 = "imageweeds-v6-region-recovery"
SPECIES_V6 = "imageweeds-v6-species"
POINT_TOLERANCE = 0.02


def _strata(item: Item, note: Annotation) -> tuple[str, ...]:
    return "all", f"crop:{item.crop}", f"taxon:{note.taxon}"


def _point_in_box(peak_xy: tuple[float, float], box: Box, size: tuple[int, int]) -> bool:
    w, h = size
    px, py = peak_xy[0] * w, peak_xy[1] * h
    tx, ty = POINT_TOLERANCE * w, POINT_TOLERANCE * h
    return (box[0] - tx) <= px <= (box[2] + tx) and (box[1] - ty) <= py <= (box[3] + ty)


def _matching(item: Item, proposals: Sequence[PeakProposal]) -> Matching:
    boxes = [p.box for p in proposals[:BUDGET]]
    overlaps = [
        [box_iou(note.box, bx) for bx in boxes] for note in item.boxes if note.box is not None
    ]
    return match_regions(overlaps, threshold=IOU, proposal_count=len(boxes))


def region_metrics_v6(
    items: Sequence[Item], evidence_map: dict[str, ImageWeedsV6Evidence]
) -> list[Rate]:
    tally = Tallies()
    for item in items:
        ev = evidence_map[item.source_id]
        with Image.open(item.image) as im:
            size = im.size
        hits = {m.truth for m in _matching(item, ev.proposals).matches}
        cand_peaks = [p.peak_xy for p in ev.proposals]
        for index, note in enumerate(item.boxes):
            if note.box is None:
                continue
            strata = _strata(item, note)
            sp_peak = ev.species_peaks.get(note.taxon or "")
            all_peaks = ([sp_peak] if sp_peak is not None else []) + cand_peaks
            in_box = any(_point_in_box(pk, note.box, size) for pk in all_peaks)
            tally.add("peak_in_box_recall", in_box, strata)
            tally.add("sam2_box_recall", index in hits, strata)
    return tally.metrics()


def species_metrics_v6(
    items: Sequence[Item], evidence_map: dict[str, ImageWeedsV6Evidence]
) -> list[Rate]:
    tally = Tallies()
    tally.counts["conditional_top1", "all"] = [0, 0]
    for item in items:
        ev = evidence_map[item.source_id]
        matched = {m.truth: m.proposal for m in _matching(item, ev.proposals).matches}
        ranked_all = [
            sp for sp, _ in sorted(ev.species_probs.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        top1 = set(ranked_all[:1])
        present = {note.taxon for note in item.boxes if note.taxon is not None}

        for index, note in enumerate(item.boxes):
            strata = _strata(item, note)
            correct = False
            if index in matched:
                prop = ev.proposals[matched[index]]
                correct = prop.species == note.taxon
                tally.add("conditional_top1", correct, strata)
            tally.add("localized_and_identified", correct, strata)

        for taxon in sorted(present):
            strata = ("all", f"crop:{item.crop}", f"taxon:{taxon}")
            tally.add("image_species_top1_recall", taxon in top1, strata)
            is_bal = ev.species_tiers.get(taxon) in {"balanced", "high_precision"}
            is_hp = ev.species_tiers.get(taxon) == "high_precision"
            tally.add("image_species_balanced_recall", is_bal, strata)
            tally.add("image_species_high_precision_recall", is_hp, strata)

        for taxon in IMAGEWEEDS_SPECIES:
            if taxon not in present:
                strata = ("all", f"crop:{item.crop}", f"taxon:{taxon}")
                is_bal = ev.species_tiers.get(taxon) in {"balanced", "high_precision"}
                is_hp = ev.species_tiers.get(taxon) == "high_precision"
                tally.add("image_species_balanced_false_alarm_rate", is_bal, strata)
                tally.add("image_species_high_precision_false_alarm_rate", is_hp, strata)
    return tally.metrics()


def _build_result(
    context: RunContext,
    name: str,
    items: list[Item],
    inputs: dict[str, str],
    aliases: int,
    metrics: list[Rate],
    runtime: dict[str, str],
) -> CheckResult:
    is_species = name == SPECIES_V6
    config: dict[str, str | int | float | bool] = {
        **configuration(context),
        **runtime,
        "model": "PatchMilDetector (Pl@ntDINO 768px 48x48, dev-only weak presence) + SAM 2.1 tiny",
        "training_split": "ImageWeeds v2 primary138 development ONLY (0 boxes, 0 held-out images)",
        "classifier_vocabulary": "five ImageWeeds weed species (closed-set multi-label sigmoid)",
        "sam2_code_revision": sam2_meta.CODE_REVISION,
        "sam2_config": sam2_meta.CONFIG,
        "peak_proposal_floor": PEAK_PROPOSAL_FLOOR,
        "peaks_per_species": PEAK_PER_SPECIES,
        "proposal_nms_iou": NMS_IOU,
        "proposal_budget": PROPOSAL_CAP,
        "box_iou_threshold": IOU,
        "images": len(items),
        "boxes": sum(len(item.boxes) for item in items),
        "quarantined_alias_records": aliases,
        "invalid_geometry_images": 1,
        "gate_split_policy": (
            "ungated comparison: development split is in-sample for v6-patch-mil-dev"
        ),
        "cohort_sha256": cohort_sha256(
            (i.source_id, f"{split_of(i.source_id)}/{i.crop}") for i in items
        ),
    }
    limits = [
        *LIMITS,
        "Ungated comparison (like danish-roadside-publisher-baseline): PatchMilDetector weights "
        "and thresholds were fitted on the 71 development images (weak image-level species "
        "presence only; zero boxes, zero held-out images), so development counts are in-sample "
        "and cannot set an unbiased development_floor. Evaluate held-out rows only.",
        "The closed-set head covers only the five ImageWeeds weed classes, so five-slot top-5 "
        "metrics are omitted as tautological; top-1 and calibrated balanced/high-precision "
        "operating points are reported instead.",
        "SAM 2.1 Hiera tiny masks are seeded solely at Patch-MIL heatmap local maxima without "
        "text prompts. False-alarm rows treat unlabelled species among the five ImageWeeds "
        "weeds as absent; partial source labelling makes that an upper bound.",
    ]
    return CheckResult(
        check=name,
        stage="species-identification" if is_species else "region-proposals",
        dataset="ImageWeeds v2 primary138",
        split="validation",
        metrics=metrics,
        inputs=inputs | verify_models(context.data_root),
        configuration=config,
        limits=limits,
    )


def run_regions(context: RunContext) -> CheckResult:
    items, inputs, aliases = load_items(context)
    evidence_map, runtime = predict_items(context, items)
    metrics = hash_split_metrics(
        items,
        lambda members: region_metrics_v6(members, evidence_map),
        lambda item: item.source_id,
    )
    return _build_result(context, REGIONS_V6, items, inputs, aliases, metrics, runtime)


def run_species(context: RunContext) -> CheckResult:
    items, inputs, aliases = load_items(context)
    evidence_map, runtime = predict_items(context, items)
    metrics = hash_split_metrics(
        items,
        lambda members: species_metrics_v6(members, evidence_map),
        lambda item: item.source_id,
    )
    return _build_result(context, SPECIES_V6, items, inputs, aliases, metrics, runtime)


register(
    Check(
        REGIONS_V6,
        "region-proposals",
        "ImageWeeds v2",
        run_regions,
        "Point-seeded SAM 2.1 box recovery from development-fitted Patch-MIL peaks",
    )
)
register(
    Check(
        SPECIES_V6,
        "species-identification",
        "ImageWeeds v2",
        run_species,
        "Weakly-supervised Patch-MIL species recall and conditional SAM 2.1 box ID",
    )
)
