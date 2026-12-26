"""Dataset assembly and prototype initialization helpers for 65-class v6 Patch-MIL training."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn as nn
from PIL import Image, ImageEnhance, ImageOps
from torch.utils.data import DataLoader, Dataset

from research.gpu_experiments.backbones import PlantClefBackbone
from research.gpu_experiments.v6_common import (
    CLS_TO_IDX_65,
    N_CLASSES_65,
    PLANTCLEF_KNOWN_65,
    SingleImageDataset,
    degrade_optical,
    load_rgb,
    make_label_vec_65,
    mask_to_grid,
    paste_sam2_cutout,
)
from weedz.classification.nz_screener import (
    NZ_15_UNDERSTORY_V5,
    NZ_15_WATCHLIST,
    NZ_20_LOOKALIKES_V6,
)
from weedz.classification.patch_geometry import make_transform, pad_to_square

PlantItem = tuple[Path, Path, dict[str, Any]]
BgItem = tuple[Path, dict[str, Any], bool]


def _crop_wide(im: Image.Image, rng: random.Random, lo: float, hi: float) -> Image.Image:
    w, h = im.size
    frac = rng.uniform(lo, hi)
    cw, ch = max(64, int(w * frac)), max(64, int(h * frac))
    ox, oy = rng.randint(0, max(0, w - cw)), rng.randint(0, max(0, h - ch))
    return im.crop((ox, oy, ox + cw, oy + ch))


class DensePatch65TrainDataset(
    Dataset[tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]]
):
    """65-class NZ weeds, lookalikes, and clutter negatives with dense SAM 2.1 patch masks."""

    def __init__(
        self,
        plant_items: list[PlantItem],
        bg_items: list[BgItem],
        *,
        image_size: int,
        grid_size: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
        composite_prob: float = 0.62,
    ) -> None:
        self.plant_items = plant_items
        self.bg_items = bg_items
        all_items: list[tuple[str, Any]] = []
        all_items.extend(("plant", x) for x in plant_items)
        all_items.extend(("bg", x) for x in bg_items)
        self.all_items = all_items
        self.neg_plants = [x for x in plant_items if x[2]["class_key"] not in NZ_15_WATCHLIST]
        hard_set = set(NZ_15_UNDERSTORY_V5 + NZ_20_LOOKALIKES_V6)
        self.hard_lookalikes = [x for x in plant_items if x[2]["class_key"] in hard_set]
        self.grid_size = grid_size
        self.num_patches = grid_size * grid_size
        self.composite_prob = composite_prob
        self.tf = make_transform(image_size, mean=mean, std=std)

    def __len__(self) -> int:
        return len(self.all_items)

    def _sample_bg(
        self, payload: BgItem, rng: random.Random
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        root, row, is_wide = payload
        im = load_rgb(root / row["image_path"])
        if rng.random() < 0.5:
            im = ImageOps.mirror(im)
        cropped = _crop_wide(im, rng, 0.24, 0.70) if is_wide else _crop_wide(im, rng, 0.48, 1.0)
        out = degrade_optical(cropped, rng)
        return (
            cast(torch.Tensor, self.tf(pad_to_square(out))),
            torch.zeros(N_CLASSES_65, dtype=torch.float32),
            torch.zeros((self.num_patches, N_CLASSES_65), dtype=torch.float32),
            torch.tensor(1.0, dtype=torch.float32),
        )

    def _add_distractor(
        self,
        comp: Image.Image,
        occ: np.ndarray,
        ci: int,
        img_y: np.ndarray,
        patch_y: np.ndarray,
        rng: random.Random,
    ) -> Image.Image:
        pool = (
            self.hard_lookalikes
            if (self.hard_lookalikes and rng.random() < 0.68)
            else self.neg_plants
        )
        d_root, d_mdir, d_row = rng.choice(pool)
        d_im = load_rgb(d_root / d_row["image_path"])
        comp_out, d_mask = paste_sam2_cutout(
            comp, d_im, d_mdir / f"{d_row['photo_id']}.png", rng, rng.uniform(0.11, 0.42)
        )
        d_occ = mask_to_grid(d_mask, self.grid_size)
        d_ci = CLS_TO_IDX_65[d_row["class_key"]]
        img_y[d_ci] = 1.0
        d_pos = d_occ >= 0.14
        if d_pos.any():
            patch_y[d_pos, d_ci] = 1.0
            if d_ci != ci:
                patch_y[d_pos & (d_occ > occ), ci] = 0.0
        return comp_out

    def _sample_composite(
        self, payload: PlantItem, rng: random.Random
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        root, mask_dir, row = payload
        cls_key = row["class_key"]
        img_y = make_label_vec_65(cls_key)
        patch_y = np.zeros((self.num_patches, N_CLASSES_65), dtype=np.float32)
        ci = CLS_TO_IDX_65[cls_key]

        bg_root, bg_row, is_wide = rng.choice(self.bg_items)
        bg_im = load_rgb(bg_root / bg_row["image_path"])
        if is_wide:
            bg_im = _crop_wide(bg_im, rng, 0.28, 0.65)
        fg_im = load_rgb(root / row["image_path"])
        comp, fg_mask = paste_sam2_cutout(
            bg_im, fg_im, mask_dir / f"{row['photo_id']}.png", rng, rng.uniform(0.07, 0.45)
        )
        occ = mask_to_grid(fg_mask, self.grid_size)
        pos = occ >= 0.14
        if not pos.any():
            pos[int(np.argmax(occ))] = True
        patch_y[pos, ci] = 1.0

        if rng.random() < 0.38 and self.neg_plants:
            comp = self._add_distractor(comp, occ, ci, img_y, patch_y, rng)
        comp = degrade_optical(comp, rng)
        return (
            cast(torch.Tensor, self.tf(pad_to_square(comp))),
            torch.from_numpy(img_y),
            torch.from_numpy(patch_y),
            torch.tensor(1.0, dtype=torch.float32),
        )

    def __getitem__(
        self, idx: int
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        rng = random.Random(int(torch.randint(0, 2**31 - 1, (1,)).item()))
        kind, payload = self.all_items[idx]
        if kind == "bg":
            return self._sample_bg(payload, rng)
        if rng.random() < self.composite_prob and self.bg_items:
            return self._sample_composite(payload, rng)

        root, _, row = payload
        im = load_rgb(root / row["image_path"])
        if rng.random() < 0.5:
            im = ImageOps.mirror(im)
        im = _crop_wide(im, rng, 0.60, 1.0)
        im = ImageEnhance.Brightness(im).enhance(rng.uniform(0.82, 1.18))
        im = ImageEnhance.Color(im).enhance(rng.uniform(0.82, 1.18))
        im = degrade_optical(im, rng)
        return (
            cast(torch.Tensor, self.tf(pad_to_square(im))),
            torch.from_numpy(make_label_vec_65(row["class_key"])),
            torch.zeros((self.num_patches, N_CLASSES_65), dtype=torch.float32),
            torch.tensor(0.0, dtype=torch.float32),
        )


@dataclass(frozen=True)
class V6SplitBundle:
    tr_plants: list[PlantItem]
    tr_bgs: list[BgItem]
    val_nz_paths: list[Path]
    val_nz_cls: list[str]
    val_nz_y: np.ndarray
    cal_paths: list[Path]
    cal_y: np.ndarray
    test_nz_paths: list[Path]
    test_nz_cls: list[str]
    test_nz_y: np.ndarray


def load_v6_splits(
    base: Path,
    *,
    no_foreign_clutter_neg: bool = True,
    deepweeds_train_neg: int = 1500,
    deepweeds_val_neg: int = 300,
) -> V6SplitBundle:
    m_v2 = json.loads((base / "nz_inat_v2/manifest.json").read_text(encoding="utf-8"))
    m_n10 = json.loads((base / "nz_15weeds_v4/manifest.json").read_text(encoding="utf-8"))
    m_us = json.loads((base / "nz_understory_v5/manifest.json").read_text(encoding="utf-8"))
    m_v6 = json.loads((base / "nz_lookalikes_v6/manifest.json").read_text(encoding="utf-8"))
    m_hw = json.loads(
        (base / "nz_lookalikes_v6/hardware_negatives/manifest.json").read_text(encoding="utf-8")
    )
    m_tex = json.loads((base / "nz_textures_v3/manifest.json").read_text(encoding="utf-8"))

    plant_sources = [
        (base / "nz_inat_v2", base / "nz_inat_v2/sam2_masks", m_v2),
        (base / "nz_15weeds_v4", base / "nz_15weeds_v4/sam2_masks", m_n10),
        (base / "nz_understory_v5", base / "nz_understory_v5/sam2_masks", m_us),
        (base / "nz_lookalikes_v6", base / "nz_lookalikes_v6/sam2_masks", m_v6),
    ]
    tr_plants = [
        (root, mdir, r)
        for root, mdir, rows in plant_sources
        for r in rows
        if r["split"] == "train" and r["class_key"] in CLS_TO_IDX_65
    ]

    dw_tr, dw_va, dan_tr, dan_va = _load_foreign_negatives(
        base, no_foreign_clutter_neg, deepweeds_train_neg, deepweeds_val_neg
    )
    tr_bgs: list[BgItem] = (
        [
            (base / "nz_inat_v2", r, False)
            for r in m_v2
            if r["split"] == "train" and r["role"] == "incidental"
        ]
        + [(base / "nz_textures_v3", r, False) for r in m_tex if r["split"] == "train"]
        + [
            (base / "nz_lookalikes_v6", r, False)
            for r in m_v6
            if r["split"] == "train" and r["role"] == "nonplant_fungi_v6"
        ]
        + [
            (base / "nz_lookalikes_v6/hardware_negatives", r, False)
            for r in m_hw
            if r["split"] == "train"
        ]
        + [(base / "deepweeds", r, False) for r in dw_tr]
        + dan_tr
    )

    val_p, val_c, val_y = _collect_nz_split(base, plant_sources, m_tex, m_hw, "val")
    test_p, test_c, test_y = _collect_nz_split(base, plant_sources, m_tex, m_hw, "test")
    cal_extra = [base / "deepweeds" / r["image_path"] for r in dw_va] + dan_va
    cal_paths = val_p + cal_extra
    cal_y = np.concatenate(
        [val_y, np.zeros((len(cal_extra), N_CLASSES_65), dtype=np.float32)], axis=0
    )
    return V6SplitBundle(
        tr_plants=tr_plants,
        tr_bgs=tr_bgs,
        val_nz_paths=val_p,
        val_nz_cls=val_c,
        val_nz_y=val_y,
        cal_paths=cal_paths,
        cal_y=cal_y,
        test_nz_paths=test_p,
        test_nz_cls=test_c,
        test_nz_y=test_y,
    )


def _load_foreign_negatives(
    base: Path, skip: bool, dw_tr_cap: int, dw_va_cap: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[BgItem], list[Path]]:
    if skip:
        return [], [], [], []
    m_dw = json.loads((base / "deepweeds/manifest.json").read_text(encoding="utf-8"))
    m_dneg = json.loads((base / "danish_clutter_neg/manifest.json").read_text(encoding="utf-8"))
    dw_tr = [r for r in m_dw if r["split"] == "train" and r["is_negative"]][:dw_tr_cap]
    dw_va = [r for r in m_dw if r["split"] == "val" and r["is_negative"]][:dw_va_cap]
    dan_tr = [(base / "danish_clutter_neg", r, True) for r in m_dneg if r["split"] == "train"] * 5
    dan_va = [base / "danish_clutter_neg" / r["image_path"] for r in m_dneg if r["split"] == "val"]
    return dw_tr, dw_va, dan_tr, dan_va


def _collect_nz_split(
    base: Path,
    plant_sources: list[tuple[Path, Path, list[dict[str, Any]]]],
    m_tex: list[dict[str, Any]],
    m_hw: list[dict[str, Any]],
    split: str,
) -> tuple[list[Path], list[str], np.ndarray]:
    comb: list[tuple[Path, str]] = []
    for root, _, rows in plant_sources:
        for r in rows:
            if r["split"] == split:
                comb.append((root / r["image_path"], r["class_key"]))
    for r in m_tex:
        if r["split"] == split:
            comb.append((base / "nz_textures_v3" / r["image_path"], r["class_key"]))
    for r in m_hw:
        if r["split"] == split:
            comb.append(
                (base / "nz_lookalikes_v6/hardware_negatives" / r["image_path"], r["class_key"])
            )
    return (
        [p for p, _ in comb],
        [c for _, c in comb],
        np.stack([make_label_vec_65(c) for _, c in comb]),
    )


def proto_weights_plantclef_65(backbone: PlantClefBackbone) -> tuple[torch.Tensor, torch.Tensor]:
    head: Any = backbone.model.head
    orig_w = head.weight.detach().clone()
    orig_b = head.bias.detach().clone()
    pw = torch.empty(N_CLASSES_65, 768)
    nn.init.normal_(pw, std=0.02)
    pb = torch.full((N_CLASSES_65,), -2.5)
    for cls_name, pc_names in PLANTCLEF_KNOWN_65.items():
        ci = CLS_TO_IDX_65.get(cls_name)
        if ci is None:
            continue
        matched = [
            idx
            for idx, lbl in enumerate(backbone.labels)
            if any(
                lbl.replace("×", "x") == n or lbl.replace("×", "x").startswith(n + " ")
                for n in pc_names
            )
        ]
        if matched:
            pw[ci].copy_(orig_w[matched].mean(dim=0))
            pb[ci].copy_(orig_b[matched].mean())
    return pw, pb


@torch.inference_mode()
def proto_weights_centroids_65(
    vit: Any,
    tr_plants: list[PlantItem],
    *,
    image_size: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
    device: str,
) -> tuple[torch.Tensor, torch.Tensor]:
    paths = [root / r["image_path"] for root, _, r in tr_plants]
    cls_idx = np.array([CLS_TO_IDX_65[r["class_key"]] for _, _, r in tr_plants], dtype=np.int32)
    dl = DataLoader(
        SingleImageDataset(paths, image_size, mean, std),
        batch_size=16,
        shuffle=False,
        num_workers=6,
        pin_memory=True,
    )
    vit.eval()
    embs = []
    for xb in dl:
        with torch.autocast("cuda", dtype=torch.bfloat16):
            toks = vit.forward_features(xb.to(device, non_blocking=True))
        embs.append(torch.nn.functional.normalize(toks[:, 0].float(), dim=-1).cpu().numpy())
    all_e = np.concatenate(embs, axis=0)
    pw = torch.zeros((N_CLASSES_65, all_e.shape[1]), dtype=torch.float32)
    pb = torch.full((N_CLASSES_65,), -2.2, dtype=torch.float32)
    for ci in range(N_CLASSES_65):
        sub = all_e[cls_idx == ci]
        if len(sub) > 0:
            c = sub.mean(axis=0)
            c = c / max(float(np.linalg.norm(c)), 1e-8)
            pw[ci] = torch.from_numpy(c * 8.0)
    return pw, pb
