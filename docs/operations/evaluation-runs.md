# Evaluation runs

How to run the golden-set evaluation so that its numbers can be trusted and compared: a judge that is not the model being judged, an interval on every average, and a way to tell a real change from noise. Added 2026-12-04.

Everything here runs on your machine against the **synthetic** corpus. Nothing in this repository's CI runs a language model.

## What was wrong before

- **The model graded itself.** `eval/run_eval.py` used whatever model the local server had loaded both to write the answers and to judge them. Every faithfulness and correctness number recorded up to 2026-10-25 is self-graded.
- **An average came with no error bar.** Two runs of the same, unchanged system on 2026-10-25 scored 0.846 and 0.779 on correctness. Without an interval, a reader cannot tell whether a later 0.80 is a regression.
- **Answers and scores were made in one pass**, so the same answers could never be judged twice, and a larger judge would have had to fit in memory next to the generator.

## One command

```bash
./run eval                                      # Windows: .\run.ps1 eval  or  run.bat eval
./run eval --compare eval/results-BEFORE.json   # then is the change real?
./run eval --judge-only eval/answers-DATE.json  # judge an existing answers file again
```

It checks that Lemonade has a model loaded, that the judge is configured, and that the app answers
on port 8000 (it starts the app for stage 1 and stops it afterwards if it was not running). Then it
runs both stages below with `--require-separate-judge`, writes `eval/answers-DATE.json` and
`eval/results-DATE.json` (never overwriting an earlier run), prints the scores with their intervals,
and exits 1 when a metric got no score at all, which is what a wrong key or URL looks like.

On Windows the wrappers set `PYTHONUTF8=1`, because the scripts print characters that the default
cp1252 console encoding cannot write. Set it yourself (`$env:PYTHONUTF8 = "1"`) before running a
script directly, such as `scripts\seed_demo.py`, or it can stop with a `UnicodeEncodeError`.
Windows' default execution policy refuses unsigned scripts. If `.\run.ps1` is refused, use
`run.bat eval`, or `powershell -ExecutionPolicy Bypass -File .\run.ps1 eval`.

Judge settings go in `.eval.env` at the repository root (copy `.eval.env.example`; the file is
gitignored because it holds the key). Plain `KEY=VALUE` lines, so the same file works from fish,
bash and PowerShell; a value already set in the environment wins. With `EVAL_JUDGE_BASE_URL` set,
the run needs no attention. Without it the judge is the local server, and the command pauses
between the stages for you to load the judge model, then refuses if the generator is still loaded.

## The two stages

```bash
# Stage 1: answers. Needs the app (port 8000) and the generator model. No judge.
.venv/bin/python eval/run_eval.py --stage answers --answers eval/answers-2026-12-05.json

# Swap the model the local server has loaded for the judge model.

# Stage 2: judge. Needs only the judge. The app can be stopped.
.venv/bin/python eval/run_eval.py --stage judge --answers eval/answers-2026-12-05.json \
    --out eval/results-2026-12-05.json --require-separate-judge
```

The answers file holds each question, the passages retrieved in both modes, the answer, and what the model was shown. It is the frozen input: judge it again with another model, or several times, and any difference in the scores comes from the judge and from nothing else.

`--stage all` (the default) does both in one go, as the script always did. With no judge settings it is still a self-graded run, and the results file now says so.

`--require-separate-judge` refuses to score when the judge is the model that wrote the answers. Use it for any number you intend to report.

## Naming the judge

| Setting | Meaning |
|---|---|
| `EVAL_JUDGE_MODEL` | The judge's model id. In `--stage judge` on the local server it defaults to **the model loaded now**, so swapping the model is enough. Otherwise it defaults to the generator's model |
| `EVAL_JUDGE_BASE_URL` | An OpenAI-compatible endpoint for the judge, if it is not the local server (a second machine, for example). It must accept `response_format: json_schema` |
| `EVAL_JUDGE_API_KEY` | Its key. Read from the environment, never written to a file or printed |
| `EVAL_JUDGE_REPEATS` | Judge every answer this many times (1 to 10). Records the mean, each score, and the spread |
| `EVAL_JUDGE_ALLOW_REMOTE=synthetic-corpus-only` | Required when the judge is not on this machine |

**A judge that is not on this machine is sent the questions, the retrieved passages and the answers.** That is acceptable for the synthetic corpus and never for real claim documents, which is why the script refuses until you say which one it is. A key is only sent over `https`.

**A judge that reasons before it answers needs its reasoning turned off.** On 2026-12-05 `gemma-4-26B-A4B-it` on Lemonade spent its 4096-token budget thinking and nearly every judging failed with "The output is incomplete due to a max_tokens length limit" (every score `null`). Sending `chat_template_kwargs: {"enable_thinking": false}` with each request fixed it; `eval/ragas_lm_studio.py` does not send it yet. Qwen3-Coder does not think and needs nothing.

