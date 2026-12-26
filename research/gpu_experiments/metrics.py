"""Evaluation metrics for species detection, lookalike rejection, and spatial localization."""

from __future__ import annotations

from typing import Any

import numpy as np
from sklearn.metrics import average_precision_score, roc_auc_score

TARGETS = ("Clematis vitalba", "Cortaderia selloana", "Ulex europaeus")


def recall_at_fpr(y_true: np.ndarray, y_score: np.ndarray, max_fpr: float) -> tuple[float, float]:
    """Return (recall, threshold) at the lowest threshold achieving FPR <= max_fpr."""
    neg_scores = y_score[y_true == 0]
    pos_scores = y_score[y_true == 1]
    if len(neg_scores) == 0 or len(pos_scores) == 0:
        return 0.0, 0.0
    # Strict threshold: fraction of negatives > thresh must be <= max_fpr
    thresh = float(np.quantile(neg_scores, 1.0 - max_fpr, method="higher"))
    # Handle ties conservatively
    if float((neg_scores > thresh).mean()) > max_fpr:
        thresh = float(np.nextafter(thresh, np.inf))
    rec = float((pos_scores > thresh).mean())
    return rec, thresh


def evaluate_portrait_cohort(
    scores: np.ndarray,
    class_keys: list[str],
    targets: tuple[str, ...] = TARGETS,
) -> dict[str, Any]:
    """Evaluate 3-target detection vs lookalikes + incidental backgrounds on held-out NZ photos."""
    per_target: dict[str, dict[str, float]] = {}
    lookalike_keys = {
        "Cytisus scoparius",
        "Clematis paniculata",
        "Clematis forsteri",
        "Clematis foetida",
        "Austroderia",
        "Leptospermum scoparium",
        "Kunzea",
        "Phormium tenax",
    }
    cls_arr = np.array(class_keys)
    is_lookalike = np.array([c in lookalike_keys for c in class_keys])

    aps, r1s, r5s, r1_look = [], [], [], []
    for idx, t in enumerate(targets):
        y_bin = (cls_arr == t).astype(np.int32)
        s = scores[:, idx]
        ap = float(average_precision_score(y_bin, s))
        auc = float(roc_auc_score(y_bin, s))
        rec_1, th_1 = recall_at_fpr(y_bin, s, 0.01)
        rec_5, _ = recall_at_fpr(y_bin, s, 0.05)

        # Lookalike-only strictness: target vs all lookalikes (ignoring easy animal backgrounds)
        mask_tl = (cls_arr == t) | is_lookalike
        y_tl = (cls_arr[mask_tl] == t).astype(np.int32)
        s_tl = s[mask_tl]
        ap_tl = float(average_precision_score(y_tl, s_tl))
        rec_tl_2, _ = recall_at_fpr(y_tl, s_tl, 0.02)
        look_fpr_at_1 = float((s[is_lookalike] > th_1).mean()) if is_lookalike.any() else 0.0

        per_target[t] = {
            "pr_auc": round(ap, 4),
            "roc_auc": round(auc, 4),
            "recall_at_1pct_fpr": round(rec_1, 4),
            "recall_at_5pct_fpr": round(rec_5, 4),
            "vs_lookalikes_pr_auc": round(ap_tl, 4),
            "vs_lookalikes_rec_at_2pct_fpr": round(rec_tl_2, 4),
            "lookalike_fpr_at_global_1pct": round(look_fpr_at_1, 4),
        }
        aps.append(ap)
        r1s.append(rec_1)
        r5s.append(rec_5)
        r1_look.append(rec_tl_2)

    return {
        "macro_pr_auc": round(float(np.mean(aps)), 4),
        "macro_recall_at_1pct_fpr": round(float(np.mean(r1s)), 4),
        "macro_recall_at_5pct_fpr": round(float(np.mean(r5s)), 4),
        "macro_vs_lookalikes_rec_at_2pct_fpr": round(float(np.mean(r1_look)), 4),
        "per_target": per_target,
    }


