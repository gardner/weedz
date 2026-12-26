# Weedz Status Report — December 2026

**Date:** 26 December 2026  
**Branch:** `feat/benchmark-diagnostics`  
**Primary Benchmark Receipt:** [`benchmarks/open-datasets-v6-comprehensive-20261226.json`](../benchmarks/open-datasets-v6-comprehensive-20261226.json)  
**Dataset Strategy:** [`needed-datasets.md`](../needed-datasets.md)

---

## 1. The Problem

### 1.1 Unrecorded Invasive Plants in Existing Photographs

Public biodiversity archives and conservation trail cameras capture millions of ground-level New Zealand photographs every year. Most of these photographs record a bird, mammal, insect, fungus, or landscape. When an invasive plant grows in the background of that frame, the observation metadata does not record the plant.

Weedz converts large collections of eligible photographs into a short, accurate queue of **localized, species-specific weed candidates for human verification**. Each candidate must preserve:

1. the original image and a tight bounding box or crop on the candidate plant;
2. calibrated species probabilities and an alert tier (`high_precision` or `balanced`);
3. original observation metadata, attribution, and reuse licence, kept separate from machine suggestions;
4. an auditable human review state (`confirmed`, `lookalike`, `nonplant`, or `unsure`).

A machine prediction does not change a bird observation into a weed record. Only a completed human check creates a verified biosecurity finding.

### 1.2 Why Standard Classifiers and Early Baselines Failed

Our November and December 2026 evaluations exposed four technical failure modes in standard vision pipelines:

1. **Whole-frame feature dilution (`B1` BioCLIP 2 zero-shot, `B2` whole-frame PlantCLEF):** When a background weed covers less than `6%` of the image, global `[CLS]` pooling averages the weed patches with surrounding forest, soil, or sky. On held-out New Zealand incidental scenes (`n = 408`), zero-shot BioCLIP 2 reached only `0.2019` macro PR-AUC, `1.7%` recall on small (`2%–6%`) and tiny (`<2%`) weeds, and `18.3%` small-weed localization.
2. **Closed-set 7,806-species softmax dilution (`B3` PlantCLEF `4x4`):** Dividing probability mass across 7,806 world plant species pushed real field-weed probabilities down to `0.0008–0.018`. On `ImageWeeds`, raw `4x4` PlantCLEF reached only `0.6657` macro mAP and `55.4%` point-in-box accuracy.
3. **Class-agnostic mask explosion (`SAM3 -> EfficientNet`, November 2026):** Generic `"plant"` and `"flower"` segmentation generated `3,930` candidate masks across `300` New Zealand photos (`13.1` masks per photo), produced zero masks on `26` photos, agreed across crop views on only `22.8%` (`898/3,930`) of proposals, and missed the `95%` plant-retention intake gate on ADE20K (`50%–75%` retention).
4. **Native lookalike, trap-hardware, and multi-tile false alarms (`v4`, 30-class Patch-MIL):** Training a 30-class Patch-MIL head fixed recall (`94.1%` Rec@1%FPR), but multi-tile `max`/Top-K pooling shifted background scores upward. At `p >= 0.50`, `v4` still triggered false alarms on `34.9%` of unseen native New Zealand ferns (*Blechnum*, *Asplenium*, *Polystichum*), `68.2%` of native forest-understory plants, `75.0%` of predator-trap hardware (wire-mesh stoat bait cages and wooden trap boxes), and `97.0%–100.0%` of 12-MP Danish roadside negative frames (`3x3`–`4x4`).

---

## 2. Where We Are At (December 2026)

### 2.1 Production Two-Stage Cascade Architecture (`v6`)

We replaced class-agnostic mask generation and global pooling with a **Two-Stage Dual-Foundation Patch-MIL + `SigLIP 2` Context Verifier Cascade** in [`src/weedz/classification/`](../src/weedz/classification/) (`uv run main.py screen-weeds`).