What makes a good judge: a different model from the generator, and a stronger one if you have it. A judge from the same model family shares its blind spots; say so when you report the number. Only a local OpenAI-compatible judge has been exercised by this repository's tests, and only with a fake in place of the model: the first real run with a second model is yours.

## What the results file records

`summary` keeps every field it had (`model` is still the generator), and adds:

- `generator_model`, `judge_model`, `judge_host`, `judge_local`, `judge_is_generator`, `judge_repeats`;
- for each metric, `<metric>_ci95`: a 95% bootstrap interval on the average (the questions are resampled 2,000 times with a fixed seed, so a file always gives the same interval);
- with repeats, `judge_spread`: the average spread between repeated judgings of one answer. This is the judge's own noise, measured;
- `source_in_top_rate` and, for the hard group, `avoid_ranked_first`: decided by filenames alone, so no judge can move them;
- `answers_created_utc` and `judged_utc`.

Each row gains `group`, and with repeats `<metric>_runs` and `<metric>_spread`. A judging that fails is `null` and is left out of the averages, never counted as zero; `metric_samples` says how many failed.

**Reading an interval.** It reflects which questions are in the set: with 34 questions it is wide. It does not cover the judge's noise on one answer (use repeats for that), and it says nothing about questions the set does not ask.

## Is a change real?

```bash
.venv/bin/python eval/compare_runs.py eval/results-BEFORE.json eval/results-AFTER.json --md comparison.md
```

For each metric it takes the questions scored in both runs, averages `after - before`, and puts a 95% interval on that difference. A metric is called `higher` or `lower` only when the whole interval is on one side of zero; otherwise `no_detectable_change`. It lists the questions that moved by 0.2 or more: read those answers. Exit code 1 means a metric is lower, 2 means the runs cannot be compared (a different judge; `--allow-judge-change` overrides).

On the two recorded 2026-10-25 runs of one unchanged system it reports a correctness difference of -0.067 with an interval of -0.155 to 0.007: no detectable change. That is the resolution of today's set. **With 34 questions and one judging per answer, a difference under about 0.08 cannot be told from noise.** More questions, a steadier judge and repeats are what narrow it.

Use it for a dependency bump (a new `openai` or `pypdf` major version), a prompt change, or a model change:

1. On `main`: stage 1, then stage 2. Keep both files.
2. On the branch: stage 1 and stage 2 again, with the same judge.
3. `compare_runs.py` on the two results files.

`eval/drift_monitor.py` is the other check: a run against the accepted baseline with fixed tolerances ([drift-monitoring.md](drift-monitoring.md)). It now treats a different judge as a model change, so a run with a new judge needs a new baseline (`--accept --note`), not a comparison with the self-graded one.

## The hard group

`--group hard` runs the 19 questions in `eval/golden_hard_queries.py` (near-miss documents, two-source questions, paraphrases) through the same two stages; `--group all` runs both sets; `--ids a,b,c` runs a few questions.

The hard group needs the app to serve a store that also holds the 11 documents in `eval/hard_corpus/`. Do not upload them to your main store: superseded editions would then compete in every original golden question, and the original set stops being comparable with its history. `scripts/probe_retrieval.py` builds such a store in a temporary copy for its retrieval-only check; a builder that leaves a scratch store for the app to serve is not written yet. Until it is, `--group hard` is wired and tested with fakes, and the hard group's answers have never been judged.

## The retrieval probe, with the superseded editions retired

No language model, about a minute, deterministic:

```bash
.venv/bin/python scripts/probe_retrieval.py --retire-superseded --out eval/probe-2026-12-05.json
```

It probes the original set, then the hard group with its near-miss documents, then the hard group again after giving the three superseded 2025 editions the end date their own text states ([document-currency.md](../governance/document-currency.md)). In the third block `retired_edition_retrieved` must be 0: a retired edition never comes back, at any rank. Compare `distractor_outranks` and `near_miss_retrieved` between the second and third blocks to see what retiring them changes. On 2026-11-20, before currency existed, three hard rows put a near-miss first.

This has been run only with a stand-in embedder in the test suite, which proves the filter and says nothing about ranking. The first run with the real embedding model is yours.

## Time

On 2026-12-05 the separate-judge run took about 7 minutes for stage 1 and 19 minutes for stage 2 (Gemma judge, thinking off) on the desktop. A full self-graded run of 34 questions took about 58 minutes on the reference machine (2026-10-25), most of it judging. `EVAL_JUDGE_REPEATS=3` roughly triples the judge stage. Stage 1 alone is the short part.

## What this does not fix

- One run with a separate judge exists (2026-12-05: Qwen3-Coder-30B answers, Gemma-4-26B judge, `eval/results-2026-12-05.json`). It is the baseline; the October results stay labelled as self-graded. Both models are still local and of similar size, and each answer was judged once.
- The reference answers are still written by the repository's author, on synthetic documents, and checked by no second person ([expert-review-protocol.md](../governance/expert-review-protocol.md) is the route to that).
- A stronger judge reduces noise; it does not make faithfulness a measure of correctness.
