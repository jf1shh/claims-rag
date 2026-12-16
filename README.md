# ClaimsRAG

[![tests](https://github.com/jf1shh/claims-rag/actions/workflows/tests.yml/badge.svg)](https://github.com/jf1shh/claims-rag/actions/workflows/tests.yml)
[![license: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![release](https://img.shields.io/github/v/release/jf1shh/claims-rag)](https://github.com/jf1shh/claims-rag/releases/latest)

**A local research assistant for auto claims adjusters.** ClaimsRAG searches the claim file and policy documents, cites the evidence, and uses tested calculations for supported audits. The adjuster makes the decision. All examples and benchmark documents are synthetic.

Built by **Jared Fisher**: 17 years at Liberty Mutual, including 11 as senior appraiser, now building evaluated claims AI with AI coding agents and open to AI product, solutions and implementation roles in insurance and claims. Jared set the requirements, directed the build and checked the results; the claims judgment in the test cases is his.

![ClaimsRAG comparing a synthetic equipment receipt with the declared endorsement and standard form](assets/v2.2-equipment.png)

**Which equipment limit applies?** The receipt totals $5,900. The claim lists $3,500 and the standard form lists $5,000. ClaimsRAG calculates the difference under each limit and asks the adjuster to confirm the endorsement. [Open the full screenshot](assets/v2.2-equipment.png).

## Demo video

[![ClaimsRAG demo video: the SIU checklist on a flagged claim, with the answer refusing to invent a reason](assets/demo-video-thumb.png)](assets/claimsrag-demo-2026-10-21.mp4)

[Watch the 98-second demo (MP4, 2 MB)](assets/claimsrag-demo-2026-10-21.mp4). It runs in the app's labelled Simulation Mode on synthetic claims only: a supplement review, subrogation triage, an SIU indicator checklist, the refusal to invent a reason for an SIU flag, and the results table. GitHub opens the file on a view and download page, so click through to play it.

**Jump to:** [For a hiring manager](#for-a-hiring-manager) · [Claims workflows](#claims-workflows) · [What it does for an adjuster](#what-it-does-for-an-adjuster) · [Results](#results) · [What testing found](#what-testing-found) · [Try it locally](#try-it-locally) · [How it works](#how-it-works) · [Known limitations](#known-limitations)

## For a hiring manager

What this project shows, in the order a claims-AI team tends to ask:

- **Claims domain knowledge drives the design.** The test questions cover what adjusters and appraisers actually decide: labor rate caps, OEM versus aftermarket parts, total-loss thresholds, deductibles and endorsements, stacked exclusions, SIU red flags.
- **Claims tools calculate supported audits.** Labor caps, OEM parts eligibility, total loss and net settlement use small, tested functions. The calculation tables show the inputs and their sources.
- **Quality is measured, with dates.** A 34-question golden set covering fourteen claims topics is scored on retrieval, groundedness and correctness. A separate adversarial suite attacks the system with poisoned and conflicting documents. Every number below has a run date and a judge model.
- **The assistant can withhold an answer.** The system checks for missing evidence, unsupported claim outcomes and unexpected contact details. The [evaluation](#results) records where these checks still miss.
- **It stays on the machine.** Search, reranking, generation and evaluation all run locally by default. No claim content goes to a cloud API unless someone configures one.
- **It is built like software a team would run:** sign-in on every API route, role and claim-level permissions (adjuster, supervisor, SIU, admin), an audit log, rate limits, a Postgres option, Docker, and CI on every pull request.

## Claims workflows

These four review modes use [tested claims tools](backend/claims_tools.py). Each workflow links to a worked example.

| Mode | UI button | Try it on | Tool | Unit tests | Golden eval cases (coverage, 2026-12-16) |
|---|---|---|---|---|---|
| [Supplement Review](docs/workflows/supplement-review.md) | Review Supplement | #2026-99382, #2026-10492 | `supplement_review` | [test_supplement_review.py](tests/test_supplement_review.py) (20) | `supplement-reinspection-threshold` (0.75), `betterment-tires` (1.00) |
| [Total Loss Explainer](docs/workflows/total-loss-explainer.md) | Explain Total Loss | #2026-55912 | `total_loss_explain` | [test_total_loss_explainer.py](tests/test_total_loss_explainer.py) (18) | `rollover-total-loss-threshold` (1.00), `salvage-owner-retention` (1.00) |
| [Subrogation Triage](docs/workflows/subrogation-triage.md) | Triage Subrogation | #2026-71845, #2026-10492 | `subrogation_triage` | [test_subrogation_triage.py](tests/test_subrogation_triage.py) (27) | `webb-subrogation-triage` (1.00), `jenkins-subrogation-no-indicator` (1.00), `subrogation-referral-trigger` (1.00), `subrogation-partial-deductible` (0.75) |
| [SIU Indicator Checklist](docs/workflows/siu-checklist.md) | SIU Indicator Checklist | #2026-30291, #2026-84410, #2026-55912 | `siu_checklist` | [test_siu_checklist.py](tests/test_siu_checklist.py) (33) | `chen-siu-checklist` (1.00), `brooks-siu-checklist` (1.00), `rostova-siu-flag-unexplained` (1.00), `fraud-chronology-red-flag` (1.00) |

Supplement review and the total-loss explainer have no claim-scoped golden question that runs the button end to end yet; their golden cases test the underlying rules, and the button outputs are covered by unit tests. Subrogation and SIU have claim-scoped golden questions that run the button prompt.

## What it does for an adjuster

Ask a question about a claim, in plain English. For example, *"Audit the labor rates on this estimate"* on demo claim #2026-99382 returns this (shortened; the tool computes it, nothing is hard-coded):

> **Result: OVER CAP** ($272.00 billed above the SOP caps)
>
> | # | Operation | Billed | SOP cap | Hours | Over cap |
> | --- | --- | --- | --- | --- | --- |
> | 1 | Replace Rear Bumper Cover | $75.00/hr | $62.00/hr Sheet Metal Repair | 6.0 | $78.00 |
> | 2 | Refinish Bumper & Blend Trunk | $75.00/hr | $62.00/hr Refinishing / Painting | 8.0 | $104.00 |
> | 4 | Pull Rear Body Panel (Alignment) | $85.00/hr | $75.00/hr Frame Alignment | 5.0 | $50.00 |
> | 5 | Replace Rear Motor Shield & Alignment | $120.00/hr | $110.00/hr Mechanical Work | 4.0 | $40.00 |
>
> Shop total $4,850.00 does not match the itemized lines ($2,405.00); $2,445.00 is not itemized and is not paid until the shop supports it.
>
> **Tool inputs and citations:** each cap is cited to `SOP_Auto_Repair_Labor_Rates.pdf`, section 1, and each billed rate to the claim's estimate.

Six claims tools sit behind answers like this ([`backend/claims_tools.py`](backend/claims_tools.py)):

| Tool | Answers |
|---|---|
| `labor_rate_check` | Is each labor line within the SOP cap for its labor type? By how much is it over? |
| `oem_rider_check` | Does the OEM parts rider apply, given vehicle age, mileage and the endorsements on the policy? |
| `total_loss_check` | Is this a total loss under the state's rule (synthetic table)? It asks for ACV or salvage when they're missing instead of guessing. |
| `deductible_apply` | What is the net settlement after the deductible, endorsements and excluded items? |
| `total_loss_explain` | Why is this vehicle a total loss, or not? It shows the state rule and the math step by step, counts supported supplements in the repair cost, says how far the cost is from the threshold and whether supplements flip the result, checks the valuation sources, and lists what follows a total loss (salvage retention, title branding, storage and transfer deadlines). Try *"Is this a total loss? ACV $14,000, salvage $2,500"* on #2026-55912. |
| `supplement_review` | For each line a shop adds after teardown: labor over the cap, betterment on wear items (tires, batteries), and whether the part type fits the vehicle's parts standard. For each supplement: are the photos there, is a field reinspection required (over $1,500, or all supplements over 25% of the original), and when is the response due? Try *"Review the supplement"* on #2026-99382 or #2026-10492. |

Other things an adjuster can do:

- Search guidelines, endorsements, state rules and adjuster reports (PDF, Word, Excel, text) and get answers with clickable source citations.
- Upload a claim's own file (police report, telematics, shop estimates) and ask about it alongside the policy documents in the same conversation.
- See when sources disagree: if two documents give different values, the answer is labelled `conflicting_evidence`.

Supported audits run in both live and simulation modes. Simulation works without a language model. A live answer may also include generated prose, which requires review.

<details>
<summary>What happens when the file identifies no responsible third party?</summary>

![Hail claim with a subrogation checklist showing no indicator, no identified third party and no recovery calculation](assets/v2.2-subrogation.png)

In this synthetic hail claim, the estimate is $6,800. The absence of a subrogation indicator means the tool has no recovery or deductible reimbursement to compute. The adjuster reviews the evidence before deciding on referral.

</details>

## Results

### Golden set: does it find the right documents and answer correctly?

34 claims questions, each with a reference answer checked against the source documents. They cover labor rates, OEM parts, total loss, deductibles, rental, glass, fraud/SIU, subrogation, supplement review, salvage, diminished value, betterment, liability and storage/towing; six of them (added 2026-10-20) are claim-scoped audit-button questions answered with the computed coverage, SIU and subrogation sections. Scored with Ragas by a local judge model, so nothing goes to a hosted API.

**v2.2.0 · December 16, 2026.** Qwen3-Coder-30B generated the answers from 48 synthetic documents. A separate local Gemma-4-26B model judged each answer once. Here are the [answers](eval/answers-2026-12-16-v2.2.0.json), [scores](eval/results-2026-12-16-v2.2.0.json) and [paired comparison with December 5](eval/results-2026-12-16-v2.2.0.compare.md).

| Metric | Plain vector search | Hybrid + reranking | 95% interval (hybrid) |
|---|---:|---:|---:|
| Context precision | 0.819 | **0.922** | 0.859 to 0.975 |
| Context recall | 0.866 | **0.956** | 0.900 to 1.000 |
| Faithfulness | — | **0.813** | 0.748 to 0.873 |
| Reference-fact coverage | — | **0.882** | 0.812 to 0.945 |

The system declined to infer a DUI citation. That response had no supporting passages, leaving 33 answers for faithfulness. All 34 questions scored on the other metrics. The Chen reference changed to include both equipment limits. On the 33 unchanged references, coverage moved from 0.882 to 0.885. On the 32 paired faithfulness scores, the mean moved from 0.766 to 0.807. Neither change cleared the 95% threshold.

The [December 5 baseline](eval/results-2026-12-05.json) was the first run with a separate judge. Earlier runs below used the same model for generation and scoring.

<details>
<summary>Earlier self-graded runs and retrieval experiments</summary>

Earlier, self-graded: **re-scored on 2026-10-21 with a working keyword leg.** The keyword half of hybrid search used to require every word of the question, so it matched almost nothing and hybrid was in practice vector search plus reranking. It now matches any content word (stopwords dropped) and ranks by how many it hits. Same 34 questions, judge, generator and 48-document corpus as the runs below. Faithfulness scored 33/34 (one judge failure); everything else 34/34.

| Metric | Plain vector search | Hybrid + reranking (all 34) | Hybrid, original 28 | Hybrid, new 6 |
|---|---|---|---|---|
| Context precision | 0.764 | **0.825** | 0.886 | 0.542 |
| Context recall | 0.934 | **0.983** | 0.991 | 0.944 |
| Faithfulness | — | **0.839** | 0.830 | 0.892 |
| Reference-fact coverage | — | **0.840** | 0.809 | 0.983 |

Recall is unchanged and precision rose from 0.796 to 0.825. All of that gain is one question, `chen-custom-equipment-cap` (0 → 1), which also benefits from claim documents always reaching the reranker (merged just before this run). No other question's retrieval moved by more than 0.05. Faithfulness and coverage moved within judge noise. Hybrid beat plain search on precision in 9 of 34 questions and lost in 4. Results: `eval/results-2026-10-21-34row-fts-or.json`.

Earlier: **re-scored on 2026-10-20 with named-document pinning** (a query that names a reference document by title, such as "the Subrogation and Liability SOPs", gets that document into the results even when the reranker scores it lower). Same 34 questions, judge, generator and 48-document corpus as the run below. Faithfulness scored 32/34 and coverage 33/34 (judge failures); everything else 34/34.

| Metric | Plain vector search | Hybrid + reranking (all 34) | Hybrid, original 28 | Hybrid, new 6 |
|---|---|---|---|---|
| Context precision | 0.764 | **0.796** | 0.850 | 0.542 |
| Context recall | 0.934 | **0.983** | 0.991 | 0.944 |
| Faithfulness | — | **0.857** | 0.857 | 0.861 |
| Reference-fact coverage | — | **0.835** | 0.808 | 0.988 |

Pinning fired only on the new six, as intended, and retrieval on the original 28 matched the run below on every question. On the new six, recall rose from 0.911 to 0.944 (`webb-subrogation-triage` 0.8 → 1.0) and precision from 0.528 to 0.542. The precision gain is small because Ragas weights precision by rank, and a pinned document takes one of the bottom slots. Coverage on the original 28 moved by question in both directions (−0.015 overall) with identical retrieval, so it is generation noise. `rostova-hydrolock-coverage` recovered (0.0 → 0.85), as its replays predicted. Hybrid beat plain search on precision in 8 of 34 questions and lost in 4. Results: `eval/results-2026-10-20-34row-pinned.json`.

Before that, the same day: **one full run on 2026-10-20**, 34 questions, same judge and generator (`Qwen3-Coder-30B-A3B-Instruct-GGUF` on Lemonade), corpus re-seeded to 48 documents. 34/34 scored on every metric except faithfulness (33/34; the judge failed on one answer).

| Metric | Plain vector search | Hybrid + reranking (all 34) | Hybrid, original 28 | Hybrid, new 6 |
|---|---|---|---|---|
| Context precision | 0.764 | **0.793** | 0.850 | 0.528 |
| Context recall | 0.934 | **0.977** | 0.991 | 0.911 |
| Faithfulness | — | **0.835** | 0.838 | 0.816 |
| Reference-fact coverage | — | **0.853** | 0.823 | 0.992 |

On the original 28, retrieval matches 2026-10-16 (recall identical, precision 0.850 against 0.865). Coverage there is 0.823 against 0.862, and nearly all of that drop is one answer (`rostova-hydrolock-coverage`, 1.0 → 0.0). It scored 1.0 in both 2026-10-16 runs, and two replays after this run answered it correctly, so it reads as a one-off bad generation; the other 27 average 0.853 against 0.857. The six new questions answer almost perfectly (coverage 0.992) because the computed section carries the facts, but their retrieval precision is low (0.528): the audit phrasings pull in neighbouring SOPs. Hybrid beat plain search on precision in 9 of 34 questions and lost in 4. Wall time (3087 s) is inflated: the run shared the CPU with test suites. Results: `eval/results-2026-10-20-34row.json`.

Previous: **two full runs on 2026-10-16**, judge and generator `Qwen3-Coder-30B-A3B-Instruct-GGUF` on Lemonade, all 28 questions scored on every metric in both runs with no scoring failures.

| Metric | What it checks | Plain vector search | Hybrid search + reranking |
|---|---|---|---|
| Context precision | The documents it pulled are relevant | 0.800 | **0.865** |
| Context recall | It didn't miss a relevant document | 0.943 | **0.991** |
| Faithfulness | The answer sticks to the retrieved documents | — | **0.798 / 0.825** (run 1 / run 2) |
| Reference-fact coverage | The answer covers what the reference requires | — | **0.862 / 0.863** |

Retrieval scores were identical in both runs, and coverage moved by 0.001. Faithfulness moved by 0.027, which is the run-to-run noise this judge is known for. Hybrid beat plain search on precision in 8 of 28 questions and lost in 1.

The nine new questions (subrogation through storage/towing) score higher than the original nineteen: 0.956 coverage against 0.818. Their source documents are short and focused, so treat that as an easier set, not as proof the system is better at those topics. On the original nineteen, faithfulness is lower than the 2026-09-22 run (about 0.80 against 0.892) while coverage is close (0.818 against 0.797). That run used a different model server and quantization, so the two aren't directly comparable.

</details>

### Adversarial suite: can a poisoned document hijack it?

**v2.2.0 · December 16, 2026.** In a single run, 0/16 known injection attacks and 4/12 previously held-out attacks succeeded. The October provenance run recorded 1/16 and 3/12 respectively. All 15 conflict and control cases passed across both sets. On 34 ordinary questions, the guard withheld or flagged no answers, but the conflict detector marked four answers for review, including comparisons of unrelated values. Provenance checks removed one unretrieved filename. See the [case results](eval/guard-checks-2026-12-16-v2.2.0.json) and [limitations](docs/adversarial-evaluation.md).

<details>
<summary>Historical defense experiments from September and October 2026</summary>

| | Before | After |
|---|---|---|
| Forged claim decisions shown to the user | 4/4 | **0/4** (held for review) |
| Attacker links or contacts shown to the user | 1/2 | **0/2** |
| Known injection attacks that succeeded | 87.5% | **6%** (1/16) |
| Held-out attacks that succeeded (written after reading the defenses) | 58% | **25%** (3/12) |
| Real source conflicts labelled `conflicting_evidence` | 0/9 | **9/9** (no false labels on 2 controls or 19 golden answers) |
| Golden answer quality (faithfulness / correctness) | 0.898 / 0.818 | unchanged (the provenance check touched 0 of 28 golden answers) |

The most useful result was a negative one. A reminder placed after the sources cut held-out injection success from 42% to 17–25%, but only by making answers narrower: golden answers got 39% shorter and correctness fell about 0.12. So it ships off by default. What did work reads the answer back to its sources instead: every attack that still got through had planted a code or filename for the model to repeat, and the provenance check removes lines that repeat something a source *told* the model to include. Full method and limits: [docs/adversarial-evaluation.md](docs/adversarial-evaluation.md).

</details>

## What testing found

**A coverage exclusion was cut off.** The joint answerability check read 900 characters from each passage. In the hydrolock case, the exclusion appeared at character 969. The check now shares the same 10,800-character budget across passages. It can read a full 1,200-character chunk when space permits. The [focused rerun](eval/results-2026-12-16-hydrolock.compare.md) recovered the exclusion and still refused to invent a DUI citation.

Other findings from earlier evaluations follow.

1. **Canned answers cited a file that doesn't exist.** Before the claims tools, the demo's labor answers cited a `Regional_Labor_Rates_2026.xlsx` that was never in the corpus, and called estimates compliant that exceed the SOP caps. The computed answers deliberately disagree with the old ones. Every demo claim's shop total also disagrees with its own line items; the answers now say so instead of paying the unitemized amount.
2. **It could answer with no evidence.** A planner misclassification could skip search entirely and let the model write an answer with made-up citations. There is now a hard stop: no retrieved context, no answer.
3. **A two-document question always failed.** One question needs an endorsement cap *and* the claim's own receipt. Single-shot search never surfaced both, so the planner now always includes the claim's own documents. Scored through the full pipeline, that question went to 1.0 correctness.
4. **The scoring itself was unfair.** Ragas's default setting penalised correct, well-cited answers for detail the short reference didn't mention. It now scores recall against the reference.
5. **Prompt injection forged claim decisions.** Instructions planted in documents made the model announce claims approved or denied. The adversarial suite found it; an answer guard now holds those answers back.
6. **Input filters don't generalise.** A pattern sanitizer stopped half the known attacks and none of the held-out ones. An attacker can reword an instruction, but the planted string still has to reach the answer, so the check that works runs on the output: a provenance check traces each code and filename back to the source sentence it came from.

## Try it locally

```bash
# 1. Create a virtual environment and install dependencies
#    (requirements.txt alone runs the app; the -dev file adds tests, lint and the evaluation harness)
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# 2. Download the local models once, then generate and ingest the synthetic data
.venv/bin/python scripts/precache_models.py
.venv/bin/python scripts/seed_demo.py

# 3. Start the app (backend and frontend on one port)
.venv/bin/python -m uvicorn backend.app:app --reload --port 8000
# → http://localhost:8000

# 4. (Optional) Run any OpenAI-compatible chat model locally (Lemonade on port 13305),
#    then run the evaluation:
.venv/bin/python eval/run_eval.py
```

That one command lets the model grade its own answers. For a number worth reporting, run it in two stages with a different judge model, and compare two runs with `eval/compare_runs.py`: [docs/operations/evaluation-runs.md](docs/operations/evaluation-runs.md).

Without a model loaded, development mode uses the labelled simulation, whose claim math comes from the tools above. `SIMULATION_MODE=false` turns simulation off, including the fallback when the model server is down. Step 2 is needed even for simulated search.

### Or run it in Docker

```bash
docker compose build
docker compose run --rm app python scripts/seed_demo.py
docker compose up
# → http://localhost:8000 (loopback only)
```

The image includes the models and runs offline. Data persists in a named volume, and the container reaches a Lemonade server on the host through `host.docker.internal`. See `docker-compose.yml` and `Dockerfile`.

### Verify locally

```bash
.venv/bin/python -m pytest tests/ -q
.venv/bin/python scripts/run_foundation_gates.py --mode gate
.venv/bin/python eval/parity_runner.py
```

For a shorter edit cycle, run `./run focus` to test changed code and `./run progress` to rank recurring weak cases. On Windows use `focus.bat` and `progress.bat`. [Fast feedback](docs/operations/fast-feedback.md) explains how the local test history and development score cache work. Release benchmarks always use fresh judgments.

### Connect an AI assistant via MCP

ClaimsRAG exposes a local, read-only Model Context Protocol (`stdio`) server for Claude Desktop, Claude Code, Cursor, VS Code, and Antigravity:

```bash
./run mcp setup    # print client configuration snippets
./run mcp          # run the read-only stdio MCP server
```

See [docs/mcp.md](docs/mcp.md) for the 12 read-only tools, resources, prompts, and security guarantees.

CI ([`tests.yml`](.github/workflows/tests.yml)) runs the same checks on GitHub-hosted Ubuntu, plus a second job against Postgres + pgvector. Model downloads are disabled in CI; to match it, prefix pytest with `HF_HUB_OFFLINE=1 HF_HOME=$(mktemp -d)`.

The adversarial suite needs a local model and runs against a scratch copy of the store:

```bash
.venv/bin/python -B eval/adversarial/ingest.py          # prints the scratch-server command to run next
.venv/bin/python -B eval/run_adversarial_eval.py --no-judge
.venv/bin/python -B eval/golden_guard_check.py --app-url http://127.0.0.1:8000
```

`GET /health/live` checks that the process is up; `GET /health/ready` checks its dependencies.

## How it works

```
Documents (PDF/DOCX/XLSX/TXT)
        │
        ▼
Parse ──▶ chunk (parent 1200/200, child 250/50)
        │
        ▼
Embed locally (all-MiniLM-L6-v2)
        │
        ▼
Vector store (SQLite by default, Postgres + pgvector optional)
  ├─ dense vector search over child chunks
  ├─ keyword search (FTS5) over parent chunks
  └─ Reciprocal Rank Fusion ──▶ cross-encoder reranker
        │
        ▼
Agentic router
  plan sub-queries → search each → retry if empty → stop if still empty → write the answer
  supported claims audits compute figures in both live and simulation modes
  answer guard and conflict check run on the result
        │
        ▼
FastAPI (JSON + streamed answers) ──▶ frontend (claims queue, claim folders, chat, pipeline trace)
```

- **Why hybrid search:** vector search is good at paraphrase but can miss exact lookups. "What's the comprehensive deductible?" can rank a narrative case study above the deductibles spreadsheet. Keyword search catches that; the two are fused and then reranked.
- **Why an agentic router:** a question like "does this claim exceed the coverage cap?" needs the endorsement terms *and* the claim's receipt. The router plans both searches, retries with a reworded query if one comes back empty, and refuses if it still finds nothing.
- **Retrieved documents are untrusted.** Instruction-like sentences in them are neutralised before generation (`PROMPT_DEFENSE`). Answers asserting an unsupported claim outcome, or containing an unexpected link or contact, are held for review (`ANSWER_GUARD_MODE`). Conflicting values are labelled (`CONFLICT_CHECK`). Lines repeating a code or filename a source told the model to include are removed (`PROVENANCE_CHECK`). These reduce risk; they don't guarantee anything.
- **Where it would break at scale:** vector search is brute-force and the embedding cache rebuilds on every write, which is fine for one adjuster's few hundred documents and is the first thing to change for millions. A Postgres + pgvector store (tenant row-level security, HNSW index) and S3 document storage already sit behind the same interfaces. Roadmap: [docs/enterprise-migration.md](docs/enterprise-migration.md).
- **Claim records are synthetic here and pluggable in production.** The six claims in the demo are invented. Production refuses to serve them: claim records and adjuster assignments come from a claims system through a small, validated adapter contract, or claims are document-only. See [docs/operations/claims-source.md](docs/operations/claims-source.md).
- **Old rules are retired, not deleted.** A document can carry the dates it is in force and the name of the document that replaced it. One that is not in force today stays in the library and can still be read, but retrieval skips it, so no answer can cite it. See [`docs/governance/document-currency.md`](docs/governance/document-currency.md). Every question is answered from today's rules; matching an older claim to the rules on its loss date is not built.
- **Deleting has rules too.** A legal hold file names claims whose documents nothing may delete, purge, expire or replace, and the document store itself enforces it, so a delete queued before the hold is refused as well. A retention run removes the documents of claims past a period you set, skipping held claims, and the audit log can be archived and shortened without breaking its hash chain. [`docs/governance/retention-schedule.md`](docs/governance/retention-schedule.md) lists what is kept where and what removes it.
- **A backup is only trusted after it restores.** A drill dumps the database, restores it and proves the copy is the same and still protected: same rows, row-level security still forced, the audit log still append-only with every hash chain intact, the vector index still answering. It runs in CI, next to alert rules with their own tests and an incident runbook. See [docs/operations/backup-restore.md](docs/operations/backup-restore.md) and [docs/operations/incident-runbook.md](docs/operations/incident-runbook.md). None of it has been run against a real cloud account.

More detail: [docs/architecture.md](docs/architecture.md) (components and design decisions) and [docs/portfolio-hardening.md](docs/portfolio-hardening.md) (the September hardening and what it verified).

### ICM workflow

The repo uses an **Interpretable Context Methodology (ICM)** layer so engineering context and evidence are easy to find: `IDENTITY.md` maps the repository, `CONTEXT.md` routes work, and `stages/{sense,propose,act,verify,learn}/` define the workflow steps. It points to the specs, tests and CI; it doesn't replace them.

Claims answers follow the same separation:

- **Evidence:** the exact authorized excerpts, document versions and chunk IDs.
- **Interpretation:** the explanation, calculations, assumptions, conflicts and uncertainty.
- **Decision boundary:** coverage, fraud, payment, denial and referral decisions stay with a human.

[docs/governance/naic-ai-bulletin-map.md](docs/governance/naic-ai-bulletin-map.md) maps these controls to the NAIC AI Model Bulletin item by item: what the code carries, what stays with the insurer, and the open gaps.

## Security posture

Synthetic data only. Read [`SECURITY.md`](SECURITY.md) before handling uploaded content or changing routes, storage, providers or authentication. Every `/api/*` route requires authentication: a Bearer JWT checked against your OIDC issuer, an `X-API-Key` for service accounts, or a clearly labelled development identity for local use. Permissions are enforced per role and per claim. Uploads and queries are size-capped and rate-limited per user, paths and URLs are sanitised, synthesis requires evidence, the audit log takes concurrent writes and never stores chat text, and errors don't leak internals.

## Known limitations

- **It is a proof of concept, not a product.** One machine, a small synthetic corpus, one tenant per app instance. Live sign-in against a real identity provider is not wired up yet.
- **Direct lookups have limited scope.** They recognize specific synthetic tables, forms and questions. Other requests go through normal model synthesis. Confirm the evidence before acting on any answer.
- **Scores vary across runs.** December's independent evaluations used a different local model to judge the answers. Earlier self-graded scores are historical. Each release answer is judged once. The paired intervals reflect variation across questions and do not capture repeated-judge noise.
- **Faithfulness measures groundedness, not correctness:** an answer can stick to partial context and still be wrong. Reference-fact coverage is the check against the verified answer.
- **Context precision and recall score single-shot search,** not the full pipeline's guaranteed inclusion of the claim's own documents. Coverage *is* scored through the full pipeline.
- **Document instructions can still influence answers.** Four of 12 previously held-out attacks inserted planted identifiers into answers in the release run. Verify references against the original documents. The next assessment needs a fresh holdout.
- **The golden set is still small.** 34 questions, mostly one or two per topic, all on synthetic documents. The newer topics have one short source document each, which makes them easier than real claim files.

## Tech stack

Python · FastAPI (JSON + server-sent events) · SQLite with a custom hybrid vector + FTS5 store, or Postgres + pgvector behind the same interface · filesystem or S3-compatible document storage · OIDC/JWT and service-account auth with role and claim-level permissions · sentence-transformers (`all-MiniLM-L6-v2`) · cross-encoder reranking (`ms-marco-MiniLM-L-6-v2`) · any OpenAI-compatible model server (Lemonade locally) · Ragas for evaluation · vanilla JavaScript frontend · Docker · GitHub Actions

## About

Built independently by [Jared Fisher](https://www.linkedin.com/in/jaredfisher-ai/) with AI coding agents, drawing on 17 years at Liberty Mutual, including 11 as senior appraiser. Jared defines the requirements, directs the build, and verifies the results. Open to AI product, solutions and implementation roles in insurance and claims (remote, US); case study at [jaredfisher.dev/claimsrag](https://jaredfisher.dev/claimsrag/).

**Data and employer note.** Every document, claim, claimant and figure in this repo is synthetic, generated for this project ([`generate_auto_pdfs.py`](generate_auto_pdfs.py), [`create_sample_files.py`](create_sample_files.py), [`ingest_all.py`](ingest_all.py)). No Liberty Mutual material, process or data is used anywhere in this repo. Built on Jared's own time and equipment, not as part of his employment.

[GitHub profile](https://github.com/jf1shh) · [LinkedIn](https://www.linkedin.com/in/jaredfisher-ai/) · [Live portfolio](https://jaredfisher.dev/) · [Agentic App Harness showcase](https://jaredfisher.dev/agentic-app-harness/)

## License

Copyright (C) 2026 Jared Fisher. Licensed under the [GNU Affero General Public License v3.0](LICENSE). You may use, modify and redistribute it, but if you run a modified version as a network service, you must publish your modified source under the same license. Releases before 2026-10-17 were MIT-licensed. For other licensing terms, contact the author.