```mermaid
flowchart LR
    A["Input Photo or Stationary Trailcam Burst"] --> B["Bar & Corner Logo Masking (RECONYX, Browning, Bushnell)"]
    B --> C["Stage 1a: Fast 1x1 Unshifted Triage + Median Site Consensus"]
    C -- "Below triage gate" --> D["Pass (Below Threshold)"]
    C -- "Candidate >= gate" --> E["Stage 1b: 3x3 / 4x4 Dual-Foundation Patch-MIL"]
    subgraph Dual["Dual Botanical Backbones (65 NZ Classes)"]
        E1["PlantCLEF DINOv2 ViT-B/14 (518px, 37x37 patches)"]
        E2["Pl@ntDINO DINOv3 ViT-L/16-290M (768px, 48x48 = 2,304 patches)"]
    end
    E --> E1
    E --> E2
    E1 --> F["Affine (Shift, Temp) Multi-Tile Calibration + 8-Connected Heatmap Boxes"]
    E2 --> F
    F --> G["Stage 2: SigLIP 2 SO400M Tight + Context Non-Plant & Trap-Hardware Veto"]
    G --> H["Interactive HTML Active-Learning Triage Queue + JSON Receipt"]
```

Key components implemented and unit-tested (`2,229` repository tests passing):

- **65-Class New Zealand Botanical Taxonomy (`NZ_65_CLASSES`):** Covers **15 priority DOC and regional council watchlist weeds** plus **50 native New Zealand lookalike classes** (ground and epiphytic ferns, podocarps, southern beech *Fuscospora*/*Lophozonia*, divaricating shrubs *Coprosma*/*Myrsine*/*Discaria*, palmate *Pseudopanax*/*Schefflera*, serrated *Aristotelia*/*Fuchsia*/*Rubus cissoides*, native lianas *Clematis paniculata*/*Parsonsia*/*Ripogonum*, and native tussocks, rushes, and sedges *Austroderia*/*Chionochloa*/*Carex*/*Juncus*/*Gahnia*).
- **High-Resolution `768x768` (`48x48`) `Pl@ntDINO` Patch-MIL:** Uses rotary position embeddings (RoPE) on `DINOv3 ViT-L/16-290M` (`2,304` spatial tokens per tile) paired with `PrototypeResidualHead` Top-K LogSumExp MIL pooling and 8-connected variable-aspect-ratio box extraction (`extract_heatmap_boxes`).
- **Affine Multi-Tile Clutter Calibration (`fit_affine_calibration`):** Fits monotonic per-class `(shift, temperature)` parameters directly on `3x3` validation grids to cancel the extreme-value logit shift of 10-tile pooling while preserving unshifted single-frame Stage-1a triage sensitivity.
- **Stage-2 `SigLIP 2 SO400M-384` Hardware & Non-Plant Verifier:** Evaluates paired tight and context crops around the Stage-1 spatial peak (`0.9961` test non-plant ROC-AUC, `100.0%` unseen predator-trap hardware veto rate at `0.80`, and `1.45%` false-veto rate on real plants).
- **Stationary Camera Consensus (`aggregate_site_consensus`):** Takes the pixel-wise temporal median across frames from the same camera site so transient birds, cats, possums, and stoats present in fewer than `50%` of frames drop out automatically.

---

### 2.2 Summary of Open-Dataset Benchmarks (`38,000+` Real Photographs)

We acquired, partitioned (strictly by observer, burst, or GPS buffer), and benchmarked six open datasets plus `416` DOC trail-camera sites:

