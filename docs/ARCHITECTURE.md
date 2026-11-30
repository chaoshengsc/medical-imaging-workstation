# Architecture

Technical reference for the module layout, the segmentation-model reverse-engineering, and the AI-inference contract. For a feature tour see the [user manual](manual_zh.md); for the quantitative studies see the [technical report](technical_report.md).

## Module layout

The main window is a `MedicalViewer` with five UI mixins and composed services in `workstation_ui`. The 45 top-level modules declared by `pyproject.toml` remain in the packaging inventory, alongside nine modules in the UI package. There are 35 Qt-free compute modules among the top-level inventory; `constants.py` is a Qt-free data table. `help_center.py` provides a non-modal Qt help reader with nine bilingual topics, section search, reading history and isolated teaching diagrams; it does not modify image or project state. `help_topics.py` holds shared content and the pure section-search function.

```
main.py            MedicalViewer + entry point (--data load, clinical render, W/L, tools, layout, AI scheduling, i18n, keyboard nav)
—— UI layer (mixins merged into MedicalViewer) ——
ui_builder.py      UiBuilderMixin    three-column layout and all widget construction
interaction.py     InteractionMixin  Cine playback + MPR linkage / navigation
recon_lab.py       ReconLabMixin     reconstruction-lab UI scheduling (projection / BP / FBP / DFR / DMR / ART / SIRT / ASD-POCS)
compare_lab.py     CompareMixin      dual-series follow-up comparison (anatomical registration / linkage)
annotation_lab.py  AnnotationMixin   annotation, mask editing, organ quantification, save/mesh UI adapters
workstation_ui/session_state.py   Qt-free schema-1 recent-session hint validation
workstation_ui/project_save.py    composed save coordinator: worker, generation, timers, coalescing and receipt guard
workstation_ui/candidate_task.py  source-bound candidate background worker
workstation_ui/object_bundle.py   source-bound current and legacy annotation folder validation
workstation_ui/object_masks.py    source-grid fat candidates, bidirectional propagation and per-slice export
workstation_ui/renal_tracking.py  source-grid CT kidney contour tracking for reviewed annotation
workstation_ui/renal_refinement.py  CT-supported renal boundary and endpoint refinement, endpoint review
workstation_ui/renal_terminal_branch.py  native CT review of a departing renal branch on terminal slices
workstation_ui/renal_visible_section.py  in-plane recovery of narrow superior renal sections with native CT support
workstation_ui/renal_terminal_lobe.py  in-plane recovery of a separated ipsilateral lobe on already-tracked slices
workstation_ui/renal_hypodense_lobe.py  native CT review for a renal region with low seed-to-model overlap
workstation_ui/renal_prior_switch.py  native CT support for a tracked right renal region after an organ-label switch
workstation_ui/renal_terminal_texture.py  native CT texture evidence for optional source slices beyond a right renal endpoint
workstation_ui/object_tools.py    object selection, contour editing and slice review dialogs
workstation_ui/mesh_preview.py    mesh preview dialog, drag rendering and original-mesh export callback
ai_engine.py       AutoAIEngineThread  background AI inference (sliding window + signal callbacks)
graphics_view.py   MedicalGraphicsView  interactive image view + ROIGraphicsItem
—— Qt-free compute modules (unit-tested without the main window) ——
app_paths.py       portable/frozen resource, model, cache and user-data path resolution
edition.py         edition capability matrix and runtime edition resolution
help_topics.py     bilingual help content and pure section search with ranked excerpts
recon.py           reconstruction algorithms (Radon / BP / FBP / DFR / DMR / ART / SIRT / ASD-POCS)
quantify.py        organ quantification (volume mL + seven HU statistics per organ)
segmentation.py    classical fallback segmentation (lung connected-components)
mpr_geometry.py    MPR coordinate mapping + dual-series z-registration
dicom_geometry.py  classic CT HU-unit proof + separate preview affine + geometry/order/fingerprint contracts
study_data.py      decoded CT/MR source identity and independent patient-space affine; no UI mutation or AI
annotation_state.py  committed mask/object transactions, compressed voxel deltas and study-wide ordered Undo
project_store.py   single-revision ZIP/JSON/NPZ/CSV project persistence and offline source-bound restoration
series_registration.py  source-bound LPS correspondence and independent 3-D rigid registration adapter
windowing.py       raw-value display window and slider limits, excluding DICOM padding; no HU inference
followup.py        follow-up comparison metrics (HU difference map + per-slice statistics)
projection.py      slab projection (MIP / MinIP / AIP) across the three planes
mesh3d.py          organ surface reconstruction (marching cubes), shape features, numpy renderer (drives the drag-to-rotate preview), STL export
registration.py    2-D rigid registration (phase correlation + rotation search) with an NCC safety valve
model_card.py      model card: reads experiments/results/ live and renders provenance, validated scope and unmeasured limits
tumor_model_admission.py  fail-closed evidence-card gates for candidate tumor models; does not authorize model execution
vs_seg_t1_adapter.py  evidence-gated KCL VS-Seg T1 image-only RAS preprocessing and source-grid mask inversion; currently accepts identity MR rescale only and does not run inference
vs_seg_t1_worker.py  isolated CPU worker CLI, digest-bound NPY/JSON protocol, fixed Gaussian sliding-window settings, and source-bound candidate return; product execution remains closed
vs_seg_t1_supervisor.py  one-at-a-time subprocess lifecycle, explicit interpreter, cancellation/timeout/case-generation safety; process success is not mask verification or adoption; completion and slot release follow bounded group cleanup, unconfirmed cleanup fails and closes the supervisor, shutdown(wait=True) confirms completion/thread exit or raises TimeoutError
vs_seg_t1_p4_audit.py  executable P4 admission and evidence audit for KCL VS-Seg T1 weights, sealed receipts, and source-grid restore roundtrip
vs_seg_t1_research_adapter.py  research data preparation or audit CLI
p5_classification_dataset.py  research data preparation or audit CLI
p5_data_pipeline.py  research data preparation or audit CLI
p5_data_preparation_and_negative_audit.py  research data preparation or audit CLI
p5_download_and_prep_vs15.py  research data preparation or audit CLI
p5_freeze_classification_cohort.py  research data preparation or audit CLI
p5_generate_audit_and_proposal.py  research data preparation or audit CLI
p5_lesion_type_audit.py  research data preparation or audit CLI
p5_ood_and_feasibility.py  research data preparation or audit CLI
p5_prep_meningioma15.py  research data preparation or audit CLI
p5_remind_batch.py  research data preparation or audit CLI
p5_remind_geometry.py  research data preparation or audit CLI
constants.py       tool / plane constants + multi-organ palette
—— resources ——
style.qss          dark theme
models/organs.onnx segmentation model graph (external weights not committed — see below)
```

