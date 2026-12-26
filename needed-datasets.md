# Needed Datasets for Incidental Weed Detection

## 1. Purpose

This document identifies the datasets that Weedz needs to train, calibrate, and validate incidental invasive-plant detectors.

Weedz finds invasive plants in the background of photographs that people or trail cameras took for other reasons. To measure real operational performance, a dataset must record:

- which target weed species is present in the photograph;
- where the weed is in the frame (a bounding box or pixel mask);
- when a human reviewer checked the photograph and found no target weed (an explicit negative);
- which native lookalike species are present in the frame.

Today, no public New Zealand dataset contains all four records.

---

## 2. Pathway Comparison: New Zealand Only vs External Regions

We evaluated two development pathways for a multi-day GPU training budget:

- **Pathway 1 (New Zealand focus):** Keep the product taxonomy focused on New Zealand conservation weeds and native lookalikes. Expand New Zealand training data and build the missing New Zealand human-verified test sets.
- **Pathway 2 (External-region pivot):** Re-target the product pipeline to an overseas region (such as Denmark, Queensland, or North America) that already has large labelled weed datasets.

### Decision

**Do not switch the product target to an overseas region.** Use a **hybrid engineering strategy**: keep the deployment taxonomy in New Zealand (Pathway 1), and use overseas cluttered datasets strictly as an uncomposited engineering benchmark and pretraining source.

| Criterion | Pathway 1: New Zealand Focus | Pathway 2: Overseas Product Pivot | Hybrid Verdict |
| --- | --- | --- | --- |
| Solves the DOC and council biosecurity problem | Yes. Targets NZ watchlist species directly. | No. Overseas models do not detect most NZ forest vines and shrubs. | Keep NZ as the product target. |
| False-alarm realism | High. False alarms depend on local native flora (for example, NZ *Blechnum* ferns, *Austroderia*, *Kunzea*, and native *Clematis*). | Low for NZ. Danish grasses and Australian crop rows do not test NZ forest understory errors. | Train and calibrate against NZ native flora. |
| Uncomposited real-clutter evaluation today | Missing. Current NZ incidental metrics rely on alpha-composited cutouts until humans label real NZ frames. | Strong. Pl@ntNet Danish Roadside has 14,838 real 12-MP cluttered scenes with three NZ watchlist taxa (*Cytisus scoparius*, *Lupinus polyphyllus*, *Reynoutria*). | Use Danish Roadside and box datasets now to test real clutter transfer without synthetic cutouts. |

---

## 3. Open Labelled Datasets Available Now (and `v6` Empirical Benchmarks)

Use these open datasets now for backbone adaptation, multi-scale localization tests, and real-clutter transfer benchmarks. Do not merge overseas images into a New Zealand operational accuracy claim.

> **Important domain-mixing rule (proven in `v6`):** Never add negative-only images from a foreign camera sensor (such as Danish roof-mounted cameras or Australian rangeland cameras) to a New Zealand training set without positive weed examples from that same camera sensor. In our controlled `v6a` ablation, foreign negative-only images caused a camera-signature shortcut that reduced zero-shot 12-MP *Cytisus scoparius* PR-AUC from `0.9011` to `0.4730`. Keep training domains camera-balanced, and solve multi-tile false alarms with affine `(shift, temperature)` calibration on `3x3` validation grids instead.