| Benchmark Cohort | Images / Instances | Split Discipline | Key `v6` Metric | Baseline $\rightarrow$ `v6` Result |
| --- | --- | --- | --- | --- |
| **NZ 65-Class + Trap Hardware** | `14,475` photos + `7,642` SAM 2.1 masks (`n = 2,611` test) | Observer-disjoint | Macro 15-weed PR-AUC / Rec@1%FPR | `0.9207` (`v4`) $\rightarrow$ **`0.9558`** (**`97.99%`** Rec@1%FPR) |
| **NZ Multi-Scale Incidental** | `408` held-out scenes (`<2%`, `2–6%`, `6–15%` weed area) | Observer-disjoint cutouts & wildlife | Macro PR-AUC / Small Rec@5%FPR / Pointing | `0.2019` (`B1`) $\rightarrow$ **`0.8872`** / **`76.7%`** (`v6b`) / **`100.0%`** loc. |
| **Pl@ntNet Danish Roadside (12-MP)** | `341` real `4024x3036` scenes (`0` Danish train positives) | `>= 50 m` GPS-disjoint, zero-shot | *Cytisus* Rec@1%FPR / Pure-Neg FPR@`0.50` | `28.1%` (`PlantCLEF`) $\rightarrow$ **`82.8%`** (`v6b`) / **`100.0%` $\rightarrow$ `1.5%`** FPR |
| **ImageWeeds Human Boxes** | `3,208` field photos, `6,932` human boxes (`1,026` test boxes) | Stratified split, `0` boxes in train | Weakly-supervised Point-in-Box / Macro F1 | `55.4%` (`PlantCLEF`) / `31.3%` (`ViT-B`) $\rightarrow$ **`98.36%`** / **`0.9542`** |
| **Leafy Spurge Drone Survey** | `900` `39x39` crops + `900` `1024x1024` drone GeoTIFFs | Official `700/100/100` spatial split | Test Accuracy / Precision @ 90% Val Recall | `67.0%` / `63.6%` (CPU repo) $\rightarrow$ **`85.0%`** / **`81.0%`** |
| **DeepWeeds Rangeland Clutter** | `17,509` field photos (`9,106` negatives, `2,699` test) | Camera-burst grouped split | 9-Class Accuracy / Negative Rejection PR-AUC | `19.08%` (`BioCLIP 2` 0-shot) $\rightarrow$ **`98.15%`** / **`0.9993`** |
| **DOC LILA NZ Trail Cameras** | `1,818` daytime frames across `416` camera sites + `174` held-out NZ wildlife | Unlabelled operational triage & held-out test audit | High-Precision Sites (`1%` Val FPR) & Hardware Veto | `51` (`v4`) $\rightarrow$ **`30` DOC sites** (`0` wire cages in top-12) |

---

### 2.3 Multi-Scale Background Detection Breakthrough

![NZ Multi-Scale Incidental Weed Detection Progression](figures/december-2026/fig1-nz-incidental-progression.svg)

Increasing `Pl@ntDINO DINOv3 ViT-L/16` input resolution from `512x512` (`32x32` patches) to `768x768` (`48x48` patches) shrank each spatial token's receptive stride by `2.25x` in area. On `n = 408` held-out New Zealand incidental scenes:

- **Small weeds (`2%–6%` of image area):** Correct-species recall at `5%` FPR increased from `1.7%` (`B1` BioCLIP 2) and `8.3%` (`B3` PlantCLEF `4x4`) to `46.7%` (`v5b 512px`) and **`76.7%` (`v6b 768px`)**.
- **Tiny weeds (`<2%` of image area):** Correct-species recall at `5%` FPR increased from `1.7%` (`B1`, `B3`) and `16.7%` (`v5b 512px`) to **`41.7%` (`v6b 768px`)**.
- **Pointing localization:** Reached **`100.0%` (`180/180`)** across medium, small, and tiny weeds on both `v6b` and `v6-Ensemble`, with **`0.00%` false-positive rate** on pure wildlife frames.

---

### 2.4 False-Alarm Collapse and the Cross-Camera Negative Rule

![Hard-Negative False-Alarm Rate Collapse](figures/december-2026/fig2-false-alarm-collapse.svg)

Combining the 65-class New Zealand native flora taxonomy, CC0/CC-BY predator-trap hardware negatives, and affine `3x3` clutter calibration reduced `p >= 0.50` false alarms by orders of magnitude across every hard-negative group:

- **Unseen native New Zealand ferns (`n = 252`):** *Asparagus scandens* false alarms dropped from `34.92%` (`v4`) to `0.79%` (`v5b`) and **`0.00%` (`0/252` in `v6-Ensemble`)**.
- **Unseen native forest-understory flora (`n = 469`, 15 taxa):** Any-weed false alarms dropped **`158x`** (`68.23%` $\rightarrow$ **`0.43%`**).
- **Unseen `v6` native lookalikes (`n = 592`, 20 beech, palmate, serrated, and rush/tussock taxa):** Any-weed false alarms dropped **`68x`** (`68.75%` $\rightarrow$ **`1.01%`**).
- **Unseen predator-trap and fence hardware:** Any-weed false alarms dropped from `75.00%` (`v4`) to **`0.00%`** (`v6-Ensemble`), backed by Stage-2 `SigLIP 2`'s `100.0%` hardware veto rate.
- **Zero-shot 12-MP Danish roadside pure negatives (`n = 200`):** Multi-tile `4x4` false alarms at `p >= 0.50` dropped **`66x`** (`100.0%` $\rightarrow$ **`1.5%`**; `3x3` dropped `97.0%` $\rightarrow$ `1.5%`), and `p >= 0.75` false alarms dropped **`182x`** (`91.0%` $\rightarrow$ **`0.5%`**).

