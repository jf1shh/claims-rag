# Fast local feedback

Run these from the repository root. Windows users can use the batch files or pass the same arguments to `run.ps1`. These tools use the existing virtual environment. They never change code, labels, model weights, or test thresholds.

| Task | Linux or macOS | Windows cmd |
|---|---|---|
| See the next test selection | `./run focus --plan` | `focus.bat --plan` |
| Test edits offline | `./run focus` | `focus.bat` |
| Refresh timings for all tests | `./run focus --all` | `focus.bat --all` |
| Find recurring weak questions | `./run progress` | `progress.bat` |
| Reuse identical local judgments | `./run score eval/answers-2026-12-16-hydrolock.json` | `score.bat eval\answers-2026-12-16-hydrolock.json` |
| Verify before merging | `./run check` | `run.bat check` |

## Test selection

The first run lints and runs all test files offline. Subsequent runs compare content hashes against the last successful snapshot. Python edits select test files through imports, file naming and local failure history. Unmapped changes, deleted files and shared configuration changes trigger a full selection. If nothing changed, the runner reports that no tests ran. Use `--all` after dependency, environment, service, data or other changes outside the tracked snapshot.

The order prioritizes outstanding failures, then historical failure rate, then faster files. Timings use a moving average. After a failure with five or fewer changed files, each edit gains a link to the failing test files for future runs. Links only add tests. The first five failures stop the run. Dynamic imports, external fixtures and environment changes can escape detection. Always use `./run check` for authoritative verification, including the foundation gates and retrieval parity.

## Benchmark feedback

`./run progress --limit 5` pairs dated answer and result files by suffix and generation time. It limits comparisons to the most recent independent model pair and the same question, claim and reference. The display uses the latest observation per question, so a focused rerun can resolve an old failure without replacing the full benchmark. It ranks recurring low scores by count and severity. A missing faithfulness score stays unscored. Review the answers before making changes. The suggested IDs launch a fresh evaluation only when explicitly run.

`./run score ANSWERS --ids rostova-hydrolock-coverage` expects a separate judge already loaded in local Lemonade. It reuses saved answers, disables judge thinking, and checkpoints each completed judgment. It fingerprints the complete row, generator and judge IDs, Python and library versions, scorer code and a revision label. It retries incomplete judgments. A refusal with no evidence has no faithfulness score. Use `--revision new-build` after changing model weights or server settings under the same model ID. Use `--fresh` to rejudge every selected answer. This cannot measure newly changed generation or retrieval code. Use [the full evaluation](evaluation-runs.md) with newly generated answers to measure such changes.

The ignored `.cache/feedback/` directory holds local test history, score files keyed by hash, and a replaceable development report with question text, filenames and reused IDs. Use synthetic evaluations only. To reset learning, move that directory aside. Published evaluation files and the standard check command are independent of this cache.