The Qt-free inventory includes research CLIs; it is broader than the modules imported by the desktop `main.py` entry point.

### Regression test layout

`tests/test_gui.py` remains the ordered unified GUI/CI entry point and owns the shared check counter. It calls `tests/compute_contracts.py` for synthetic numerical and geometry checks and `tests/repository_contracts.py` for documentation, dependency and repository checks. Each extracted check receives the same `check` callback. Either module can run as a standalone script; the repository script omits the full-Git-history README self-attestation unless `--include-history` is supplied.

### Incremental composition and remaining coupling

`ProjectSaveCoordinator` owns the bound document, two autosave timers, one save worker,
generation and coalesced pending state. Its explicit capture/write/status/saved callbacks
keep window controls out of the coordinator. Receipt document identity, snapshot revision
and destination are checked before updating saved state; a valid older revision still
leaves newer edits dirty. `AnnotationMixin` retains UI leave/open/reconnect decisions and
narrow compatibility properties for existing save-state callers. `MeshPreviewDialog`
owns rotation and rendering; its export callback receives the original mesh, not the
coarse drag mesh. Candidate admission, source geometry and Undo semantics are unchanged.

This is an incremental refactor, not full removal of the main-window shared state.
`MedicalViewer` still combines five mixins; registration, editing and restoration UI
remain in `annotation_lab.py`, and research CLIs still occupy the root inventory.
Next architectural work should isolate editing/registration coordination and then move
research entry points with explicit path/CLI compatibility. Avoid another mixin merely
to reduce line count. These structural checks do not establish faster execution or
model/clinical accuracy.

### Design: why the compute modules are Qt-free