> **Key Engineering Finding — Do Not Add Foreign-Camera Negative-Only Data:** In a controlled `v6a` ablation, adding `7_no_species` negative frames from Danish roof-mounted cameras without positive weeds from that same camera sensor taught the model a camera-sensor shortcut. That shortcut depressed zero-shot Danish *Cytisus scoparius* PR-AUC from `0.9011` to `0.4730`. Domain-clean New Zealand training paired with post-hoc affine `(shift, temperature)` calibration achieved both high recall (`0.9011` `v6a-clean`, `0.9359` `v6-Ensemble`) and low false alarms (`1.5%`) without cross-sensor shortcuts.

---

### 2.5 External Open-Dataset Validation (Human Boxes, 12-MP Roadsides, Drones, and Rangelands)

![External Open-Dataset Benchmarks](figures/december-2026/fig3-open-dataset-benchmarks.svg)

1. **Weakly-Supervised Human Bounding-Box Localization (`ImageWeeds`, `3,208` Photos, `6,932` Human Boxes, `0` Training Boxes):**
   - We trained `WeakPatchMIL` using **image-level species presence labels only** (`0` bounding boxes during training) and tested on `1,026` held-out human bounding boxes across four weed species (`horseweed`, `kochia`, `ragweed`, `redrootpigweed`).
   - `PlantCLEF DINOv2 ViT-B/14 (518px)` achieved `1.0000` image mAP by shortcutting on species-correlated soil and pot trays, landing inside the human box only **`31.29%`** of the time.
   - **`Pl@ntDINO DINOv3 ViT-L/16 (768x768, 48x48)`** ignored soil, pots, plant tags, and greenhouse benches, achieving **`0.9973` macro mAP, `0.9542` macro F1, and `98.36%` point-in-human-box accuracy** without a single training box. Because `extract_heatmap_boxes` tightly frames the plant meristem and leaf rosette inside loose human pot boxes, raw box IoU is `0.070` while human-box pointing accuracy is `98.36%`.
2. **Zero-Shot 12-MP (`4024x3036`) `Pl@ntNet Danish Roadside` Clutter (`n = 341`, `>= 50 m` GPS-Disjoint):**
   - With zero Danish training images, `v6-Ensemble (4x4)` reached **`0.9359` *Cytisus scoparius* PR-AUC** (`79.69%` Rec@1%FPR; **`82.81%`** on `v6b`) and `0.9106` any-target ROC-AUC at `310 ms` per 12-MP frame across dual RTX 5090 GPUs.
3. **Official Repository `Leafy Spurge` Benchmark (`900` Surveyed Points + `1024x1024` Drone Context GeoTIFFs):**
   - Adding `192x192` and `512x512` surrounding context windows from the `1024x1024` drone tiles to the `39x39` survey crop with `Pl@ntDINO ViT-L/16` raised held-out test accuracy from **`67.0%` to `85.0%` (`+18.0` percentage points)**, raised test AP from `0.8572` to `0.9288`, and cut false positives at `90%` validation recall from `24` to `11`.
4. **`DeepWeeds` Rangeland Clutter (`17,509` Field Photos, `2,699` Burst-Disjoint Test Photos):**
   - Frozen **`Dual-Foundation (PlantCLEF + Pl@ntDINO)`** reached **`98.15%` 9-class accuracy**, `0.9770` macro F1, `0.9941` 8-weed macro PR-AUC, and **`0.9993` negative-clutter rejection PR-AUC** (compared with `19.08%` accuracy for zero-shot BioCLIP 2).

---

### 2.6 Per-Species New Zealand Watchlist Performance and 416-Site DOC Trail-Camera Sweep

![Held-Out Per-Species PR-AUC Across 15 Priority NZ Watchlist Weeds](figures/december-2026/fig4-nz65-per-species-prauc.svg)