| Dataset | Size and Labels | Licence | Access URL | Role and Verified `v6` Result in Weedz |
| --- | --- | --- | --- | --- |
| **Pl@ntNet Danish Roadside** | 14,838 oblique roadside photos (`4024x3036`): 14,602 single-label scenes (6 invasive taxa + 6,467 `no_species` negatives) and 206 multi-label scenes | CC BY 4.0 | https://zenodo.org/records/14013930 and https://lab.plantnet.org/DanishRoadsData/ | Uncomposited 12-MP clutter benchmark (`n = 341` spatially disjoint scenes). Zero-shot `v6-Ensemble (4x4)` reached `0.9359` *Cytisus* PR-AUC, `79.69%` Rec@1%FPR (`82.81%` on `v6b`), and cut pure-negative `p >= 0.50` false alarms `65x` (`98.0% -> 1.5%`). |
| **iNaturalist Open Data + Wikimedia Hardware (NZ 65-class corpus)** | 14,475 observer-disjoint NZ plant, lichen, bird, fungus, and CC0/CC-BY predator-trap hardware photos + 7,642 SAM 2.1 masks across 65 botanical classes | CC0, CC BY, CC BY-NC (per photo) | https://github.com/inaturalist/inaturalist-open-data | Primary NZ training and held-out test set (`n = 2,611` test). `v6-Ensemble` reached `0.9558` macro 15-weed PR-AUC, `97.99%` Rec@1%FPR, `0.00%` unseen fern FPR, `0.43%` understory-15 FPR, `1.01%` lookalike-20 FPR, and `0.00%` hardware FPR. |
| **ImageWeeds (`Project-AgML`)** | 3,208 real field and greenhouse photos with 6,932 human bounding boxes across 4 weed species (`1,026` held-out test boxes) | CC BY 4.0 | https://huggingface.co/datasets/Project-AgML/ImageWeeds_weed_detection | Weakly-supervised human-box localization test (`0` boxes in training). `Pl@ntDINO ViT-L/16 (768x768, 48x48)` achieved `0.9973` macro mAP, `0.9542` macro F1, and `98.36%` point-in-human-box accuracy (`PlantCLEF ViT-B/14` shortcutted on soil at `31.29%`). |
| **DeepWeeds** | 17,509 ground-level field photos from Queensland (8 rangeland weeds + 9,106 negative clutter scenes) | CC BY 4.0 | https://github.com/AlexOlsen/DeepWeeds | Rangeland clutter rejection test (`n = 2,699` burst-disjoint test). Frozen `PlantCLEF + Pl@ntDINO` dual probe reached `98.15%` 9-class accuracy, `0.9941` 8-weed macro PR-AUC, and `0.9993` negative-rejection PR-AUC (vs `19.08%` zero-shot BioCLIP 2). |
| **Leafy Spurge** | 900 surveyed `39x39` drone crops paired with all 900 `1024x1024` drone context GeoTIFFs from Montana (`700/100/100` spatial split) | CC BY 4.0 | https://huggingface.co/datasets/mpg-ranch/leafy_spurge | Official repository point-classification test. Multi-scale `Pl@ntDINO ViT-L/16` (`39x39` crop + `192x192` + `512x512` context) raised test accuracy from `67.0%` to `85.0%` (`+18.0` pts) and AP from `0.8572` to `0.9288`. |
| **PlantCLEF 2024 / 2025 / 2026 & Pl@ntDINO** | 1.4M single-plant training photos (7,806 species) plus `DINOv2 ViT-B/14` and `DINOv3 ViT-L/16-290M` (`Pl@ntDINO`) weights | CC BY 4.0 (organiser archives; per-image licences) | https://www.imageclef.org/PlantCLEF2026 and https://zenodo.org/records/10848263 | Complementary botanical foundation backbones. Raising `Pl@ntDINO` resolution to `768x768` (`48x48` patches) raised small (`2-6%`) weed Rec@5%FPR from `46.7%` to `76.7%` and tiny (`<2%`) weed Rec@5%FPR from `16.7%` to `41.7%` (`100.0%` pointing accuracy). |
| **MAVSD** | 15.3 GB multi-angle UAV RGB imagery with pixel masks for 13 classes including invasive *Solidago* | CC BY 4.0 | https://doi.org/10.6084/m9.figshare.28428707.v1 | View-angle invariance and dense segmentation head tests for aerial surveys. |
| **Weed-AI (WeedCOCO)** | Multi-dataset Australian agricultural weed repository with boxes and polygons | Per-upload CC licences | https://github.com/Weed-AI/Weed-AI | Schema reference for box and mask provenance; crop-row domain differs from NZ conservation habitats. |

---

## 4. Open Unlabelled New Zealand Discovery Archives

These collections contain real New Zealand ground-level vegetation, but they have no plant labels. They require human annotation before they can measure precision or recall.

