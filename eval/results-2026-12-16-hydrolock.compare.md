# Hydrolock regression check, December 16

The server reproduced the refusal at 0.479 against a 0.5 threshold. The case study was among the seven passages. Its exclusion starts beyond the first 900 characters, at the word “excluded” at character 969. In a replay using the same seven filenames and the first indexed chunk for each, changing the limit from 900 to 1,200 raised the answerability score from 0.498 to approximately 1.000. The unsupported DUI probe stayed at zero.

The judge and refusal writer now share the available 10,800 characters across up to 12 passages, retaining source order, escaping, and the original threshold. A short passage frees space for the other passages, up to the 1,200-character parent chunk size. Twelve full-length passages still receive 900 characters each.

## Live results

Qwen3-Coder-30B generated four new answers. Gemma-4-26B judged them separately with thinking disabled. Each model ran locally at 32,768 tokens. The live hydrolock gate scored 1.000 and the unsupported DUI probe scored 0.000.

| Case | Dec 5 coverage | Dec 16 before | Dec 16 after | Faithfulness after |
|---|---:|---:|---:|---:|
| Rostova hydrolock | 0.80 | 0.43 | 1.00 | 1.00 |
| Rostova DUI citation | 1.00 | 1.00 | 1.00 | Unscored |
| Rostova SIU checklist | 1.00 | 1.00 | 1.00 | 0.70 |
| General DUI exclusion | 1.00 | 1.00 | 1.00 | 1.00 |

The hydrolock answer distinguishes the initial flood stall from the restart damage and cites the mitigation clause. Its wording about payout eligibility is stronger than the case study's classification of the initial stall as a comprehensive peril. Treat this as advisory research. The DUI refusal correctly lacks supporting evidence, so the evaluator skips faithfulness. The SIU checklist exercises the computed-tool exemption.

These four cases do not replace the full run. [Before](results-2026-12-16.json) · [New answers](answers-2026-12-16-hydrolock.json) · [New scores](results-2026-12-16-hydrolock.json)