On the held-out observer-disjoint New Zealand test set (`n = 2,611`), **13 of the 15 priority watchlist weeds exceed `0.963` PR-AUC**, **9 species achieve `100.0%` recall at `1%` negative FPR**, and **13 species achieve `100.0%` recall at `5%` negative FPR** (`99.83%` macro Rec@5%FPR):

| Watchlist Species | Common Name | PR-AUC | Rec @ 1% FPR | Rec @ 5% FPR | Status |
| --- | --- | ---: | ---: | ---: | --- |
| *Lupinus polyphyllus* | Russell lupin | `1.0000` | `100.0%` | `100.0%` | Production-ready |
| *Hedychium gardnerianum* | Kahili ginger | `1.0000` | `100.0%` | `100.0%` | Production-ready |
| *Berberis darwinii* | Darwin's barberry | `1.0000` | `100.0%` | `100.0%` | Production-ready |
| *Lonicera japonica* | Japanese honeysuckle | `0.9894` | `100.0%` | `100.0%` | Production-ready |
| *Tradescantia fluminensis* | Wandering willie | `0.9869` | `100.0%` | `100.0%` | Production-ready |
| *Passiflora tripartita* | Banana passionfruit | `0.9866` | `100.0%` | `100.0%` | Production-ready |
| *Pinus contorta* | Wilding lodgepole pine | `0.9859` | `100.0%` | `100.0%` | Production-ready |
| *Asparagus scandens* | Climbing asparagus | `0.9848` | `100.0%` | `100.0%` | Production-ready (`0.0%` fern FPR) |
| *Clematis vitalba* | Old man's beard | `0.9833` | `97.5%` | `98.8%` | Production-ready |
| *Solanum mauritianum* | Woolly nightshade | `0.9647` | `100.0%` | `100.0%` | Production-ready |
| *Cytisus scoparius* | Scotch broom | `0.9636` | `98.1%` | `100.0%` | Production-ready (`82.8%` 12-MP 0-shot Rec@1%FPR) |
| *Ulex europaeus* | Gorse | `0.9633` | `97.5%` | `98.8%` | Production-ready |
| *Araujia sericifera* | Moth plant | `0.9631` | `94.3%` | `100.0%` | Production-ready |
| *Cortaderia selloana* | Pampas grass | `0.8263` | `87.0%` | `100.0%` | Needs vegetative vs. *C. jubata*/*Austroderia* data |
| *Cortaderia jubata* | Purple pampas | `0.7389` | `95.5%` | `100.0%` | Needs close-up plume & leaf-sheath data |

**Operational 416-Site DOC Trail-Camera & 174 Held-Out NZ Wildlife Sweep:**
- Across `1,818` daytime frames from `416` DOC trail-camera sites and `174` strictly held-out (`split == "test"`) New Zealand wildlife photographs, `v6-Ensemble + SigLIP2-v6` flagged **`30` high-precision DOC camera sites** (`1%` validation FPR; `110` balanced) and **`3` held-out wildlife photographs** (`7` balanced), exporting a tier-ranked 150-item interactive review batch.
- Visual audit confirmed **`0` wire-mesh stoat bait cages (`LC2`, `LC3`, `EBR`) and `0` wooden predator-trap boxes (`PS1`, `PS2`)** in the top-12 trail-camera crops, while real *Cytisus scoparius* (`LCC_R51`, `LCC_R39`), urban-reserve *Tradescantia fluminensis* (`WLG_S37`, `PS3_CAM6609`), and riverbed broadleaf rosettes (`WMP_WMILCAM22`) surfaced cleanly.
- Masking bottom-left and bottom-right `Browning`/`Bushnell`/`RECONYX` corner watermarks in `mask_trailcam_bars` ([`src/weedz/classification/nz_screener.py`](../src/weedz/classification/nz_screener.py)) eliminated the earlier `Z20_3II169` corner-logo false trigger from the top-12 queue.

### 2.7 Remaining Limitations Today

1. **No frozen human-boxed uncomposited New Zealand incidental gold set exists yet:** Overseas human boxes (`ImageWeeds`) and 12-MP real roadside scenes (`Pl@ntNet Danish Roadside`) prove real-clutter localization and recall, while New Zealand multi-scale numbers still rely on observer-disjoint `SAM 2.1` cutouts until humans verify real New Zealand background frames.
2. **Sibling pampas discrimination (*Cortaderia selloana* vs. *Cortaderia jubata* vs. native *Austroderia*):** Both invasive pampas species reach `100.0%` recall at `5%` FPR as a genus, but separating *C. selloana* (`0.826` PR-AUC) from *C. jubata* (`0.739` PR-AUC) and non-flowering native *Austroderia* tussocks remains the hardest botanical boundary.
3. **Meristem peak boxes vs. full-canopy polygons:** Weakly-supervised `48x48` patch heatmaps localize the diagnostic meristem or flower cluster (`98.36%` point-in-box) rather than tracing the outer boundary of sprawling vines or shrubs.

---

## 3. Where We Can Go Next

```mermaid
flowchart TD
    P1["Phase 1 (Immediate): Freeze Human-Verified NZ Gold Sets"] --> P1A["Complete Contract #167 (annotation_completeness, observer/site IDs, CC0/CC-BY/CC-BY-NC)"]
    P1 --> P1B["Human Review of Active-Learning Batches + 300 Blind Controls -> Dataset N1 (NZ Ground) & N2 (600 DOC Sites)"]
    P1A --> P2["Phase 2 (Q1 2027): Canopy Geometry & 90-Class Flora/Phenology Expansion"]
    P1B --> P2
    P2 --> P2A["Point-Seeded SAM 2.1 Canopy Masks from Pl@ntDINO 768px Peaks (1-3 masks/image vs 13.1 in SAM3)"]
    P2 --> P2B["Expand 65 -> 90 NZ Native Classes + Phenology Tags + Genus-Level Pampas Alert Option"]
    P2A --> P3["Phase 3 (Q2 2027): Institutional Corridors & Fleet Scale"]
    P2B --> P3
    P3 --> P3A["Acquire Waka Kotahi NZTA Highway Stills (Dataset N4) & Manaaki Whenua NVS Plots (Dataset N5)"]
    P3 --> P3B["Distill v6-Ensemble to Single ONNX/Quantized Model & Screen All 442,567 Midday DOC LILA Frames"]
```

### Phase 1 — Build Human-Verified New Zealand Operational Gold Sets (Immediate Priority)

Open datasets have now taken backbone selection, patch resolution, lookalike suppression, and multi-tile calibration as far as unverified New Zealand data allows. The highest-leverage next step is human verification on real uncomposited New Zealand scenes ([`needed-datasets.md`](../needed-datasets.md#L73-L115)):

1. **Complete contract prerequisites (Issue `#167`):** Add `annotation_completeness` (so human-verified empty frames with `0` boxes are first-class negative detection samples), preserve `observer_id` and `location_group_id`, record reviewer decision history, and pass `CC0`, `CC BY`, and `CC BY-NC` attribution through Label Studio import/export.
2. **Freeze Dataset N1 (NZ Incidental Ground-Photo Gold Set, `1,500–3,000` photos):** Use our exported `v6-Ensemble` HTML triage batches to rapidly confirm `>= 400` real background weed boxes and `>= 1,000` explicit negatives across iNaturalist NZ bird, insect, reptile, and fungus photos, plus `>= 300` blind unflagged random photos to measure the true miss rate.
3. **Freeze Dataset N2 (DOC Stationary Trail-Camera Gold Set, `600` camera sites / `3,600` frames):** Annotate site-disjoint daytime LILA and Wellington (TAIAO) camera sites with plant boxes, explicit weed-free site checks, and trap-hardware boxes.

### Phase 2 — Point-Seeded Canopy Masks, 90-Class Flora Expansion, and Pampas Hierarchical Alerts

1. **Point-prompted `SAM 2.1` canopy segmentation:** Instead of running class-agnostic `SAM3` text prompts first (`13.1` noisy masks per photo), feed `Pl@ntDINO 768px`'s `98.36%`-accurate `(px, py)` peak points directly into `SAM 2.1` as positive point prompts only on flagged watchlist detections. This turns tight meristem peaks into full-plant canopy masks and high-IoU bounding boxes at minimal GPU cost.
2. **Genus-level *Cortaderia* biosecurity alert + 90-class native expansion:** Because both *Cortaderia selloana* and *Cortaderia jubata* are regulated pest plants in New Zealand, expose a combined `Cortaderia spp. (invasive pampas)` alert score alongside species-level scores, and add `25` alpine, coastal, and wetland native lookalikes (*Dracophyllum*, *Veronica*/*Hebe*, *Olearia*, *Ozothamnus*, *Carmichaelia*, and *Typha orientalis*) stratified by phenology (`flowering`, `fruiting`, `vegetative_only`, `dormant_stem`).

