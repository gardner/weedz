"""Tests for Stage-2 SigLIP2 tight+context verifier and multi-frame site spatial consensus."""

from __future__ import annotations

import numpy as np
import pytest
import torch
from PIL import Image

from weedz.classification.stage2_verifier import (
    ContextVerifierHead,
    SiteConsensusConfig,
    aggregate_site_consensus,
    extract_tight_and_context_crops,
    fuse_stage1_and_stage2,
)


def test_context_verifier_head_outputs_species_and_nonplant_logits() -> None:
    head = ContextVerifierHead(embed_dim=64, num_classes=20, hidden_dim=48)
    tight = torch.randn(4, 64)
    context = torch.randn(4, 64)
    species_logits, nonplant_logit = head(tight, context)
    assert species_logits.shape == (4, 20)
    assert nonplant_logit.shape == (4,)
    assert torch.isfinite(species_logits).all()
    assert torch.isfinite(nonplant_logit).all()


def test_extract_tight_and_context_crops_respects_bounds_and_scale() -> None:
    img = Image.new("RGB", (1200, 800), (20, 40, 20))
    tight, ctx, tight_box, ctx_box = extract_tight_and_context_crops(
        img, peak_xy=(0.5, 0.5), tight_fraction=0.25, context_scale=2.5, min_side=160
    )
    assert tight.size == (tight_box[2] - tight_box[0], tight_box[3] - tight_box[1])
    assert ctx.size == (ctx_box[2] - ctx_box[0], ctx_box[3] - ctx_box[1])
    assert ctx.width > tight.width * 1.8
    assert ctx.height > tight.height * 1.8
    assert 0 <= ctx_box[0] < ctx_box[2] <= 1200
    assert 0 <= ctx_box[1] < ctx_box[3] <= 800


def test_fuse_stage1_and_stage2_penalizes_high_nonplant_probability() -> None:
    # Identical species logits, but item 1 has high non-plant probability (e.g., gull wing / lichen)
    s1 = np.array([[2.0, -3.0, -3.0], [2.0, -3.0, -3.0]], dtype=np.float32)
    s2 = np.array([[1.5, -2.0, -2.0], [1.5, -2.0, -2.0]], dtype=np.float32)
    nonplant_prob = np.array([0.05, 0.92], dtype=np.float32)
    fused = fuse_stage1_and_stage2(s1, s2, nonplant_prob, s2_weight=0.45, nonplant_penalty=3.5)
    assert fused[0, 0] > fused[1, 0] + 2.5


def test_site_consensus_rejects_transient_spike_and_keeps_stationary_weed() -> None:
    # 6 frames from one stationary trail camera (grid 7x7, 3 watchlist classes):
    # - Class 0 (gorse): stationary bush at (2, 5) present in 5 of 6 frames (logit +3.0)
    # - Class 1 (pampas): transient gull wing at (4, 1) present in ONLY 1 of 6 frames (logit +6.0!)
    heatmaps = np.full((6, 7, 7, 3), -4.0, dtype=np.float32)
    for f in range(5):
        heatmaps[f, 1:4, 4:7, 0] = 3.0
    heatmaps[2, 3:6, 0:3, 1] = 6.0  # transient single-frame false alarm

    frame_logits = np.full((6, 3), -4.0, dtype=np.float32)
    frame_logits[:5, 0] = 3.0
    frame_logits[2, 1] = 6.0

    res = aggregate_site_consensus(
        heatmaps,
        frame_logits,
        image_size=(1000, 1000),
        config=SiteConsensusConfig(quantile=0.5, smooth_kernel=3),
    )
    # Stationary class 0 survives consensus; transient class 1 is crushed!
    assert res["consensus_logits"][0] > 1.5
    assert res["consensus_logits"][1] < -2.0
    assert res["best_index"] == 0
    px, py = res["best_peak_xy"]
    assert px == pytest.approx(5.5 / 7.0, abs=0.12)
    assert py == pytest.approx(2.5 / 7.0, abs=0.12)
