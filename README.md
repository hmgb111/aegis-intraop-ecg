# Aegis — Intraoperative ECG Interpretation Support

Aegis is a research project on **interpretation support for intraoperative ECG abnormalities**. It does not read the ECG in isolation: an intraoperative event is interpreted together with the patient's own baseline, the other monitor channels, ventilator / anesthesia-machine context, and arterial blood gas analysis (ABGA) results, which act as an anchor that can confirm or overturn the initial reading.

This repository is the public research mirror. It contains the evaluation test set, the scoring harness, and design summaries. Development happens in a private repository; internal review logs and working notes are not included here.

## Why this exists

Intraoperative ECG changes (ST-segment shifts, bradycardia, arrhythmias, T-wave changes) are common, and their causes range from benign artifacts to myocardial ischemia or electrolyte emergencies. Less experienced anesthesiologists often have to reconstruct the full context — baseline ECG, hemodynamics, ventilation, surgical events, lab values — under time pressure. Aegis explores whether a system that pre-loads that context and pushes an explained, uncertainty-aware interpretation can support that judgment. The physician always makes the clinical decision; the system provides interpretation and information, never treatment directives.

## Design principles

1. **Compare against the patient's own baseline**, not only absolute thresholds.
2. **ABGA as an anchor.** A peaked T wave with K⁺ 6.2 mmol/L and the same waveform with K⁺ 4.0 mmol/L must not receive the same interpretation. Each new hard datum triggers a versioned re-interpretation that states what changed and why.
3. **No black box.** Output follows a fixed structure: rhythm assessment, ranked differential with supporting/refuting evidence, what cannot be determined, and confirmation checks.
4. **Uncertainty is stated, not hidden.** The evaluation rubric explicitly penalizes unjustified certainty and treatment directives.

## What's here

| Path | Contents |
|---|---|
| `scenarios/` | The Phase 0 test set: 28 synthetic, clinician-confirmed scenarios (YAML), including 8 counterfactual pairs |
| `SCENARIOS.md` | Test-set design: pair structure, scoring rubric, pass criteria |
| `eval/` | Input generation (`make_inputs.py`), examinee prompt (`prompt.md`), automated scorer (`score.py`), concept aliases, a Claude runner |
| `RESULTS.md` | Phase 0 main-run results (Gemini 3.1 Pro, 3 runs) and a follow-up prompt experiment |
| `DESIGN.md` | System concept: four-layer inputs, anchor-update versioning, and the VitalDB preprocessing design |

## Phase 0 in one paragraph

Phase 0 asked whether a large language model's intraoperative ECG interpretation behaves correctly when ABGA data are present, absent, or revealed sequentially. Using counterfactual pairs — identical cases differing in a single lab value (e.g., K⁺ 4.0 vs 6.8 mmol/L) — the evaluation found that case-wise top-1 accuracy (82–86%) overstated reliability: pair-consistency and safety-rule criteria failed intermittently even when accuracy looked acceptable. ABGA-present conditions outscored ABGA-absent conditions on pair consistency in every run, supporting the anchor hypothesis. Full numbers are in `RESULTS.md`. A methods paper based on this evaluation is in preparation.

## Data

- All scenarios are **synthetic**. No patient data are used anywhere in this repository.
- The development dataset for the next stage is [VitalDB](https://vitaldb.net) (Lee HC et al., *Sci Data* 2022;9:279, DOI 10.1038/s41597-022-01411-5), a public, de-identified intraoperative dataset. The preprocessing design (subset of 3,170 cases with in-window ABGA anchors) is summarized in `DESIGN.md`.

## Citation

If you use the scenario test set or the scoring harness, please cite this repository and the forthcoming methods paper (reference to be added on publication).

## License

- Code (`eval/`): MIT License (see `LICENSE`).
- Scenario test set (`scenarios/`): CC BY 4.0 — attribution required.