### Phase 3 — Institutional Corridors and Full-Archive Deployment

1. **Partner datasets (`Dataset N4` and `Dataset N5`):** Request 25 m georeferenced highway survey keyframes from Waka Kotahi NZTA's Consistent Condition Data Collection (CCDC / SCRIM+ network) for roadside corridor monitoring, and paired plot photos + botanist quadrat sheets from Manaaki Whenua's National Vegetation Survey (NVS) databank.
2. **Single-model knowledge distillation for archive-scale screening:** Distill the dual-GPU `v6-Ensemble` (`ViT-B/14` + `768px Pl@ntDINO ViT-L/16`) into a single `768x768` student checkpoint exported to `bf16` / ONNX, cutting dual-backbone compute in half so we can screen all **`442,567` midday DOC LILA frames (`1,784` camera sites)** on two RTX 5090 GPUs in under one day.

---

## 4. Reference Code, Benchmarks, and Commands

- **CLI Screening Command:**
  ```bash
  uv run main.py screen-weeds \
    --model-dir runs/nz-v6b-plantdino-768px-65cls/model \
    --siglip-weights <path-to-siglip2-so400m-safetensors> \
    --siglip-head runs/nz-v6-siglip2-verifier/head.pt \
    --input <image-folder-or-manifest.json> \
    --output runs/review_batch \
    --trailcam-bars
  ```
