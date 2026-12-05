# Run comparison: `results-2026-12-05.json` to `results-2026-12-05-openai3.json`

- old: generator `Qwen3-Coder-30B-A3B-Instruct-GGUF`, judge `gemma-4-26B-A4B-it-ultra-uncensored-heretic-i1-GGUF`, 34 questions
- new: generator `Qwen3-Coder-30B-A3B-Instruct-GGUF`, judge `gemma-4-26B-A4B-it-ultra-uncensored-heretic-i1-GGUF`, 34 questions

| Metric | Questions | Mean difference | 95% interval | Verdict |
|---|---|---|---|---|
| hybrid_precision | 34 | 0.0 | 0.0 to 0.0 | no_detectable_change |
| hybrid_recall | 34 | -0.039 | -0.118 to 0.0 | no_detectable_change |
| naive_precision | 34 | 0.0 | 0.0 to 0.0 | no_detectable_change |
| naive_recall | 34 | 0.01 | 0.0 to 0.029 | no_detectable_change |
| faithfulness | 33 | -0.001 | -0.006 to 0.003 | no_detectable_change |
| correctness | 34 | 0.0 | 0.0 to 0.0 | no_detectable_change |

Questions that moved the most (read these answers):

- `rostova-dui-hallucination-probe` hybrid_recall: 1.0 to 0.0
- `chen-custom-equipment-cap` naive_recall: 0.667 to 1.0
- `chen-siu-checklist` hybrid_recall: 1.0 to 0.667
