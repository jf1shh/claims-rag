# ClaimsRAG

[![tests](https://github.com/jf1shh/claims-rag/actions/workflows/tests.yml/badge.svg)](https://github.com/jf1shh/claims-rag/actions/workflows/tests.yml)
[![license: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![release](https://img.shields.io/github/v/release/jf1shh/claims-rag)](https://github.com/jf1shh/claims-rag/releases/latest)

ClaimsRAG is a local AI assistant for auto insurance adjusters. Ask it to check a repair estimate against the policy and the claim file. It shows the math and cites the documents it used. The adjuster makes the coverage and payment decisions.

My 11 years as a senior appraiser shaped the questions in this demo. It comes with six fictional claims. Use synthetic data only.

[Watch the 90-second demo](assets/claimsrag-labor-demo.mp4) · [Try it locally](#try-it-locally) · [Results](#results) · [v2.2.0 release notes](https://github.com/jf1shh/claims-rag/releases/tag/v2.2.0) · [About me](#about)

## Which equipment limit applies?

A customer submits a $5,900 receipt. The claim file lists a $3,500 limit for custom equipment, but the standard form says $5,000. The difference matters. The receipt is $2,400 over the first limit and $900 over the second.

ClaimsRAG shows both calculations so the adjuster can check which endorsement applies.

![The claim file and standard form show different equipment limits. ClaimsRAG cites both and calculates the difference.](assets/v2.2-equipment.png)

## Claims workflows

Open a sample claim and choose one of these four buttons. Each link opens a worked example.

### [Review Supplement](docs/workflows/supplement-review.md)

Did the shop document the extra work? Compare the added charges with the labor guidelines and see whether the car needs another inspection.

Try `#2026-99382` or `#2026-10492`.

### [Explain Total Loss](docs/workflows/total-loss-explainer.md)

How close is the repair estimate to the total loss threshold? See how the calculation changes when you include additional repairs.

Try `#2026-55912` with a cash value of $14,000 and a salvage value of $2,500.

### [Triage Subrogation](docs/workflows/subrogation-triage.md)

Could another party owe money for the damage? Compare a claim that identifies a third party with a hail claim that doesn't.

Try `#2026-71845` and `#2026-10492`.

### [SIU Indicator Checklist](docs/workflows/siu-checklist.md)

What evidence supports a referral to the Special Investigations Unit? Check each warning sign against the file.

Try `#2026-55912` for a flag with no explanation. Compare it with `#2026-30291` or `#2026-84410`.

## More examples

[Watch the labor review](assets/claimsrag-labor-demo.mp4) or [read the captions](assets/claimsrag-labor-demo.srt). The 90-second demo follows one fictional estimate in Simulation Mode. If GitHub opens a file page, choose Download to play the MP4.

<details>
<summary>Check a shop's labor charges</summary>

On claim #2026-99382, ask "Audit the labor rates on this estimate." The shop billed $75 an hour for six hours on the bumper. The sample guideline lists $62. The difference is $78 on that line and $272 across four lines. The adjuster reviews the repair details, local rates and applicable requirements before deciding what to pay.

| Work | Billed per hour | Guideline per hour | Hours | Above guideline |
|---|---:|---:|---:|---:|
| Replace rear bumper cover | $75 | $62 | 6 | $78 |
| Refinish bumper and blend trunk | $75 | $62 | 8 | $104 |
| Align rear body panel | $85 | $75 | 5 | $50 |
| Replace rear motor shield and align | $120 | $110 | 4 | $40 |

There's a separate issue with the estimate. The shop lists a total of $4,850, but the items add up to $2,405. The adjuster needs a breakdown of the remaining $2,445. The [calculator](backend/claims_tools.py) cites the estimate and section 1 of `SOP_Auto_Repair_Labor_Rates.pdf`.

</details>

<details>
<summary>See a hail claim with no third party on file</summary>

The estimate is $6,800. The file gives no reason to pursue another party, so the tool leaves recovery and deductible reimbursement uncalculated.

![The subrogation checklist for the sample hail claim shows no responsible third party.](assets/v2.2-subrogation.png)

</details>

## Results

On December 16, 2026, ClaimsRAG v2.2.0 ran through 34 test questions across 14 topics using 48 synthetic documents. Qwen3-Coder-30B wrote the answers. A separate model, Gemma-4-26B, graded each once using Ragas. Both ran locally.

| What the test measures | Score | 95% interval |
|---|---:|---:|
| How well search ranks relevant passages (precision) | 92.2% | 85.9% to 97.5% |
| How much of the needed information search finds (recall) | 95.6% | 90.0% to 100% |
| How much of the reference answer the response covers | 88.2% | 81.2% to 94.5% |
| How well the retrieved evidence supports the response (faithfulness) | 81.3% | 74.8% to 87.3% |

Search combines keywords and meaning, then ranks the matches again. Searching by meaning alone scored 81.9% for precision and 86.6% for recall. The search scores cover a single search. The answer scores include the full workflow.

One question asked about a DUI citation. The system found no evidence and declined to say there was one. That left 33 responses to score for faithfulness. The other measures cover all 34 questions.

The [comparison with December 5](eval/results-2026-12-16-v2.2.0.compare.md) excludes the equipment question because its reference answer changed. Neither answer score changed enough to establish a reliable improvement. The intervals capture variation across questions. A second grading could give different results.

[Read the answers](eval/answers-2026-12-16-v2.2.0.json) · [Check the scores](eval/results-2026-12-16-v2.2.0.json) · [December 5 baseline](eval/results-2026-12-05.json) · [Earlier experiments](https://github.com/jf1shh/claims-rag/blob/v2.2.0/README.md#results)

### What testing found

ClaimsRAG once declined to answer a question about engine damage from water. The policy exclusion started at character 969, and the check stopped at 900. Short passages now leave more room to read longer ones. The [focused test](eval/results-2026-12-16-hydrolock.compare.md) and the full run both found the exclusion.

The [December review](docs/answer-review-2026-12-16.md) also covers cases where the model confused a towing limit with a deductible or invented a $6,300 payout without evidence of another responsible party.

### Known limitations

Instructions hidden in documents can still influence answers. In the [December checks](eval/guard-checks-2026-12-16-v2.2.0.json), none of 16 known attacks worked. Four of 12 attacks from a separate set slipped made-up identifiers into answers. In October, the counts were one and three. We've seen both sets now, so the next test needs fresh examples.

All 15 checks for conflicting or consistent sources passed. On ordinary questions, the system also raised four conflict warnings. One compared a $500 deductible with a 30-day deadline. Check the original documents before relying on a warning. The [test report](docs/adversarial-evaluation.md) explains each case.

A well-supported answer can still miss a fact. Some topics have just one short sample document. The app searches rules in force today, even when the date of loss was earlier. It hasn't been validated on real claims.

## Try it locally

These commands use Python 3.12 on Linux or macOS. The first run downloads the search models.

```bash
git clone https://github.com/jf1shh/claims-rag.git
cd claims-rag
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python scripts/precache_models.py
.venv/bin/python scripts/seed_demo.py
.venv/bin/python -m uvicorn backend.app:app --reload --port 8000
```

Open [localhost:8000](http://localhost:8000) and try claim #2026-99382. The development setup can run in Simulation Mode without a chat model. The same Python tools calculate the figures in both modes.

For generated answers, load a model in Lemonade on port 13305 or configure another OpenAI-compatible server. Set `SIMULATION_MODE=false` to prevent fallback to simulation. Check `/health/live` to see if the app is running and `/health/ready` to see if its dependencies are ready.

<details>
<summary>Run with Docker</summary>

```bash
docker compose build
docker compose run --rm app python scripts/seed_demo.py
docker compose up
```

The image includes the search models. Docker stores the data in a named volume and connects to Lemonade through `host.docker.internal`. Open [localhost:8000](http://localhost:8000).

</details>

<details>
<summary>Run tests or repeat the evaluation</summary>

```bash
.venv/bin/python -m pytest tests/ -q
.venv/bin/python scripts/run_foundation_gates.py --mode gate
.venv/bin/python eval/parity_runner.py
```

[GitHub Actions](.github/workflows/tests.yml) also tests PostgreSQL with pgvector. Run `./run check --empty-model-cache` to check the offline setup.

Use `./run focus` to select tests based on recent edits and past failures. Run `./run progress` to find questions that repeatedly score poorly. The [testing guide](docs/operations/fast-feedback.md) explains `./run score`, local caching and the Windows shortcuts `focus.bat`, `progress.bat` and `score.bat`.

With a local chat model running, `.venv/bin/python eval/run_eval.py` lets the model grade its own answers. For release results, follow the [two-model instructions](docs/operations/evaluation-runs.md) and use fresh scores.

Run attacks against a scratch copy. Start the separate server using the command that the first script prints. Run the last check against the ordinary demo on port 8000.

```bash
.venv/bin/python -B eval/adversarial/ingest.py
.venv/bin/python -B eval/run_adversarial_eval.py --no-judge
.venv/bin/python -B eval/golden_guard_check.py --app-url http://127.0.0.1:8000
```

</details>

## How it works

ClaimsRAG searches PDFs, Word files, Excel sheets and plain text. A question about a limit may need both the policy wording and a receipt from the claim folder. If a search comes up empty, the app tries different wording. If it still finds no evidence, it declines to answer.

The [architecture guide](docs/architecture.md) explains how the Python and FastAPI backend combines SQLite keyword search with local sentence embeddings. A second model reranks the passages. The browser shows the answer and its sources. Larger installations can use PostgreSQL with pgvector and S3-compatible file storage.

To connect an assistant through the Model Context Protocol (MCP), run `./run mcp setup` for client settings. `./run mcp` starts the [local server](docs/mcp.md). Its 12 read-only tools respect claim access permissions.

### Security and data handling

The demo uses a local development identity. The API checks roles and claim assignments. Before changing authentication or uploading files, read [SECURITY.md](SECURITY.md). The [deployment guide](docs/operations/local-and-production.md) covers sign-in and service accounts. Tests use an emulated environment.

[Claim records](docs/operations/claims-source.md) · [Document dates](docs/governance/document-currency.md) · [Retention and legal holds](docs/governance/retention-schedule.md) · [Backup and restore](docs/operations/backup-restore.md) · [Incident response](docs/operations/incident-runbook.md) · [NAIC bulletin review](docs/governance/naic-ai-bulletin-map.md)

### ICM workflow

Contributors can start with the [repository map](IDENTITY.md) and [task guide](CONTEXT.md). They explain the Interpretable Context Methodology (ICM) and point to the plans and tests for each change. See [Contributing](CONTRIBUTING.md) for the review process.

## About

I'm [Jared Fisher](https://www.linkedin.com/in/jaredfisher-ai/). I spent 17 years at a national property and casualty insurer, including 11 as a senior appraiser. I set the requirements, directed the work with AI coding agents and checked the results against the claims scenarios. I built ClaimsRAG independently on my own time and equipment. All claim files and policy examples are fictional. I used no employer data, documents or processes.

I'm open to remote US roles in AI product, solutions and implementation for insurance and claims.

[Case study](https://jaredfisher.dev/claimsrag/) · [Portfolio](https://jaredfisher.dev/) · [GitHub](https://github.com/jf1shh) · [LinkedIn](https://www.linkedin.com/in/jaredfisher-ai/) · [Agentic App Harness](https://jaredfisher.dev/agentic-app-harness/)

## License

Copyright (C) 2026 Jared Fisher. ClaimsRAG uses the [GNU Affero General Public License v3.0](LICENSE). If you run a modified version as a network service, you must offer its users the corresponding source code under the same license. Releases before October 17, 2026 used the MIT license. Contact me about other licensing terms.