- **Production Modules:**
  - [`src/weedz/classification/patch_geometry.py`](../src/weedz/classification/patch_geometry.py) — Letterbox geometry, 8-connected adaptive heatmap boxes, and affine multi-tile calibration.
  - [`src/weedz/classification/patch_mil.py`](../src/weedz/classification/patch_mil.py) — `DINOv2` and `DINOv3` RoPE `PatchMilDetector` with `PrototypeResidualHead` Top-K LogSumExp MIL pooling.
  - [`src/weedz/classification/stage2_verifier.py`](../src/weedz/classification/stage2_verifier.py) — `SigLIP 2 SO400M` tight + context verifier and stationary trail-camera median consensus.
  - [`src/weedz/classification/nz_screener.py`](../src/weedz/classification/nz_screener.py) — Two-stage `CascadeScreener`, `NZ_65_CLASSES`, watermark masking, and HTML active-learning package exporter.
  - [`src/weedz/classification/screener_cli.py`](../src/weedz/classification/screener_cli.py) — `weedz screen-weeds` CLI entrypoint.
- **Committed Benchmark Receipts:**
  - [`benchmarks/gpu-open-dataset-experiments-20261225.json`](../benchmarks/gpu-open-dataset-experiments-20261225.json) (`B1–B4` and `M1–M6` baselines)
  - [`benchmarks/nz-patch-mil-v2-20261225.json`](../benchmarks/nz-patch-mil-v2-20261225.json) and [`benchmarks/nz-patch-mil-v3-cascade-20261225.json`](../benchmarks/nz-patch-mil-v3-cascade-20261225.json) (`v2–v3` cascade & `SigLIP 2`)
  - [`benchmarks/nz-15weed-v4-sweep-20261225.json`](../benchmarks/nz-15weed-v4-sweep-20261225.json) (`v4` 15-weed watchlist expansion)
  - [`benchmarks/nz-v5-multiday-architecture-20261225.json`](../benchmarks/nz-v5-multiday-architecture-20261225.json) (`v5` 45-class & `Pl@ntDINO` `512px` ablation)
  - [`benchmarks/open-datasets-v6-comprehensive-20261226.json`](../benchmarks/open-datasets-v6-comprehensive-20261226.json) (`v6` 65-class, `768px` `Pl@ntDINO`, 12-MP Danish, `ImageWeeds` human boxes, `Leafy Spurge`, `DeepWeeds`, and 416-site DOC sweep)
