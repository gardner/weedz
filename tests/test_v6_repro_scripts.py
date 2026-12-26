"""Unit tests for v6 open-dataset training, PlantDINO conversion, and benchmark helpers."""

from __future__ import annotations

import random
import sys
from pathlib import Path

import numpy as np
import torch
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.gpu_experiments.metrics import recall_at_fpr  # noqa: E402
from research.gpu_experiments.plantdino_loader import convert_hf_dinov3_to_timm  # noqa: E402
from research.gpu_experiments.v6_common import (  # noqa: E402
    N_CLASSES_65,
    box_iou,
    make_label_vec_65,
    mask_to_grid,
    paste_sam2_cutout,
    point_in_any_box,
    score_danish_metrics,
)


def test_v6_import_does_not_mutate_pillow_truncated_flag() -> None:
    from PIL import ImageFile

    assert ImageFile.LOAD_TRUNCATED_IMAGES is False


def test_convert_hf_dinov3_to_timm_maps_all_block_tensors() -> None:
    d = 8
    hf: dict[str, torch.Tensor] = {
        "embeddings.cls_token": torch.ones(1, 1, d),
        "embeddings.register_tokens": torch.zeros(1, 4, d),
        "embeddings.patch_embeddings.weight": torch.ones(d, 3, 16, 16),
        "embeddings.patch_embeddings.bias": torch.zeros(d),
        "norm.weight": torch.ones(d),
        "norm.bias": torch.zeros(d),
    }
    for i in range(2):
        p = f"layer.{i}"
        hf[f"{p}.layer_scale1.lambda1"] = torch.ones(d)
        hf[f"{p}.layer_scale2.lambda1"] = torch.ones(d)
        hf[f"{p}.norm1.weight"] = torch.ones(d)
        hf[f"{p}.norm1.bias"] = torch.zeros(d)
        hf[f"{p}.norm2.weight"] = torch.ones(d)
        hf[f"{p}.norm2.bias"] = torch.zeros(d)
        for proj in ("q_proj", "k_proj", "v_proj", "o_proj"):
            hf[f"{p}.attention.{proj}.weight"] = torch.ones(d, d)
            hf[f"{p}.attention.{proj}.bias"] = torch.zeros(d)
        hf[f"{p}.mlp.up_proj.weight"] = torch.ones(2 * d, d)
        hf[f"{p}.mlp.up_proj.bias"] = torch.zeros(2 * d)
        hf[f"{p}.mlp.down_proj.weight"] = torch.ones(d, 2 * d)
        hf[f"{p}.mlp.down_proj.bias"] = torch.zeros(d)

    mapped = convert_hf_dinov3_to_timm(hf, depth=2)
    assert mapped["blocks.0.attn.qkv.weight"].shape == (3 * d, d)
    assert mapped["blocks.1.mlp.fc1.weight"].shape == (2 * d, d)
    assert "blocks.0.attn.k_bias" not in mapped


def test_v6_label_vec_mask_grid_and_box_metrics() -> None:
    y_pos = make_label_vec_65("Fuscospora cliffortioides")
    y_neg = make_label_vec_65("nonplant_hardware")
    assert y_pos.shape == (N_CLASSES_65,)
    assert float(y_pos.sum()) == 1.0
    assert float(y_neg.sum()) == 0.0

    bg = Image.new("RGB", (120, 80), (40, 60, 40))
    fg = Image.new("RGB", (60, 60), (200, 180, 40))
    comp, mask = paste_sam2_cutout(bg, fg, None, random.Random(7), 0.35)
    assert comp.size == (120, 80)
    grid = mask_to_grid(mask, 12)
    assert grid.shape == (144,)
    assert float(grid.max()) > 0.0

    assert abs(box_iou([0, 0, 10, 10], [0, 0, 10, 10]) - 1.0) < 1e-6
    assert box_iou([0, 0, 10, 10], [20, 20, 30, 30]) == 0.0
    assert point_in_any_box(0.5, 0.5, [{"xyxy_norm": [0.4, 0.4, 0.6, 0.6]}])
    assert not point_in_any_box(0.1, 0.1, [{"xyxy_norm": [0.4, 0.4, 0.6, 0.6]}])


def test_recall_at_fpr_and_danish_scoring() -> None:
    y = np.array([0, 0, 0, 0, 1, 1], dtype=np.int32)
    s = np.array([0.01, 0.02, 0.03, 0.04, 0.80, 0.90], dtype=np.float32)
    rec, _ = recall_at_fpr(y, s, 0.01)
    assert rec == 1.0

    rows = [
        {"folder": "1_broom", "labels": ["Cytisus scoparius"]},
        {"folder": "2_lupin", "labels": ["Lupinus polyphyllus"]},
        {"folder": "7_no_species", "labels": []},
        {"folder": "7_no_species", "labels": []},
    ]
    yb = np.array([1, 0, 0, 0], dtype=np.int32)
    yl = np.array([0, 1, 0, 0], dtype=np.int32)
    neg = np.array([False, False, True, True], dtype=np.bool_)
    sb = np.array([0.9, 0.01, 0.02, 0.01], dtype=np.float32)
    sl = np.array([0.01, 0.85, 0.01, 0.02], dtype=np.float32)
    m = score_danish_metrics("unit_4x4", sb, sl, np.maximum(sb, sl), yb, yl, neg, rows, 0.2)
    assert m["broom_pr_auc"] == 1.0
    assert m["any_15weed_fpr_at_0.50_on_pure_neg"] == 0.0
