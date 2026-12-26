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


def test_train_v6_cli_defaults_to_clean_recipe_and_preserves_strict_fpr_thresholds(
    tmp_path: Path, monkeypatch: object
) -> None:
    import json

    import pytest

    from research.gpu_experiments import train_v6_65cls
    from research.gpu_experiments.train_v6_data import V6SplitBundle
    from weedz.classification.nz_screener import NZ_15_WATCHLIST, NZ_65_CLASSES
    from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector

    parser = train_v6_65cls.build_arg_parser()
    default_args = parser.parse_args(["--backbone", "plantdino_vitl16", "--out", str(tmp_path)])
    assert default_args.foreign_clutter_neg is False
    ablation_args = parser.parse_args(
        ["--backbone", "plantdino_vitl16", "--foreign-clutter-neg", "--out", str(tmp_path)]
    )
    assert ablation_args.foreign_clutter_neg is True
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["--backbone", "plantdino_vitl16", "--no-foreign-clutter-neg", "--out", str(tmp_path)]
        )

    class _MiniViT(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.embed_dim = 16
            self.grid = 4
            self.num_prefix_tokens = 5
            self.blocks = torch.nn.ModuleList([torch.nn.Identity()])
            self.norm = torch.nn.LayerNorm(16)

        def forward_features(self, x: torch.Tensor) -> torch.Tensor:
            return torch.zeros(x.shape[0], 5 + 16, 16)

    cfg = PatchMilConfig(classes=NZ_65_CLASSES, watchlist=NZ_15_WATCHLIST, image_size=64, pool_k=4)
    det = PatchMilDetector(vit=_MiniViT(), config=cfg, embed_dim=16, grid_size=4)

    # 100 negatives tied at raw logit +2.137 and 20 positives at +5.412 so fine-grid affine
    # fit picks non-4-decimal-exact (shift, temp) values that test parameter-rounding parity.
    n_neg, n_pos = 100, 20
    cal_y = np.zeros((n_neg + n_pos, len(NZ_65_CLASSES)), dtype=np.float32)
    cal_y[n_neg:, :15] = 1.0
    fake_logits = np.full((n_neg + n_pos, len(NZ_65_CLASSES)), 2.137, dtype=np.float32)
    fake_logits[n_neg:, :15] = 5.412

    mp = pytest.MonkeyPatch()
    mp.setattr(train_v6_65cls, "infer_multiscale_65", lambda *_a, **_kw: fake_logits)
    splits = V6SplitBundle(
        tr_plants=[],
        tr_bgs=[],
        val_nz_paths=[],
        val_nz_cls=[],
        val_nz_y=np.zeros((0, len(NZ_65_CLASSES)), dtype=np.float32),
        cal_paths=[tmp_path / "dummy.jpg"] * (n_neg + n_pos),
        cal_y=cal_y,
        test_nz_paths=[],
        test_nz_cls=[],
        test_nz_y=np.zeros((0, len(NZ_65_CLASSES)), dtype=np.float32),
    )
    try:
        receipt, shifts, temps = train_v6_65cls._calibrate_and_save(
            det,
            splits,
            "plantdino_vitl16",
            0.91,
            12.0,
            "cpu",
            tmp_path,
            foreign_clutter_neg=False,
        )
    finally:
        mp.undo()

    manifest = json.loads((tmp_path / "model" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["metadata"]["foreign_clutter_neg"] is False
    assert receipt["metadata"]["foreign_clutter_neg"] is False

    from weedz.classification.patch_geometry import apply_temperature
    from weedz.classification.patch_mil import CalibrationProfile

    persisted_cal = CalibrationProfile.from_dict(manifest["calibration"])
    assert np.array_equal(temps, np.asarray(persisted_cal.temperatures, dtype=np.float32))
    assert persisted_cal.shifts is not None
    assert np.array_equal(shifts, np.asarray(persisted_cal.shifts, dtype=np.float32))

    deployed_probs_5 = np.round(
        apply_temperature(fake_logits, persisted_cal.temperatures, shifts=persisted_cal.shifts),
        5,
    )
    sp0 = NZ_15_WATCHLIST[0]
    hp0 = persisted_cal.high_precision_thresholds[sp0]
    # Strict '>' on 5-decimal deployed probabilities from persisted calibration keeps FPR <= 1%
    assert float((deployed_probs_5[:n_neg, 0] > hp0).mean()) <= 0.01
    assert float((deployed_probs_5[n_neg:, 0] > hp0).mean()) == 1.0


def test_eval_v6_sweep_deep_verify_reconsiders_runner_up_after_veto(tmp_path: Path) -> None:
    from research.gpu_experiments.eval_v6_sweep import (
        _deep_verify_group,
        _extract_cal,
        _format_finding,
    )
    from weedz.classification.nz_screener import NZ_15_WATCHLIST, NZ_65_CLASSES
    from weedz.classification.patch_mil import CalibrationProfile, PatchMilConfig, PatchMilDetector
    from weedz.classification.stage2_verifier import ContextVerifierHead

    class _PeakStubDetector(PatchMilDetector):
        def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
            b = x.shape[0]
            c = len(self.config.classes)
            vl = torch.full((b, c), -6.0)
            pl = torch.full((b, 16, c), -6.0)
            # Species 0: strongest logit (-2.0 -> p~0.119), peak at bottom-right patch idx 15
            vl[:, 0] = -2.0
            pl[:, :, 0] = -4.0
            pl[0, 15, 0] = -2.0
            # Species 3: runner-up logit (-2.4 -> p~0.083), peak at top-left patch (0, 0) = idx 0
            vl[:, 3] = -2.4
            pl[:, :, 3] = -4.0
            pl[0, 0, 3] = -2.4
            return vl, pl

    class _MiniViT(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.embed_dim = 16
            self.grid = 4
            self.num_prefix_tokens = 5
            self.blocks = torch.nn.ModuleList([torch.nn.Identity()])
            self.norm = torch.nn.LayerNorm(16)

    class _ColorSiglip:
        def __init__(self) -> None:
            self.calls = 0

        def encode(self, images: list[Image.Image], batch_size: int = 32) -> np.ndarray:
            self.calls += 1
            out = np.zeros((len(images), 16), dtype=np.float32)
            for i, im in enumerate(images):
                rgb = np.asarray(im.convert("RGB"), dtype=np.float32).mean(axis=(0, 1))
                out[i, 0] = 1.0 if rgb[0] > rgb[1] else -1.0
            return out

    class _Head(ContextVerifierHead):
        def forward(
            self, tight_emb: torch.Tensor, context_emb: torch.Tensor
        ) -> tuple[torch.Tensor, torch.Tensor]:
            return torch.zeros(tight_emb.shape[0], 15), tight_emb[:, 0] * 6.0

    hp_th = dict.fromkeys(NZ_15_WATCHLIST, 0.05)
    bal_th = dict.fromkeys(NZ_15_WATCHLIST, 0.03)
    cal_prof = CalibrationProfile(
        temperatures=[1.0] * len(NZ_65_CLASSES),
        shifts=[0.0] * len(NZ_65_CLASSES),
        high_precision_thresholds=hp_th,
        balanced_thresholds=bal_th,
    )
    cfg = PatchMilConfig(classes=NZ_65_CLASSES, watchlist=NZ_15_WATCHLIST, image_size=64, pool_k=1)
    det_a = _PeakStubDetector(
        vit=_MiniViT(), config=cfg, calibration=cal_prof, embed_dim=16, grid_size=4
    )
    det_b = _PeakStubDetector(
        vit=_MiniViT(), config=cfg, calibration=cal_prof, embed_dim=16, grid_size=4
    )
    ens_cal = _extract_cal(det_a, det_b)

    arr = np.full((400, 400, 3), 120, dtype=np.uint8)
    arr[:200, :200] = (20, 220, 40)
    arr[200:, 200:] = (240, 20, 20)
    rep_im = Image.fromarray(arr, mode="RGB")
    rep_path = tmp_path / "frame.png"
    rep_im.save(rep_path)

    siglip = _ColorSiglip()
    best_ci, best_p, nonplant_p, px, py, hm = _deep_verify_group(
        rep_im,
        False,
        [0],
        0,
        np.full(15, 0.2, dtype=np.float32),
        np.full((1, 15), 0.2, dtype=np.float32),
        det_a,
        det_b,
        ens_cal,
        siglip,  # type: ignore[arg-type]
        _Head(embed_dim=16, num_classes=15, hidden_dim=16),
        hp_th,
        "cpu",
        "cpu",
        bal_th=bal_th,
    )
    assert best_ci == 3
    assert best_p > 0.05
    assert nonplant_p < 0.05
    assert px < 0.45 and py < 0.45
    assert siglip.calls == 4

    # Strict '>' threshold comparison in _format_finding
    row = {"taxon_name": "Larus", "observer": "obs", "photo_license": "cc-by"}
    tied_hp = _format_finding(
        "s1", rep_path, rep_im, row, [0], False, 3, 0.05, 0.01, px, py, "s2", hm, hp_th, bal_th
    )
    assert tied_hp["alert_tier"] == "balanced"
    tied_bal = _format_finding(
        "s2", rep_path, rep_im, row, [0], False, 3, 0.03, 0.01, px, py, "s2", hm, hp_th, bal_th
    )
    assert tied_bal["alert_tier"] == "below_threshold"


def test_overlay_heatmap_unpads_letterbox_on_nonsquare_image() -> None:
    from research.gpu_experiments.visualize import overlay_heatmap
    from weedz.classification.patch_geometry import map_patch_peak_to_image

    # Wide 400x200 image: letterboxed into 400x400, content occupies rows 5..14 of a 20x20 grid.
    img = Image.new("RGB", (400, 200), (0, 0, 0))
    grid = np.zeros((20, 20), dtype=np.float32)
    grid[6, 15] = 10.0

    px, py = map_patch_peak_to_image(
        grid, (0, 0, 400, 200), (400, 200), smooth_kernel=1, padded_square=True
    )
    canvas = overlay_heatmap(img, grid, size=(400, 200))
    # Strip the 30px top banner; find brightest red pixel in blended 400x200 view
    view_red = np.asarray(canvas)[30:, :, 0]
    hot_y, hot_x = divmod(int(np.argmax(view_red)), 400)
    assert abs(hot_x - px * 400) <= 6.0
    assert abs(hot_y - py * 200) <= 6.0


def test_render_iw_tile_scales_boxes_to_290px_view_height() -> None:
    from research.gpu_experiments.run_imageweeds_box_benchmark import _render_iw_tile

    im = Image.new("RGB", (400, 200), (0, 0, 0))
    grid = np.zeros((16, 16), dtype=np.float32)
    gt_sp = [{"xyxy_px": [100, 180, 200, 200]}]
    pred = [(110, 180, 210, 200, 3.5)]
    tile = _render_iw_tile(im, grid, 0.5, 0.5, "Cirsium arvense", gt_sp, pred)
    assert tile.size == (380, 320)
    # Cyan GT outline (0, 230, 255) has blue=255; bottom edge gy2=200 maps to y = 30 + 290 - 1 = 319
    cyan_ys = np.where(np.asarray(tile)[:, 98, 2] > 200)[0]
    assert len(cyan_ys) > 0
    assert int(cyan_ys.max()) >= 318
    assert _render_iw_tile(im, grid, 0.5, 0.5, "Cirsium arvense", gt_sp, []).size == (380, 320)


def test_sweep_filters_wildlife_to_test_split_and_preserves_balanced_alerts_in_export(
    tmp_path: Path,
) -> None:
    import json

    from research.gpu_experiments import eval_v6_sweep
    from weedz.classification.nz_screener import NZ_15_WATCHLIST

    manifest_rows = [
        {"sample_id": "tr_1", "role": "incidental", "split": "train", "image_path": "a.jpg"},
        {"sample_id": "va_1", "role": "incidental", "split": "val", "image_path": "b.jpg"},
        {"sample_id": "te_1", "role": "incidental", "split": "test", "image_path": "c.jpg"},
        {"sample_id": "te_pos", "role": "target", "split": "test", "image_path": "d.jpg"},
    ]
    selected = eval_v6_sweep._select_wildlife_test_rows(manifest_rows)
    assert [r["sample_id"] for r in selected] == ["te_1"]

    img_path = tmp_path / "stub.jpg"
    Image.new("RGB", (200, 200), (40, 120, 40)).save(img_path)
    hp_th = dict.fromkeys(NZ_15_WATCHLIST, 0.05)
    hp_th["Asparagus scandens"] = 0.005571
    hp_th["Ulex europaeus"] = 0.053208
    bal_th = dict.fromkeys(NZ_15_WATCHLIST, 0.01)
    bal_th["Asparagus scandens"] = 0.001683
    bal_th["Ulex europaeus"] = 0.003646

    def _make_item(sid: str, sp: str, prob: float, tier: str, exc: float) -> dict[str, object]:
        return {
            "sample_id": sid,
            "image_path": str(img_path),
            "width": 200,
            "height": 200,
            "best_species": sp,
            "common_name": "",
            "best_probability": prob,
            "alert_tier": tier,
            "hp_exceedance_ratio": exc,
            "nonplant_probability": 0.01,
            "best_peak_xy": [0.5, 0.5],
            "best_box_px": [20, 20, 180, 180],
            "stage_reached": "ensemble_stage2_hardware_verified",
            "metadata": {},
            "_heatmap": np.zeros((4, 4), dtype=np.float32),
        }

    # 150 below-threshold Asparagus items (0.269) must not displace 1 balanced Ulex alert (0.075)
    lila_f = [
        _make_item(f"asp_{i}", "Asparagus scandens", 0.0015, "below_threshold", 0.269)
        for i in range(150)
    ]
    inat_f = [_make_item("ulex_balanced", "Ulex europaeus", 0.0040, "balanced", 0.075)]
    st = {"frames_screened": 1, "groups_screened": 1, "sent_to_deep_and_stage2": 1}
    summary = eval_v6_sweep._summarize_sweep(
        lila_f, st, lila_f[:12], inat_f, st, inat_f, hp_th, bal_th, tmp_path / "sweep_out"
    )
    assert "inat_wildlife_test" in summary
    assert summary["inat_wildlife_test"]["photos_balanced"] == 1
    exported = json.loads(
        (tmp_path / "sweep_out" / "review_batch" / "candidates.json").read_text(encoding="utf-8")
    )
    assert exported["candidates"][0]["sample_id"] == "ulex_balanced"


def test_render_top_sheet_orders_panels_by_alert_tier_and_exceedance(tmp_path: Path) -> None:
    from research.gpu_experiments.v6_common import render_top_sheet

    blue_path = tmp_path / "hp_blue.png"
    green_path = tmp_path / "below_green.png"
    Image.new("RGB", (240, 240), (15, 35, 240)).save(blue_path)
    Image.new("RGB", (240, 240), (20, 235, 30)).save(green_path)

    base = {
        "width": 240,
        "height": 240,
        "common_name": "Weed",
        "nonplant_probability": 0.01,
        "best_peak_xy": [0.5, 0.5],
        "best_box_px": [20, 20, 220, 220],
        "metadata": {"project": "DOC"},
        "_heatmap": np.zeros((6, 6), dtype=np.float32),
    }
    below_high_p = {
        **base,
        "sample_id": "below_cortaderia",
        "image_path": str(green_path),
        "best_species": "Cortaderia selloana",
        "best_probability": 0.20,
        "alert_tier": "below_threshold",
        "hp_exceedance_ratio": 0.6,
    }
    hp_low_p = {
        **base,
        "sample_id": "hp_lonicera",
        "image_path": str(blue_path),
        "best_species": "Lonicera japonica",
        "best_probability": 0.01,
        "alert_tier": "high_precision",
        "hp_exceedance_ratio": 9.0,
    }
    sheet_path = tmp_path / "sheet.jpg"
    render_top_sheet([below_high_p, hp_low_p], sheet_path, top_n=1)
    crop_panel = np.asarray(Image.open(sheet_path))[60:240, 380:560].mean(axis=(0, 1))
    assert crop_panel[2] > 180 and crop_panel[1] < 90