| Archive | Scale | Licence | Access URL | Current Gap |
| --- | --- | --- | --- | --- |
| **DOC / LILA NZ Trail Cameras** | 2,453,840 public frames across 3,113 camera sites (442,567 midday frames across 1,784 sites) | CDLA-Permissive | https://lila.science/datasets/nz-trailcams | Labels cover animals only. Camera coordinates are omitted from the public release (DOC offers 10 km rounded points on request). |
| **Wellington Camera Traps (TAIAO)** | 270,450 frames across 187 fixed sites (~185 GB) | CDLA-Permissive | https://datasets.cms.waikato.ac.nz/taiao/wellington_camera_traps/ | Labels cover animals and empty triggers only. Check site overlap with LILA before combined use. |
| **Mapillary / KartaView NZ** | Geotagged street-level roadside sequences | CC BY-SA (check platform terms) | https://www.mapillary.com/app/ and https://kartaview.org/doc | Unlabelled for plants. Share-alike and platform terms require legal review before redistributing derived datasets. |
| **LINZ Aerial Imagery** | 5–30 cm RGB (and selected NIR) orthophotos covering 95% of NZ on `s3://nz-imagery` | CC BY 4.0 | https://registry.opendata.aws/nz-imagery/ | Top-down canopy view only. Cannot identify understory seedlings or climbing vines under canopy. |

---

## 5. Missing New Zealand Datasets to Build or Acquire

To validate Weedz for operational biosecurity deployment, create or request the five datasets below.

### Dataset N1: NZ Incidental Ground-Photo Detection Gold Set (Priority 1)

- **Purpose:** Measure true precision, recall, and reviewer discoveries per hour on real uncomposited New Zealand photographs.
- **Target size:** 1,500 to 3,000 licensed photographs (CC0, CC BY, CC BY-NC) whose primary subject is a bird, insect, reptile, fungus, or landscape.
- **Stratification:**
  - At least 400 confirmed positive background instances across the 15 NZ priority watchlist weeds.
  - At least 1,000 human-verified explicit negatives (no watchlist weed anywhere in the frame).
  - At least 300 blind random-sample frames that no model flagged, to measure the true miss rate.
  - Three object-size tiers: tiny (`<2%` image area), small (`2%–8%`), and medium (`>8%`).
  - Phenology tags: `flowering`, `fruiting`, `vegetative_only`, and `dormant_stem`.
- **Required annotations:** Tight bounding box `[x_min, y_min, x_max, y_max]`, species binomial, reviewer ID, review timestamp, review state (`confirmed`, `rejected`, `unsure`), and frame completeness (`all_watchlist_targets_marked = true`).

### Dataset N2: DOC Stationary Trail-Camera Understory Gold Set (Priority 1)

- **Purpose:** Calibrate false-alarm rates and multi-frame temporal consensus on New Zealand forest-floor and scrub trail cameras.
- **Target size:** 600 independent camera sites, with 6 daytime frames per site across seasons (3,600 frames total).
- **Required annotations:**
  - Site-level and frame-level bounding boxes for watchlist weeds.
  - Explicit negative verification for weed-free sites.
  - Hardware-negative boxes for predator-monitoring equipment (`wire_mesh_bait_cage`, `wooden_trap_box`, `plastic_lure_tag`, and `camera_watermark_logo`). In `v6`, adding 108 CC0/CC-BY hardware negatives to Stage-1 and Stage-2 `SigLIP 2` (`0.9961` non-plant ROC-AUC, `100.0%` unseen hardware veto rate at `0.80`) plus bottom-left and bottom-right corner logo masking removed wire-mesh bait cages (`LC2`, `LC3`, `EBR`) and wooden trap boxes (`PS1`, `PS2`) from the 416-site DOC top-12 findings.
  - Optical-condition tags (`motion_blur`, `infrared_day`, `dew_or_rain`, `harsh_dappled_sun`).
- **Partition rule:** Hold out entire camera sites (`location_id`) and projects so no site appears in more than one split.

### Dataset N3: NZ Native Flora Hard-Negative Corpus (Priority 1 — Expanded to 50 Non-Watchlist Taxa in `v6`)

