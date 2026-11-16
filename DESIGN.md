# Design Summary

## System concept

Aegis is software-only: a per-operating-room collector agent on the existing OR desktop, an interpretation engine on a hospital on-premises server, and a browser web-app UI. No dedicated terminal. The real-time path does not use a public cloud.

Positioning: a **decision-information system**, not a primary alarm and not an automation of care. The working frame is "procedures, judgment, and responsibility stay with the anesthesiologist; data collection, interpretation support, and prediction support are the product's."

## Four-layer input model

| Layer | Source | Why it matters |
|---|---|---|
| 1. Patient | Patient monitor (ECG, ST numerics, SpO₂, NIBP/ABP, EtCO₂) | The event itself and its hemodynamic context |
| 2. Machine | Ventilator / anesthesia machine | Enables automatic validity checks (e.g., whether dynamic indices are interpretable under current ventilation) |
| 3. Laboratory | ABGA and labs | The anchor layer: hard values that confirm or overturn waveform-based readings |
| 4. Brain depth | BIS/PSI as one abstract channel | Anesthetic-depth context for hemodynamic events |

Collection principle: **collect everything exported, interpret selectively.** A vendor-neutral canonical schema is used from day one; vendor protocols are adapters, and channels are optional so missing devices degrade the interpretation gracefully (with an explicit confidence downgrade).

## Anchor-update versioning

Interpretation is versioned, analogous to in-vivo adjustment of continuous hemoglobin monitors: baseline → provisional interpretation v1; each new hard datum (especially ABGA) triggers a re-interpretation v2, v3, …, and each version states what changed and why. Old versions are preserved. A guardrail applies: an irrelevant value must not flip the interpretation. This behavior is exactly what the Phase 0 counterfactual pairs test.

## Output contract

Fixed five-part structure: rhythm assessment; ranked differential, each with supporting and refuting evidence drawn from the actual inputs; what cannot be determined from the available data; confirmation checks (not treatment directives); and an explicit confidence statement. Evidence citation is scored for accuracy — citing a normal value as positive evidence is a defined major error.

## VitalDB preprocessing design (next stage)

Development uses VitalDB (6,388 cases, 196 tracks, 34 lab types; DOI 10.13026/czw8-9p62). The confirmed preprocessing design:

- **Subset**: cases with ≥1 Solar8000 ST track, ≥1 Primus (anesthesia machine) track, and ≥3 of {K⁺, ionized Ca²⁺, lactate, hematocrit} measured **inside the recording window** → **3,170 cases** (12,721 h). Anemia anchor: hematocrit primary (in-window hemoglobin is sparse: 272 cases), hemoglobin supplementary.
- **Time base**: 1-second grid resampling. Lab timestamps are seconds from recording start; the lab table mixes in ward labs from ±90 days around anesthesia start, so anchors are restricted to the recording window and tagged by phase.
- **Missing-data rules**: maximum forward-fill gaps by device family (BIS 5 s, Solar8000 10 s, Primus 30 s) — engineering defaults, not clinical standards.
- **Known data traps** (documented during design verification): duplicate ST records within the same second with differing values; NIBP tracks repeat the last displayed value, so measurement times must be derived separately; the API catalog understates ST_V5 presence — track presence must be judged from file headers.
- A 20-case pilot extraction was verified against raw files with zero mismatches (884,774 records spot-checked).

## Roadmap

- **Phase 0** — scenario-based interpretation-logic validation (complete; see `RESULTS.md`).
- **Ex vivo stage** — VitalDB anchor validation and a LightGBM baseline on patient-level splits.
- **Phase 2** — real-time pilot with a live monitor feed, starting in shadow mode (observe and score only). Requires a monitor data-export interface board, engineering configuration, and IRB approval.