def evaluate_incidental_cohort(
    scores: np.ndarray,
    peak_xy: np.ndarray | None,
    samples: list[dict[str, Any]],
    targets: tuple[str, ...] = TARGETS,
) -> dict[str, Any]:
    """Evaluate multi-scale incidental recall, lookalike distractor FPR, and localization."""
    is_target = np.array([int(s["is_target"]) for s in samples], dtype=np.int32)
    target_labels = [s["target_label"] for s in samples]
    is_look_neg = np.array(
        [not s["is_target"] and s["fg_class"] is not None for s in samples], dtype=bool
    )

    # Per-species metrics across all incidental scenes
    aps, r1s, r5s = [], [], []
    per_target: dict[str, Any] = {}
    thresholds_5pct: dict[str, float] = {}
    for idx, t in enumerate(targets):
        y = np.array([int(lbl == t) for lbl in target_labels], dtype=np.int32)
        s = scores[:, idx]
        ap = float(average_precision_score(y, s))
        rec_1, th_1 = recall_at_fpr(y, s, 0.01)
        rec_5, th_5 = recall_at_fpr(y, s, 0.05)
        thresholds_5pct[t] = th_5
        look_fpr_5 = float((s[is_look_neg] > th_5).mean()) if is_look_neg.any() else 0.0
        per_target[t] = {
            "pr_auc": round(ap, 4),
            "recall_at_1pct_fpr": round(rec_1, 4),
            "recall_at_5pct_fpr": round(rec_5, 4),
            "lookalike_distractor_fpr_at_5pct": round(look_fpr_5, 4),
        }
        aps.append(ap)
        r1s.append(rec_1)
        r5s.append(rec_5)

    # Any-target max score & scale-stratified recall at 5% FPR (using correct species!)
    max_score = scores.max(axis=1)
    top_idx = scores.argmax(axis=1)
    any_ap = float(average_precision_score(is_target, max_score))
    _, any_th5 = recall_at_fpr(is_target, max_score, 0.05)
    _, any_th1 = recall_at_fpr(is_target, max_score, 0.01)

    by_scale: dict[str, dict[str, float]] = {}
    for bucket in ("medium", "small", "tiny"):
        idxs = [i for i, s in enumerate(samples) if s["is_target"] and s["scale_bucket"] == bucket]
        if not idxs:
            continue
        hit5 = sum(
            scores[i, targets.index(samples[i]["target_label"])] > any_th5
            and targets[top_idx[i]] == samples[i]["target_label"]
            for i in idxs
        )
        hit1 = sum(
            scores[i, targets.index(samples[i]["target_label"])] > any_th1
            and targets[top_idx[i]] == samples[i]["target_label"]
            for i in idxs
        )
        loc_hit = 0
        if peak_xy is not None:
            for i in idxs:
                box = samples[i]["box_norm"]
                t_idx = targets.index(samples[i]["target_label"])
                px, py = peak_xy[i, t_idx, 0], peak_xy[i, t_idx, 1]
                # Pointing game with slight 5% margin around ground-truth feathered box
                if box[0] - 0.05 <= px <= box[2] + 0.05 and box[1] - 0.05 <= py <= box[3] + 0.05:
                    loc_hit += 1
        by_scale[bucket] = {
            "count": int(len(idxs)),
            "correct_species_rec_at_1pct_fpr": round(float(hit1) / len(idxs), 4),
            "correct_species_rec_at_5pct_fpr": round(float(hit5) / len(idxs), 4),
            "pointing_localization_acc": round(float(loc_hit) / len(idxs), 4)
            if peak_xy is not None
            else 0.0,
        }

    # Check if lookalike distractors fool the model more than pure backgrounds (anti-cheat check!)
    pure_neg = np.array([not s["is_target"] and s["fg_class"] is None for s in samples], dtype=bool)
    return {
        "macro_pr_auc": round(float(np.mean(aps)), 4),
        "any_target_pr_auc": round(any_ap, 4),
        "macro_recall_at_1pct_fpr": round(float(np.mean(r1s)), 4),
        "macro_recall_at_5pct_fpr": round(float(np.mean(r5s)), 4),
        "pure_bg_fpr_at_5pct_global": round(float((max_score[pure_neg] > any_th5).mean()), 4),
        "lookalike_composite_fpr_at_5pct_global": round(
            float((max_score[is_look_neg] > any_th5).mean()), 4
        ),
        "by_scale": by_scale,
        "per_target": per_target,
    }
