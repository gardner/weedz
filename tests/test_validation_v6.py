"""TDD unit tests for v6 Cascade validation checks and cohort_sha256 completeness."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from weedz.classification.nz_screener import NZ_15_WATCHLIST, NZ_65_CLASSES, CascadeScreener
from weedz.classification.patch_mil import CalibrationProfile, PatchMilConfig, PatchMilDetector
from weedz.contract import Annotation
from weedz.validation import imageweeds, inat2021, metrics, plantclef2024
from weedz.validation.inat2021_data import Item as InatItem
from weedz.validation.inat2021_models import Prediction as InatPrediction
from weedz.validation.plantclef2024_data import Photo
from weedz.validation.registry import REGISTRY, RunContext
from weedz.validation.roadside_data import Item as RoadsideItem
from weedz.validation.splits import split_of


def test_cascade_screener_top_k_returns_full_watchlist(tmp_path: Path) -> None:
    import torch.nn as nn

    class _Mod(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.num_prefix_tokens = 1
            self.grid = 4
            self.patch_embed = nn.Conv2d(3, 16, kernel_size=14, stride=14)
            self.blocks = nn.ModuleList([nn.Identity()])
            self.norm_pre = nn.Identity()
            self.norm = nn.LayerNorm(16)

        def _pos_embed(self, x):
            import torch

            b = x.shape[0]
            patches = x.flatten(2).transpose(1, 2)
            return torch.cat([torch.zeros(b, 1, 16, device=x.device), patches], dim=1)

        def forward_features(self, x):
            return self.norm(self._pos_embed(self.patch_embed(x)))

    cfg = PatchMilConfig(classes=NZ_65_CLASSES, watchlist=NZ_15_WATCHLIST, image_size=56)
    cal = CalibrationProfile(
        temperatures=[1.0] * len(NZ_65_CLASSES),
        high_precision_thresholds=dict.fromkeys(NZ_15_WATCHLIST, 0.8),
        balanced_thresholds=dict.fromkeys(NZ_15_WATCHLIST, 0.5),
    )
    det = PatchMilDetector(_Mod(), cfg, calibration=cal, embed_dim=16, grid_size=4)
    screener = CascadeScreener(det, device="cpu")
    img_path = tmp_path / "sample.jpg"
    Image.new("RGB", (64, 64), (80, 120, 60)).save(img_path)

    default_res = screener.screen_file(img_path)
    full_res = screener.screen_file(img_path, top_k=15)
    assert len(default_res["top_watchlist"]) == 3
    assert len(full_res["top_watchlist"]) == 15


def test_cascade_screener_top_k_verifies_all_above_threshold_entries(tmp_path: Path) -> None:
    import numpy as np
    import torch
    import torch.nn as nn

    from weedz.classification.stage2_verifier import ContextVerifierHead

    class _Mod(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.num_prefix_tokens = 1
            self.grid = 4
            self.patch_embed = nn.Conv2d(3, 16, kernel_size=14, stride=14)
            self.blocks = nn.ModuleList([nn.Identity()])
            self.norm_pre = nn.Identity()
            self.norm = nn.LayerNorm(16)

        def _pos_embed(self, x):
            b = x.shape[0]
            patches = x.flatten(2).transpose(1, 2)
            return torch.cat([torch.zeros(b, 1, 16, device=x.device), patches], dim=1)

        def forward_features(self, x):
            return self.norm(self._pos_embed(self.patch_embed(x)))

    class _FakeSiglip:
        def encode(self, images, batch_size: int = 32) -> np.ndarray:
            return np.zeros((len(images), 1152), dtype=np.float32)

    cfg = PatchMilConfig(classes=NZ_65_CLASSES, watchlist=NZ_15_WATCHLIST, image_size=56)
    cal = CalibrationProfile(
        temperatures=[1.0] * len(NZ_65_CLASSES),
        high_precision_thresholds=dict.fromkeys(NZ_15_WATCHLIST, 0.01),
        balanced_thresholds=dict.fromkeys(NZ_15_WATCHLIST, 0.005),
    )
    det = PatchMilDetector(_Mod(), cfg, calibration=cal, embed_dim=16, grid_size=4)
    with torch.no_grad():
        det.head.prior_bias.fill_(2.0)
    head = ContextVerifierHead(embed_dim=1152, num_classes=20, hidden_dim=32)
    with torch.no_grad():
        head.nonplant_head.weight.zero_()
        head.nonplant_head.bias.fill_(-5.0)
    screener = CascadeScreener(det, siglip_encoder=_FakeSiglip(), siglip_head=head, device="cpu")
    img_path = tmp_path / "multi.jpg"
    Image.new("RGB", (64, 64), (80, 120, 60)).save(img_path)

    res_k3 = screener.screen_file(img_path, force_deep=True, top_k=3)
    res_k4 = screener.screen_file(img_path, force_deep=True, top_k=4)
    assert res_k3["top_watchlist"] == res_k4["top_watchlist"][:3]
    assert "nonplant_probability" not in res_k4["top_watchlist"][1]

    full_res = screener.screen_file(img_path, force_deep=True, top_k=15, verify_all_alerts=True)
    above = [e for e in full_res["top_watchlist"] if float(e["probability"]) > 0.01]
    assert len(above) >= 2
    assert all("nonplant_probability" in e for e in above)


def test_v6_evidence_ranks_same_tier_by_exceedance_and_alphabetical_tiebreak() -> None:
    from weedz.validation.v6_models import V6Evidence

    ev = V6Evidence(
        v6a_probs={},
        v6a_tiers={},
        v6b_probs={},
        v6b_tiers={},
        ensemble_probs={
            "Ulex europaeus": 0.70,
            "Cortaderia selloana": 0.60,
            "Clematis vitalba": 0.10,
            "Araujia sericifera": 0.10,
        },
        ensemble_tiers={
            "Ulex europaeus": "high_precision",
            "Cortaderia selloana": "high_precision",
            "Clematis vitalba": "below_threshold",
            "Araujia sericifera": "below_threshold",
        },
        ensemble_exceedance={
            "Ulex europaeus": 1.10,
            "Cortaderia selloana": 2.40,
            "Clematis vitalba": 0.20,
            "Araujia sericifera": 0.20,
        },
    )
    assert ev.ranked_watchlist("ensemble") == (
        "Cortaderia selloana",
        "Ulex europaeus",
        "Araujia sericifera",
        "Clematis vitalba",
    )
    assert ev.top_alert("ensemble", min_tier="high_precision") == "Cortaderia selloana"


def test_unrerun_false_alarm_baselines_match_committed_receipt_cohort_keys(
    tmp_path: Path, monkeypatch
) -> None:
    from weedz.validation.scorecard import CheckResult

    repo = Path(__file__).parents[1]
    monkeypatch.setattr(inat2021, "runtime", lambda _device: {})
    monkeypatch.setattr(plantclef2024, "evidence_identity", lambda _device: "fixture")
    items = [
        InatItem(str(i), f"val/x/{i}.jpg", "Cytisus scoparius", "Cytisus", "Fabaceae", "held-out")
        for i in range(6)
    ]
    ctx = RunContext(tmp_path, tmp_path)
    inat_res = inat2021.run_check(
        inat2021.FALSE_ALARMS,
        ctx,
        items,
        lambda sel: [InatPrediction((), (), None, None) for _ in sel],
    )
    inat_committed = CheckResult.model_validate_json(
        (repo / "benchmarks/validation/inat2021-target-false-alarms.json").read_text()
    )
    assert ("cohort_sha256" in inat_res.configuration) == (
        "cohort_sha256" in inat_committed.configuration
    )

    photos = [
        Photo(
            item,
            "val" if idx < 3 else "test",
            "flower",
            "https://example.invalid/x.jpg",
            "cc-by",
            "Author",
            str(idx),
        )
        for idx, item in enumerate(items)
    ]
    pc_res = plantclef2024.run_check(
        plantclef2024.FALSE_ALARMS,
        ctx,
        photos,
        lambda sel: [InatPrediction((), (), None, None) for _ in sel],
    )
    pc_committed = CheckResult.model_validate_json(
        (repo / "benchmarks/validation/plantclef2024-target-false-alarms.json").read_text()
    )
    assert ("cohort_sha256" in pc_res.configuration) == (
        "cohort_sha256" in pc_committed.configuration
    )


def test_v6_checks_are_registered_in_validation_suite() -> None:
    import weedz.validation.checks  # noqa: F401

    expected = {
        "plantclef2024-v6-target-species",
        "plantclef2024-v6-target-false-alarms",
        "danish-roadside-v6-watchlist",
        "imageweeds-v6-region-recovery",
        "imageweeds-v6-species",
    }
    assert expected.issubset(REGISTRY.keys())


def test_plantclef2024_v6_matches_baseline_cohort_and_sets_gates(
    tmp_path: Path, monkeypatch
) -> None:
    from weedz.validation import plantclef2024_v6
    from weedz.validation.v6_models import V6Evidence

    monkeypatch.setattr(plantclef2024, "evidence_identity", lambda _device: "fixture")
    monkeypatch.setattr(plantclef2024_v6, "evidence_identity", lambda _ctx: "fixture-v6")

    photos: list[Photo] = []
    taxa = [
        ("Clematis vitalba", "Clematis", "Ranunculaceae"),
        ("Cortaderia selloana", "Cortaderia", "Poaceae"),
        ("Ulex europaeus", "Ulex", "Fabaceae"),
        ("Cytisus scoparius", "Cytisus", "Fabaceae"),
        ("Ulex minor", "Ulex", "Fabaceae"),
        ("Bellis perennis", "Bellis", "Asteraceae"),
    ]
    idx = 0
    for taxon, genus, family in taxa:
        for split_tag in ("val", "test"):
            for _ in range(4):
                item = InatItem(
                    f"img_{idx:03d}.jpg",
                    f"images/{split_tag}/img_{idx:03d}.jpg",
                    taxon,
                    genus,
                    family,
                    split_of(f"img_{idx:03d}.jpg"),
                )
                photos.append(
                    Photo(
                        item,
                        split_tag,
                        "habit",
                        f"https://example.invalid/{idx}.jpg",
                        "cc-by",
                        "Author",
                        f"obs_{idx}",
                    )
                )
                idx += 1

    ctx = RunContext(tmp_path, tmp_path)
    base_res = plantclef2024.run_check(
        plantclef2024.SPECIES_ID,
        ctx,
        photos,
        lambda sel: [
            InatPrediction(("Clematis vitalba",), (), "Clematis vitalba", None) for _ in sel
        ],
    )

    def fake_v6(selected: list[Photo]) -> list[V6Evidence]:
        out = []
        for p in selected:
            is_target = p.item.taxon in {
                "Clematis vitalba",
                "Cortaderia selloana",
                "Ulex europaeus",
            }
            sp = p.item.taxon if is_target else "Cytisus scoparius"
            tier = "high_precision" if is_target else "below_threshold"
            prob = 0.92 if is_target else 0.04
            out.append(
                V6Evidence(
                    v6a_probs={sp: prob},
                    v6a_tiers={sp: tier},
                    v6b_probs={sp: prob},
                    v6b_tiers={sp: tier},
                    ensemble_probs={sp: prob},
                    ensemble_tiers={sp: tier},
                    inference_seconds=0.05,
                )
            )
        return out

    v6_species = plantclef2024_v6.run_check(plantclef2024_v6.SPECIES_ID, ctx, photos, fake_v6)
    assert v6_species.configuration["cohort_sha256"] == base_res.configuration["cohort_sha256"]
    by_key = {(m.name, m.stratum): m for m in v6_species.metrics}
    assert by_key["v6_balanced_recall", "test"].target is not None
    assert by_key["v6_balanced_recall", "test"].passed is True
    assert by_key["v6_high_precision_recall", "test"].passed is True
    assert all(metrics.direction(m) is not None for m in v6_species.metrics)

    v6_fa = plantclef2024_v6.run_check(plantclef2024_v6.FALSE_ALARMS, ctx, photos, fake_v6)
    fa_by_key = {(m.name, m.stratum): m for m in v6_fa.metrics}
    assert fa_by_key["v6_high_precision_wrong_subject", "all"].ceiling == 0.01
    assert fa_by_key["v6_balanced_wrong_subject", "test"].ceiling is not None
    assert len(str(v6_fa.configuration["cohort_sha256"])) == 64
    assert all(metrics.direction(m) is not None for m in v6_fa.metrics)


def test_roadside_v6_scores_watchlist_and_verified_no_species_negatives(
    tmp_path: Path, monkeypatch
) -> None:
    from weedz.validation import roadside_v6
    from weedz.validation.v6_models import V6Evidence

    monkeypatch.setattr(roadside_v6, "evidence_identity", lambda _ctx: "roadside-v6-fixture")
    items: list[RoadsideItem] = []
    for split_name in ("val", "test"):
        for k in range(12):
            sid = (
                f"GT_2020-10-06T08_22_{k:02d}.000Z_CT_1.0_"
                f"9.66{k:02d}_55.99{k:02d}_{split_name}_c.jpg"
            )
            items.append(
                RoadsideItem(
                    sid,
                    f"{split_name}/2_cytisus_scoparius/{sid}",
                    split_name,
                    ("Cytisus scoparius",),
                    split_of(sid),
                    True,
                )
            )
            neg_id = (
                f"GT_2020-10-06T09_22_{k:02d}.000Z_CT_2.0_"
                f"9.76{k:02d}_55.89{k:02d}_{split_name}_n.jpg"
            )
            items.append(
                RoadsideItem(
                    neg_id,
                    f"{split_name}/7_no_species/{neg_id}",
                    split_name,
                    (),
                    "held-out" if k % 2 == 0 else "development",
                    True,
                )
            )
    ml_held = "GT_2020-08-17T09_03_01.000Z_CT_3.0_10.01_56.11_ml_h.jpg"
    ml_dev = "GT_2020-08-17T09_03_02.000Z_CT_3.0_10.02_56.12_ml_d.jpg"
    items.append(
        RoadsideItem(
            ml_held,
            f"multilabel/dummy_class/{ml_held}",
            "multilabel",
            ("Cytisus scoparius",),
            "held-out",
            True,
        )
    )
    items.append(
        RoadsideItem(
            ml_dev,
            f"multilabel/dummy_class/{ml_dev}",
            "multilabel",
            ("Cytisus scoparius",),
            "development",
            True,
        )
    )
    chosen_ids = {i.source_id for i in roadside_v6.select_roadside_v6_items(items, None)}
    assert ml_held in chosen_ids
    assert ml_dev not in chosen_ids
    assert not any(
        i.source_split == "val" and not i.positives and i.source_id in chosen_ids for i in items
    )

    def fake_pred(selected: list[RoadsideItem]) -> list[V6Evidence]:
        out = []
        for item in selected:
            pos = bool(item.positives)
            tier = "high_precision" if pos else "below_threshold"
            prob = 0.91 if pos else 0.02
            out.append(
                V6Evidence(
                    v6a_probs={"Cytisus scoparius": prob},
                    v6a_tiers={"Cytisus scoparius": tier},
                    v6b_probs={"Cytisus scoparius": prob},
                    v6b_tiers={"Cytisus scoparius": tier},
                    ensemble_probs={"Cytisus scoparius": prob},
                    ensemble_tiers={"Cytisus scoparius": tier},
                    inference_seconds=0.04,
                )
            )
        return out

    res = roadside_v6.run_check(RunContext(tmp_path, tmp_path), items, fake_pred)
    by_key = {(m.name, m.stratum): m for m in res.metrics}
    assert by_key["v6_balanced_recall", "held-out"].target is not None
    assert by_key["v6_balanced_recall", "held-out"].passed is True
    assert by_key["v6_high_precision_false_alarm_rate", "test"].ceiling == 0.02
    assert by_key["v6_balanced_false_alarm_rate", "test"].ceiling == 0.05
    assert all(metrics.direction(m) is not None for m in res.metrics)


def test_imageweeds_v6_matches_cohort_and_gates_regions_and_species(
    tmp_path: Path, monkeypatch
) -> None:
    from weedz.validation import imageweeds_v6

    note = Annotation(
        id="a1",
        supervision="box",
        taxon="Bassia scoparia",
        label="present",
        box=(10, 10, 50, 50),
        origin="source",
    )
    img = tmp_path / "field.jpg"
    Image.new("RGB", (100, 100), (60, 110, 50)).save(img)
    items = [
        imageweeds.Item(f"maize/img_{i:03d}.jpg", img, f"sha{i}", f"pix{i}", "maize", (note,))
        for i in range(20)
    ]
    proposals = {item.source_id: [{"box": [10, 10, 50, 50]}] for item in items}
    monkeypatch.setattr(imageweeds, "load_items", lambda _ctx: (items, {}, 0))
    monkeypatch.setattr(imageweeds, "_proposals", lambda *_args: (proposals, {}))
    monkeypatch.setattr(imageweeds, "model_inputs", lambda *_args, **_kw: {})
    monkeypatch.setattr(imageweeds, "release_cuda", lambda: None)

    ctx = RunContext(tmp_path, tmp_path)
    base_reg = imageweeds.run_regions(ctx)

    fake_ev = {
        item.source_id: imageweeds_v6.ImageWeedsV6Evidence(
            species_probs={"Bassia scoparia": 0.91, "Amaranthus tuberculatus": 0.04},
            species_tiers={
                "Bassia scoparia": "high_precision",
                "Amaranthus tuberculatus": "below_threshold",
            },
            species_peaks={
                "Bassia scoparia": (0.30, 0.30),
                "Amaranthus tuberculatus": (0.80, 0.80),
            },
            proposals=[
                imageweeds_v6.PeakProposal(
                    species="Bassia scoparia",
                    probability=0.91,
                    tier="high_precision",
                    peak_xy=(0.30, 0.30),
                    box=(10.0, 10.0, 50.0, 50.0),
                )
            ],
            inference_seconds=0.06,
        )
        for item in items
    }
    monkeypatch.setattr(imageweeds_v6, "load_items", lambda _ctx: (items, {}, 0))
    monkeypatch.setattr(imageweeds_v6, "verify_models", lambda _root: {})
    monkeypatch.setattr(imageweeds_v6, "predict_items", lambda _ctx, _items: (fake_ev, {}))

    v6_reg = imageweeds_v6.run_regions(ctx)
    v6_sp = imageweeds_v6.run_species(ctx)
    assert v6_reg.split == base_reg.split == "validation"
    assert v6_sp.split == "validation"
    assert v6_reg.configuration["cohort_sha256"] == base_reg.configuration["cohort_sha256"]
    assert v6_sp.configuration["cohort_sha256"] == base_reg.configuration["cohort_sha256"]

    reg_by_key = {(m.name, m.stratum): m for m in v6_reg.metrics}
    assert reg_by_key["peak_in_box_recall", "held-out"].value == 1.0
    assert reg_by_key["sam2_box_recall", "held-out"].value == 1.0
    # Development is in-sample for v6-patch-mil-dev, so imageweeds-v6 remains ungated like XP4.
    assert not any(metrics.is_gated(m) for m in v6_reg.metrics)

    sp_by_key = {(m.name, m.stratum): m for m in v6_sp.metrics}
    assert sp_by_key["conditional_top1", "held-out"].value == 1.0
    assert sp_by_key["image_species_top1_recall", "held-out"].value == 1.0
    assert sp_by_key["image_species_balanced_recall", "held-out"].value == 1.0
    assert sp_by_key["image_species_high_precision_recall", "held-out"].value == 1.0
    assert "image_species_max_score_at5" not in {m.name for m in v6_sp.metrics}
    assert not any(metrics.is_gated(m) for m in v6_sp.metrics)
    assert all(metrics.direction(m) is not None for m in v6_reg.metrics + v6_sp.metrics)
