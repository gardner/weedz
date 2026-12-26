"""Train Stage-2 SigLIP 2 SO400M (1152-dim) Botanical & Trap-Hardware ContextVerifierHead v6."""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
from PIL import Image, ImageDraw
from sklearn.metrics import average_precision_score, roc_auc_score
from torch.utils.data import DataLoader, TensorDataset

from research.gpu_experiments.v6_common import SIGLIP2_WEIGHTS, load_rgb
from weedz.classification.nz_screener import NZ_65_CLASSES
from weedz.classification.stage2_verifier import (
    ContextVerifierHead,
    Siglip2VisionEncoder,
    extract_tight_and_context_crops,
)

CLS_TO_IDX = {c: i for i, c in enumerate(NZ_65_CLASSES)}
N_CLS = len(NZ_65_CLASSES)
VerifierItem = tuple[Path, str | None, bool, bool]


def _make_synthetic_watermark_crop(base_im: Image.Image, rng: random.Random) -> Image.Image:
    """Stamp a bright-green or orange trail-camera brand watermark badge onto an image."""
    im = base_im.convert("RGB").copy()
    w, h = im.size
    draw = ImageDraw.Draw(im)
    bw = rng.randint(max(60, w // 4), max(90, w // 2))
    bh = max(24, bw // 4)
    x0 = rng.randint(0, max(0, w - bw))
    y0 = rng.randint(0, max(0, h - bh))
    if rng.random() < 0.6:
        draw.ellipse([x0, y0, x0 + bw, y0 + bh], fill=(12, 18, 12), outline=(30, 210, 50), width=4)
        draw.text((x0 + bw // 6, y0 + bh // 4), "RECONYX", fill=(40, 225, 60))
    else:
        draw.rectangle(
            [x0, y0, x0 + bw, y0 + bh], fill=(225, 95, 20), outline=(255, 255, 255), width=2
        )
        draw.text((x0 + 8, y0 + bh // 4), "BUSHNELL HD", fill=(255, 255, 255))
    return im


def _extract_pair_features(
    enc: Siglip2VisionEncoder, items: list[VerifierItem], seed: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rng = random.Random(seed)
    tights: list[Image.Image] = []
    ctxs: list[Image.Image] = []
    y_sp = np.zeros((len(items), N_CLS), dtype=np.float32)
    y_np = np.zeros(len(items), dtype=np.float32)

    for i, (path, cls_key, is_np, add_wm) in enumerate(items):
        im = load_rgb(path)
        if add_wm:
            im = _make_synthetic_watermark_crop(im, rng)
            px, py = 0.5, 0.5
        else:
            px, py = rng.uniform(0.32, 0.68), rng.uniform(0.32, 0.68)
        tc, cc, _, _ = extract_tight_and_context_crops(im, (px, py))
        tights.append(tc)
        ctxs.append(cc)
        if cls_key is not None and cls_key in CLS_TO_IDX:
            y_sp[i, CLS_TO_IDX[cls_key]] = 1.0
        if is_np:
            y_np[i] = 1.0

    return enc.encode(tights, batch_size=48), enc.encode(ctxs, batch_size=48), y_sp, y_np


def _gather_plant_rows(
    plant_sources: list[tuple[Path, list[dict[str, Any]]]], split: str, cap: int
) -> list[VerifierItem]:
    out: list[VerifierItem] = []
    per_cls: dict[str, int] = {}
    for root, rows in plant_sources:
        for r in rows:
            if r["split"] != split:
                continue
            ck = r["class_key"]
            if ck in CLS_TO_IDX and per_cls.get(ck, 0) < cap:
                per_cls[ck] = per_cls.get(ck, 0) + 1
                out.append((root / r["image_path"], ck, False, False))
            elif ck not in CLS_TO_IDX and r.get("role") in ("incidental", "nonplant_fungi_v6"):
                out.append((root / r["image_path"], None, True, False))
    return out


def _gather_split(
    base: Path,
    plant_sources: list[tuple[Path, list[dict[str, Any]]]],
    m_tex: list[dict[str, Any]],
    m_hw: list[dict[str, Any]],
    split: str,
    cap: int,
) -> list[VerifierItem]:
    out = _gather_plant_rows(plant_sources, split, cap)
    out.extend(
        (base / "nz_textures_v3" / r["image_path"], None, True, False)
        for r in m_tex
        if r["split"] == split
    )
    for r in m_hw:
        if r["split"] != split:
            continue
        p = base / "nz_lookalikes_v6/hardware_negatives" / r["image_path"]
        out.append((p, None, True, False))
        if split == "train":
            out.append((p, None, True, False))
            out.append((p, None, True, True))
    return out


def _train_verifier_head(
    tr_data: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    va_data: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    epochs: int,
    device: str,
) -> tuple[ContextVerifierHead, dict[str, torch.Tensor], float]:
    tr_t, tr_c, tr_ysp, tr_ynp = tr_data
    va_t, va_c, _, va_ynp = va_data
    head = ContextVerifierHead(embed_dim=1152, num_classes=N_CLS, hidden_dim=512).to(device)
    sp_pos_w = torch.tensor(
        [(len(tr_ysp) - tr_ysp[:, c].sum()) / max(1.0, tr_ysp[:, c].sum()) for c in range(N_CLS)],
        dtype=torch.float32,
        device=device,
    ).clamp(1.0, 20.0)
    sp_crit = nn.BCEWithLogitsLoss(pos_weight=sp_pos_w)
    np_pos_w = torch.tensor(
        [(len(tr_ynp) - tr_ynp.sum()) / max(1.0, float(tr_ynp.sum()))],
        dtype=torch.float32,
        device=device,
    ).clamp(1.0, 8.0)
    np_crit = nn.BCEWithLogitsLoss(pos_weight=np_pos_w)

    opt = torch.optim.AdamW(head.parameters(), lr=1.2e-3, weight_decay=2e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    dl = DataLoader(
        TensorDataset(
            torch.from_numpy(tr_t),
            torch.from_numpy(tr_c),
            torch.from_numpy(tr_ysp),
            torch.from_numpy(tr_ynp),
        ),
        batch_size=128,
        shuffle=True,
    )
    va_tt = torch.from_numpy(va_t).to(device)
    va_ct = torch.from_numpy(va_c).to(device)
    best_auc = -1.0
    best_state: dict[str, torch.Tensor] | None = None

    for _ep in range(epochs):
        head.train()
        for tb, cb, ysb, ynb in dl:
            opt.zero_grad()
            sl, nl = head(tb.to(device), cb.to(device))
            loss = sp_crit(sl, ysb.to(device)) + 1.5 * np_crit(
                nl.unsqueeze(1), ynb.to(device).unsqueeze(1)
            )
            loss.backward()
            opt.step()
        sched.step()
        head.eval()
        with torch.inference_mode():
            _, vnl = head(va_tt, va_ct)
            auc = float(roc_auc_score(va_ynp, torch.sigmoid(vnl).cpu().numpy()))
        if auc > best_auc:
            best_auc = auc
            best_state = {k: v.detach().cpu().clone() for k, v in head.state_dict().items()}

    assert best_state is not None
    head.load_state_dict(best_state)
    return head, best_state, best_auc


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--epochs", type=int, default=28)
    ap.add_argument("--out", type=Path, default=Path("runs/nz-v6-siglip2-verifier"))
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    base = Path("data/gpu-experiments")
    plant_sources = [
        (base / name, json.loads((base / f"{name}/manifest.json").read_text(encoding="utf-8")))
        for name in ("nz_inat_v2", "nz_15weeds_v4", "nz_understory_v5", "nz_lookalikes_v6")
    ]
    m_hw = json.loads(
        (base / "nz_lookalikes_v6/hardware_negatives/manifest.json").read_text(encoding="utf-8")
    )
    m_tex = json.loads((base / "nz_textures_v3/manifest.json").read_text(encoding="utf-8"))

    tr_items = _gather_split(base, plant_sources, m_tex, m_hw, "train", cap=55)
    va_items = _gather_split(base, plant_sources, m_tex, m_hw, "val", cap=25)
    te_items = _gather_split(base, plant_sources, m_tex, m_hw, "test", cap=25)

    enc = Siglip2VisionEncoder(SIGLIP2_WEIGHTS, device=args.device)
    t0 = time.perf_counter()
    tr_data = _extract_pair_features(enc, tr_items, seed=101)
    va_data = _extract_pair_features(enc, va_items, seed=202)
    te_t, te_c, te_ysp, te_ynp = _extract_pair_features(enc, te_items, seed=303)
    print(f"Encoded all SigLIP2 tight+context pairs in {time.perf_counter() - t0:.1f}s")
    del enc
    torch.cuda.empty_cache()

    head, best_state, best_auc = _train_verifier_head(tr_data, va_data, args.epochs, args.device)
    torch.save(best_state, args.out / "head.pt")

    head.eval()
    with torch.inference_mode():
        tsl, tnl = head(
            torch.from_numpy(te_t).to(args.device), torch.from_numpy(te_c).to(args.device)
        )
        tnp = torch.sigmoid(tnl).cpu().numpy()
        tsp = torch.sigmoid(tsl).cpu().numpy()

    is_hw_test = np.array(["hardware_negatives" in str(x[0]) for x in te_items], dtype=np.bool_)
    is_plant_test = te_ynp == 0.0
    summary: dict[str, Any] = {
        "num_botanical_classes": N_CLS,
        "val_nonplant_roc_auc": round(best_auc, 5),
        "test_nonplant_roc_auc": round(float(roc_auc_score(te_ynp, tnp)), 5),
        "test_nonplant_pr_auc": round(float(average_precision_score(te_ynp, tnp)), 5),
        "test_hardware_mean_nonplant_prob": round(float(tnp[is_hw_test].mean()), 4)
        if is_hw_test.any()
        else None,
        "test_hardware_veto_rate_at_0.80": round(float((tnp[is_hw_test] >= 0.80).mean()), 4)
        if is_hw_test.any()
        else None,
        "test_real_plant_false_veto_rate_at_0.80": round(
            float((tnp[is_plant_test] >= 0.80).mean()), 4
        ),
        "test_15weed_species_mAP": round(
            float(np.mean([average_precision_score(te_ysp[:, c], tsp[:, c]) for c in range(15)])),
            4,
        ),
    }
    (args.out / "results.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