Anything numerically testable is factored out of the Qt widgets into the compute modules listed above, so it can be exercised with synthetic data in the data-independent test subset — no display, no real DICOM, no 119 MB weights. New testable logic follows the same pattern rather than being buried in a Qt- or data-dependent path.

### Study documents, editing and persistence

`SeriesVolume` decodes Classic single-frame CT/MR into independent candidates. `StudyDocument` owns per-series source bindings, optional LPS geometry bindings, organ and lesion layers, ordinary annotations and the latest 20 committed operations. Patient-space MPR uses the source affine; missing spatial proof permits source-plane editing only when stable source identity exists. Unbound images remain read-only transient views. Original AI layers are immutable; adopting a result and subsequent working-layer edits use ordered Undo.

Creating a linked lesion reuses the reference working layer's lesion ID in another series of the same Study. Each layer retains its own mask, confidence and provenance. The normal layer-creation transaction supplies Undo and persistence; the UI requires a usable spatial correspondence and rejects duplicate links. Linking does not carry a type prediction from another series or resample a reference mask.

`project_store` captures committed state without copying every volume. Its shared arrays are read-only; the next edit copies only the affected working layer when necessary. `ProjectSaveCoordinator` in `workstation_ui.project_save` owns the timer, worker, generation and pending request. Its worker performs validation, statistics, compression and file I/O. Main-thread document revision changes trigger a 2-second idle timer with a 30-second continuous-edit ceiling. One worker and one coalesced latest request prevent queued whole-volume snapshots. Receipts must match document identity, save generation, revision and destination path before document state changes; an old revision cannot clear newer changes. Saving leaves uncommitted mouse previews intact.

One `.miwproj` ZIP atomically holds JSON metadata/history, per-series NPZ layers, compressed Undo deltas and a CSV summary for the same revision. Output defaults to `Annotation_Projects/`, with a configurable directory persisted in QSettings. Temporary writes are flushed and fsynced before replacement. Save and restore validate resource bounds and replay history against final state. Failed saves retain the previous complete file; close/study-switch waits for current changes and offers explicit failure handling. The UI reports the actual path, formats and last successful save time.

Opening first restores every saved series offline, then connects matching DICOM sources. Loading a subset never drops absent series or their history/statistics. A top Undo that needs offline sources stays in place until they are reconnected. If final annotations validate but history fails, explicit recovery creates an independent document and protected new path; it cannot overwrite the original. Legacy `Exported_Lesions` files are read-only migration inputs under the existing four cache guards. Imported masks are historical working results with unknown model provenance, never fabricated original AI versions; rejected annotation entries are reported with the retained file location. No source DICOM is bundled in the project.

Quantification reuses each label's samples for mean, population SD and percentiles, and counts labels in bounded chunks. It avoids full-volume widened label/float intermediates when refining a sparse mask. Numerical checks retain the HU, confidence-sentinel and high-label contracts.

`series_registration` distinguishes shared-FrameOfReference metadata location from image-based registration. It bounds the input grid, uses SimpleITK Euler3D/Mattes mutual information with a fixed sampling seed and an iteration/time budget, and converts the library's fixed-to-moving transform into the stored moving-to-fixed LPS direction. Overlap, finite metrics and motion checks produce a candidate, not an automatic anatomical verification. Non-collinear landmarks can validate physical errors; the product also provides three-plane current/reference/overlay review and records explicit visual acceptance separately from landmark validation.

`SeriesRegistrationWorker` returns through Qt signals, guarded by document identity, generation and input revision. Cancellation, source switching, intervening edits and close cannot attach stale results. Every accepted candidate/review result advances persistence state; adopting correspondence is a separate undoable operation requiring both endpoints. Transform versions, direction, parameters and quality evidence are part of the project manifest and are validated independently of history. Series switching maps the cursor through a validated direct correspondence; out-of-bounds points do not clamp to a target border. Reference masks use nearest-neighbor display sampling and reference objects use transformed patient-space points, with read-only amber overlays. Source arrays and annotation objects are never overwritten by these display transforms. The existing two-dimensional follow-up registration remains separate.