- **Purpose:** Stop false alarms on native New Zealand plants that share leaf texture or growth habit with watchlist weeds.
- **Key confusion pairs verified in `v5` and `v6` (65-class taxonomy):**
  - *Asparagus scandens* vs native ground and epiphytic ferns (*Blechnum novae-zelandiae*, *Blechnum discolor*, *Asplenium bulbiferum*, *Asplenium flaccidum*, *Polystichum vestitum*, *Microsorum pustulatum*, *Dicksonia squarrosa*). Expanding to 65 classes in `v6` reduced unseen native-fern false alarms at `p >= 0.50` from `34.92%` (`v4`) to `0.00%` (`0/252`).
  - *Berberis darwinii* vs native southern beech saplings and small-leaved shrubs (*Fuscospora cliffortioides*, *Fuscospora fusca*, *Lophozonia menziesii*, *Myrsine divaricata*, *Coprosma*).
  - *Ulex europaeus* / *Pinus contorta* vs native podocarps and divaricating shrubs (*Podocarpus totara*, *Podocarpus nivalis*, *Dacrydium cupressinum*, *Coprosma propinqua*, *Discaria toumatou*, *Dracophyllum*).
  - *Cortaderia* vs native tussocks, sedges, rushes, and epiphytes (*Austroderia*, *Chionochloa*, *Carex secta*, *Juncus*, *Gahnia*, *Microlaena avenacea*, *Astelia*).
  - *Clematis vitalba* / *Lonicera japonica* / *Araujia sericifera* vs native vines and broadleaf shrubs (*Clematis paniculata*, *Parsonsia heterophylla*, *Ripogonum scandens*, *Muehlenbeckia australis*, *Griselinia littoralis*, *Hedycarya arborea*, *Pittosporum tenuifolium*).
  - *Hedychium gardnerianum* / *Tradescantia fluminensis* / *Lupinus polyphyllus* vs broadleaf and palmate understory (*Macropiper excelsum*, *Melicytus ramiflorus*, *Elatostema rugosum*, *Pseudopanax arboreus*, *Schefflera digitata*, *Aristotelia serrata*, *Fuchsia excorticata*). Across all unseen `v5` understory-15 and `v6` lookalike-20 test photos, `v6-Ensemble` reduced `p >= 0.50` false alarms `158x` (`68.23% -> 0.43%`) and `68x` (`68.75% -> 1.01%`).
- **Next expansion target:** Add 200 to 500 observer-disjoint Research-Grade NZ iNaturalist photographs for remaining alpine, coastal, and wetland native lookalikes (*Dracophyllum*, *Hebe*/*Veronica*, *Olearia*, *Ozothamnus*, *Carmichaelia*, and *Typha orientalis*).

### Dataset N4: Institutional NZ Roadside Corridor Imagery (Priority 2 — Partner Request / OIA)

- **Source to request:** Waka Kotahi NZTA Consistent Condition Data Collection (CCDC) and SCRIM+ forward-facing highway survey video (23,000 lane-km, publicly funded through the National Land Transport Fund).
- **Action needed:** Request open-data release or research access to georeferenced keyframe stills at 25 m intervals along priority state highways (for example, SH6, SH60, SH73, and SH1 Central Plateau).
- **Required annotations:** Human-boxed roadside weeds (*Ulex europaeus*, *Cytisus scoparius*, *Cortaderia*, *Clematis vitalba*, *Lupinus polyphyllus*, *Pinus contorta*) plus 100 m GPS buffer splits.

### Dataset N5: Manaaki Whenua NVS Paired Plot Photographs (Priority 3 — Partner Request)

- **Source to request:** National Vegetation Survey (NVS) databank plot photographs paired with botanical species-list quadrat sheets.
- **Purpose:** Test multi-species presence recall in dense native forest plots where a botanist recorded every vascular plant present on the ground.

---

## 6. Schema Requirements Before Freezing a Gold Release

Before publishing Dataset N1 or Dataset N2 through `src/weedz/contract.py` and `src/weedz/release.py`, complete the contract extensions tracked in issue `#167`:

1. Add `annotation_completeness` so explicit negative frames (`0` boxes after full human check) are valid detection samples.
2. Preserve `location_group_id` and `observer_id` on every sample to enforce spatial and observer holdouts automatically.
3. Export full reviewer decision history (`reviewer_id`, `timestamp`, `decision`, `model_suggestion_source`) alongside frozen annotations.
4. Admit `CC0`, `CC BY`, and `CC BY-NC` licences end-to-end through Label Studio export and import while keeping per-image attribution intact.
