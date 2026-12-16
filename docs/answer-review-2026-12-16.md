# December answer review

The [December 5 scores](../eval/results-2026-12-05.json) and [saved answers](../eval/answers-2026-12-05.json) contain 14 cases with reference coverage below 0.70, faithfulness below 0.60, or an unavailable score. All four cases with 0.50 coverage had 1.00 single-search recall. That metric alone cannot establish which passages reached generation. This review also checked the actual answer contexts.

## Changes and evidence

| Case | Observation | Change |
|---|---|---|
| Plan A comprehensive | The answer attached the roadside limit to the deductible. | Bind each value to its column and plan. The indexed row gives a $500 deductible and ACV valuation. |
| Rental upgrade | The answer omitted the period-of-repair restriction. | Return the $30 to $50 daily change together with the active-repairs condition. |
| Chen equipment | The dossier and Form 402 disagree. The prior reference used only the form. | Check that receipt lines sum to $5,900. Show the $2,400 excess over the declared $3,500 and $900 excess over the standard $5,000. Ask the adjuster to confirm the applicable endorsement. |
| Jenkins subrogation | Prose invented a $6,300 payout despite no indicator. | Use the tool's no-indicator result for triage, state that recovery and deductible reimbursement were not computed, and retain the detailed evidence. |
| Mechanical labor | The answer gave the correct $110 rate but repeated unrelated rates. Faithfulness was 0.2222. | Return just the requested labor class, year, rate and source when the served SOP agrees with the tool. |

Lookups operate on served evidence following retrieval and context limits. The existing JSON answerability gate remains in place. Unsupported phrasing or layouts continue to model synthesis. These are narrow fixes for the synthetic forms, with no guarantee for arbitrary spreadsheets. General synthesis now asks for material conditions and separates claim terms from standard terms. The effect of that prompt change needs a live run.

## Remaining review cases

| Cases | Follow-up |
|---|---|
| Jenkins repaint versus PDR | The case study groups bodywork and paint at $2,400. The dossier lists $900 for refinishing alone. Reconcile scope and itemization before scoring this as a simple numerical error. |
| Chen theft report | The report explicitly describes the converter theft. The reference only suggests possible additional theft. Keep police and inspection evidence distinct when reviewing. |
| OEM eligibility and partial deductible recovery | Check whether the question requires every reference detail. The answers included age and inception requirements, and the pro rata rule respectively. |
| Sterling shop estimate, tire betterment, Sterling coverage and Chen SIU | Each received full reference coverage. Review additional assertions individually. For audit rows, the evaluator supplies retrieved excerpts and the dossier but does not separately supply the computed section to the judge. |
| Rostova DUI | The response declined to infer a citation. Faithfulness was unscored. Retry the judge and preserve the missing value in the original run. |

## Verification

Run `./run check`. The [regressions](../tests/test_answer_reliability.py) exercise both live router entry points with stored excerpts and a stub model, including negative cases. The four source lookups were also checked against the local SQLite corpus by selecting the relevant documents directly. This does not measure retrieval quality.

For a new end-to-end measurement use `./run eval` with the December generator and separate judge per [evaluation instructions](operations/evaluation-runs.md). Compare the 33 unchanged references separately from Chen equipment. Preserve the original run and disclose the reference revision. The [completed rerun](../eval/results-2026-12-16.compare.md) also scores the new Chen answer against the original reference.