Synthetic 3-D and product-path gates are recorded in the [implementation plan](annotation_tumor_plan.md). Archived engineering checks cover two real single-series MRI fixtures (VS-SEG-002/003), including annotation/Undo, persistence, 3-D interaction and STL export; the 2026-10-29 maintenance logs record 76/76 annotation checks and 6/6 real-Qt/candidate tests. These are prior engineering results, not a fresh GUI run. Real CT and same-Study multi-series MRI coverage remain unconfirmed, and reliable automatic tumor segmentation and lesion-type prediction remain unfinished. See the [current handoff](AGENT_SYNC.md); these adapters do not establish clinical generality.

## Segmentation model

`models/organs.onnx` is a 45 KB **graph only**; the 119 MB weights (`organs.onnx.data`) are not committed.

### Reverse-engineered architecture

The architecture was confirmed from the ONNX tensor names and structure:

- **nnU-Net v2 `PlainConvUNet`** (3-D full resolution) — names `decoder.encoder.stages.*` + `decoder.seg_layers.*` (nnU-Net v2 deep-supervision head).
- 6-level encoder channels `[32, 64, 128, 256, 320, 320]` (`max_features = 320`, nnU-Net default); 5 downsamplings (hence inputs are padded to multiples of 2⁵ = 32).
- InstanceNorm + LeakyReLU; 25 classes (24 organs + background); exported by PyTorch 2.11 `torch.onnx`.

### Provenance — measured, not assumed

The label→organ mapping was originally undocumented (no `dataset.json`). It was **recovered by measurement**: the model was run on one ground-truth-labelled public CT (TotalSegmentator-CT-Lite, 1.5 mm isotropic) and a label-overlap confusion matrix was computed against the ground truth. This yields an **identity diagonal** — model label *k* → the *k*-th organ — which measures the label scheme to be **TotalSegmentator v2 `class_map_part_organs`** (24 organs + background). Two claims are worth keeping apart here: the *label mapping* is a measurement, and the code depends only on it; that these weights are that exact upstream release is an inference drawn from the mapping, the nnU-Net v2 layer names and the exporter string, and it is strong but not a cryptographic identification — see [Getting the weights](#getting-the-weights). Over the 21 organs present, mean **Dice ≈ 0.92** on that case. A later 20-case run puts the patient-level mean at **0.909, 95% CI [0.889, 0.927]** — the single case was mildly optimistic but within the interval. Per-organ reliability varies far more than the aggregate suggests: liver 0.982 and spleen 0.976 at one end, right upper lung lobe 0.773 and prostate 0.554 at the other. See [`experiments/seg_multi.py`](../experiments/README.md). The experiment also corrected two earlier label errors: label 5 is **liver** (not heart), and the lung lobes are `10,11` = **left** and `12,13,14` = **right**. Reproduce via [`experiments/seg_validate.py`](../experiments/README.md) — which, like every producer of the figures above, feeds the model **RAS** input. None of these numbers was measured on the product's own DICOM (**LPS**) orientation; that path is covered by the `inplane_axes` contract in the Inference contract section, not by these Dice values.

### Inference contract

- **Input** `[1, 1, D, H, W]`, each spatial dim padded to a multiple of 32; HU clipped to `[-1000, 400]` and normalised to `[0, 1]`.
- **Output** `[1, 25, D, H, W]` logits — take `argmax` over the class axis (not a threshold).
- **In-plane axes** — the model expects **RAS** (both in-plane axes positive toward patient Right and Anterior). Product volumes come from canonical DICOM (**LPS**), whose in-plane axes run the opposite way, so they are flipped as a pair before inference and the mask and confidence map flipped back afterwards. The convention is an explicit `AutoAIEngineThread(..., inplane_axes=...)` argument — `'lps'` on the product path, `'ras'` at the `experiments/` call sites that already hand it an RAS volume; any other value raises `ValueError` rather than silently swapping paired-organ labels.
- **Sliding window** along z in blocks of 32, with the **final window anchored to the volume boundary** (`[Z-DZ, Z)`) rather than zero-padded, so the last block carries real slices instead of synthetic air (after HU normalisation, zero *is* air). Must be run on the **full x-y frame** (a 256 centre-crop destroys global context and mislabels lung as background).
- Full-volume inference is CPU-only. On **the one local RIDER series this was measured on** (233 slices, 0.713 mm in-plane), it takes **≈ 37 s at ≈ 3.0 GB peak** since the spacing contract was implemented (`ai_engine.TARGET_SPACING = 1.5`); before that fix the same series took ≈ 100 s at ≈ 8.8 GB, which is the *before* side quoted in the README's evidence table. Both are single-series measurements, not a per-volume average — after resampling, cost tracks the scanned field of view rather than the acquisition spacing.

### Getting the weights

The repository ships only the graph, so without `organs.onnx.data` the model cannot load and segmentation falls back to the classical algorithm in `segmentation.py`. To obtain the weights: install [TotalSegmentator](https://github.com/wasserth/TotalSegmentator) (v2, `class_map_part_organs` task), take its nnU-Net weights, and export to ONNX external-data format with `torch.onnx`; the resulting `.data` must sit next to the `.onnx`. Upstream licensing is summarised in [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).

**What is recorded, and what is not.** [`models/CHECKSUMS.sha256`](../models/CHECKSUMS.sha256) lists SHA-256 digests for the two ONNX pairs and the six PyTorch checkpoints Studies III and IV trained; it verifies from the repository root with `shasum -a 256 -c models/CHECKSUMS.sha256`. Two limits on what that buys, both stated in the file itself: the digests were taken when the file was written, **not** when the results were produced, so they identify the current bytes rather than proving which bytes produced a past number; and they cover only the artefacts listed there. What the ONNX graph itself carries — and therefore what anyone can re-read from the committed 44 KB file — is:

| Property | `organs.onnx` | `recon_dl_v20.onnx` |
|---|---|---|
| SHA-256 (graph, committed) | `360b7b97…61809e` | `b4dd27e0…f6921c` |
| SHA-256 (`.data`, **not** committed) | `0b96b9d1…d312ce` (124,878,848 B) | `76a183ea…7a6e55` (7,733,248 B) |
| Exporter | `pytorch` 2.11.0 | `pytorch` 2.11.0 |
| ONNX IR / opset | 10 / 16 | 10 / 17 |
| Input | `input_image` `[1, 1, depth, height, width]` | `fbp` `[n, 1, h, w]` |
| Output | `output_mask` `[1, 25, …]`, spatial dims padded up to a multiple of 32 | `recon` `[n, 1, h, w]` |

Three things are **not** recorded, and no amount of re-reading the file recovers them: the exact upstream TotalSegmentator release tag or checkpoint filename the weights were taken from, the export script and its arguments, and any digest published by upstream to compare against. The export predates this repository's provenance discipline; `experiments/seg3d_data.py`, which pins a dataset commit and checksums every file it downloads, is what that discipline looks like once it existed. The practical consequence is stated plainly: a third party who exports their own weights from upstream can reasonably expect a functionally equivalent model, but **cannot verify byte-identity with the blob these numbers came from** unless they obtain that blob itself and match the digest above. The `recon_dl_v20` pair has the mirror-image problem — it was trained here, but before `train_one` pinned the PyTorch RNG, so re-training is not expected to reproduce those bytes either.

## AI inference threading

Inference runs on a background `threading.Thread`. UI updates are delivered to the main thread **exclusively via Qt signals** (`QueuedConnection`) — never `QTimer.singleShot`, which attaches to the worker thread that has no Qt event loop and would never fire. The signal carrier (`_AISignals`) is deliberately created **without a parent**: giving it a parent would let Qt delete it during teardown while the worker is still emitting, turning an occasional race into a guaranteed crash. On ONNX failure or a missing model file, the engine degrades to the classical fallback; teardown-time races are classified separately from genuine inference errors so the log stays truthful.

## Persistence

Saving a project writes annotations and the AI mask under `Exported_Lesions/`. The mask cache path (`{safe PatientID}_mask.npz`) uses the same filename-safe PatientID transformation as the rest of project persistence. Automatic restoration requires **all four** provenance checks to match: the AI in-plane **axis contract** (`axis_contract`), `SeriesInstanceUID`, mask/volume shape, and a geometry/order fingerprint. A cache written before the 2026-08-27 in-plane axis fix carries no axis contract and is refused — its mask is left/right mirrored while UID, shape and fingerprint all still match, so the other three cannot detect it. That fingerprint binds the ordered `SOPInstanceUID` sequence, IOP/IPP, projected patient-space slice positions, `PixelSpacing`, and volume shape. A same-patient follow-up series, reordered stack, or changed geometry is therefore refused rather than silently reused; legacy cache entries without the fingerprint fail closed.
