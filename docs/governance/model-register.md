# Model register and life cycle

Where each model ClaimsRAG uses comes from, under what licence, which exact version runs, and how a model is replaced or retired. Added 2026-12-04. Covers the NAIC bulletin's third-party items (4.0) and the retirement phase of the life cycle (1.7); the map is [naic-ai-bulletin-map.md](naic-ai-bulletin-map.md).

**How to read this.** "Checked" means read from the publisher's model card on the date given, not recalled. Licences change and a model card is not legal advice: the insurer's own review decides whether a licence fits its use. Rows marked "yours to record" are models a deployment chooses, which this repository cannot know.

## Register

### Embedding model

| | |
|---|---|
| Role | Turns document chunks and questions into vectors for dense retrieval |
| Model | `sentence-transformers/all-MiniLM-L6-v2`, 384 dimensions ([`config.py` `"EMBEDDING_MODEL", "all-MiniLM-L6-v2"`](../../config.py)) |
| Publisher | The Sentence Transformers organisation on the Hugging Face model hub |
| Licence | Apache-2.0 (checked on the model card, 2026-12-04) |
| Base model | `nreimers/MiniLM-L6-H384-uncased`, per the repository's metadata |
| Training data | The card's tags list 21 datasets; their names were not read for this register |
| Version in the image | Commit `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` ([`Dockerfile` `EMBEDDING_MODEL_REVISION=1110a243fdf4706b3f48f1d95db1a4f5529b4d41`](../../Dockerfile)) |
| Runs | In the application process, on the host CPU. Downloaded when the image is built, never at run time (`HF_HUB_OFFLINE=1`) |
| Sees | Document text and questions. Nothing leaves the host |
| If replaced | Every stored embedding is meaningless to a different model: every document must be embedded again (below). Each document records the model that embedded it, and the application refuses to start on documents recorded with another model |

### Reranker

| | |
|---|---|
| Role | Scores each candidate passage against the question and sets the final order |
| Model | `cross-encoder/ms-marco-MiniLM-L-6-v2` ([`config.py` `"RERANKER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2"`](../../config.py)). The hub now lists it as `cross-encoder/ms-marco-MiniLM-L6-v2`; the older name still resolves to the same repository |
| Publisher | The `cross-encoder` organisation on the Hugging Face model hub |
| Licence | Apache-2.0 (checked on the model card, 2026-12-04) |
| Base model | `microsoft/MiniLM-L12-H384-uncased`, per the card's model tree |
| Training data | `sentence-transformers/msmarco`, per the card |
| Version in the image | Commit `233902d25c440f23af6f7d6e94d2946bac0bee0a` ([`Dockerfile` `RERANKER_MODEL_REVISION=233902d25c440f23af6f7d6e94d2946bac0bee0a`](../../Dockerfile)) |
| Runs | In the application process (`RERANK_PROVIDER=local`), CPU or GPU. With `RERANK_PROVIDER=remote` the passages go to `RERANK_ENDPOINT`, which is then a third party to review |
| Sees | The question and candidate passages |
| If replaced | No stored data depends on it. Retrieval order changes, so the evaluation must be re-run |

### Language model (answers, planning, the answer checks)

| | |
|---|---|
| Role | Plans searches, writes the answer from retrieved passages, and judges answerability, conflicts and provenance |
| Model | **Yours to record.** The application calls whatever model the OpenAI-compatible endpoint at `LLM_BASE_URL` serves ([`config.py` `"LLM_BASE_URL", "http://127.0.0.1:13305"`](../../config.py)); `LLM_MODEL`, `PLANNING_MODEL` and `SYNTHESIS_MODEL` name it |
| Reference run | The dated golden-set results in this repository used a GGUF build of `Qwen3-Coder-30B-A3B-Instruct` on a local server. The original model (`Qwen/Qwen3-Coder-30B-A3B-Instruct`) is Apache-2.0 (checked on the model card, 2026-12-04). The publisher and file hash of the GGUF build that was served were not recorded |
| Runs | Wherever the endpoint is. On the same host, nothing leaves it. A hosted endpoint is a third party that receives claim text |
| Sees | The question, retrieved passages (claim documents included) and, for a claim, its record from the claims system |
| If replaced | No stored data depends on it. Answers change: re-run every evaluation before it serves users |

Record for your deployment: the model's name and publisher, its licence, the exact file or version served (a hash, or the provider's dated model id), who operates the endpoint, and what the provider may do with the text it receives.

### Evaluation judge

| | |
|---|---|
| Role | Scores golden-set answers. Not in the serving path |
| Model | A local model through the same kind of endpoint ([ragas_lm_studio.py](../../eval/ragas_lm_studio.py)), named by `EVAL_JUDGE_MODEL` ([evaluation-runs.md](../operations/evaluation-runs.md)). Each results file records the judge and the generator and whether they were the same model. Every run up to 2026-10-25 used the generator as its own judge. Its licence and exact file are **yours to record** |

### OCR fallback (optional)

| | |
|---|---|
| Role | Reads scanned PDFs that have no text layer, when `OCR_FALLBACK_MODE` turns it on |
| Model | The models the `docling` package downloads into its own virtual environment (`scripts/setup_docling_ocr.sh`). Not in the production image |
| Licence and version | **Not recorded.** Their names, licences and versions were not checked for this register. Record them before enabling the fallback in a deployment |

### Not models

Keyword search (SQLite FTS5, Postgres full-text search), rank fusion, the claims calculations in `backend/claims_tools.py`, the figure check and the prompt-injection defences are deterministic code. The conflict and provenance checks call the language model and are covered by its entry.

## Version pinning

A model name on the hub is not a version: the publisher can push new weights under the same name. `EMBEDDING_MODEL_REVISION` and `RERANKER_MODEL_REVISION` name the exact commit to load.

- **The production image sets both.** The build downloads exactly those commits and the application, running offline, can load nothing else.
- **Unset (the default outside the image)**: whatever version is already in the local model cache is used, as before. A development machine is therefore not pinned unless you set the variables and run `scripts/precache_models.py` with them.
- **If you change `EMBEDDING_MODEL` or `RERANKER_MODEL` in a deployment built from this image**, also set the matching revision to a commit of the new model (and make that model available in the cache): the image's revision belongs to the default model, and loading fails otherwise.
- **Each answer records them.** A completed chat's audit event carries `embedding_model`, `reranker_model`, both revisions when pinned, and `llm_model` when configured.
- The image build and the end-to-end test in the `image` workflow are what prove the pinned versions load. That cannot be run in a development sandbox without the model hub.

## Changing a model

1. **Record it here first**: source, licence, version, and why.
2. **Embedding model only: re-embed in a maintenance window** (the next section).
3. **Re-run the evaluations** against the candidate: the golden set (`eval/run_eval.py`), the adversarial set, and the workflow tests. Compare with the accepted baseline using the drift monitor ([drift-monitoring.md](../operations/drift-monitoring.md)).
4. **Accept a new baseline** only with a written reason (`eval/drift_monitor.py ... --accept --note`). The baseline file is the record of which model the numbers belong to.
5. **Roll out like any release**, and keep the previous image until the new one has run in production: rolling back a reranker or a language model is a redeploy; rolling back an embedding model means re-embedding again with the previous configuration, or restoring a backup taken before the change.

## Changing the embedding model

A question can only be compared with vectors its own model produced. With a different model the search still returns rows and a score; they are noise, and nothing fails. So since 2026-12-04:

- **Every document records the model that embedded it**, as `name@revision` (the name alone when no revision is pinned), in `documents.embedding_model` ([`alembic/versions/0007_embedding_model.py` `ADD COLUMN IF NOT EXISTS embedding_model text`](../../alembic/versions/0007_embedding_model.py); SQLite adds the column on open). Run `alembic upgrade head` before starting a version that has it.
- **The application refuses to start** outside development and test while the store holds documents recorded with a model other than the configured `EMBEDDING_MODEL` and `EMBEDDING_MODEL_REVISION` ([`backend/embedding_model_check.py` `class MixedEmbeddingModels`](../../backend/embedding_model_check.py)). In development and test it logs a warning and starts. A rolling update to a new model therefore stops at the first new replica, and the replicas already running keep answering from a corpus that still matches them.
- **`GET /api/status`** reports the configured model and how many documents are `current`, `other_model` and `unrecorded`.
- **Documents indexed before 2026-12-04 are unrecorded.** Nothing is known to be wrong with them, so they are searched as they are and the start is not refused; the count is logged at every start and shown in the status. Nothing guesses their model.

To change the model, or its pinned revision:

1. **Stop the application** (scale it to zero). The check runs when a replica starts. A replica that is already running with the previous configuration is not stopped by a re-embed, and would search the new vectors with the old model's questions.
2. **Deploy the new configuration** with the new model available in the image's cache, without starting the application.
3. **Report, then apply**, with the application's own configuration (the script is in the image):

   ```bash
   python scripts/reembed_documents.py            # counts; changes nothing
   python scripts/reembed_documents.py --apply    # re-embeds documents recorded with another model
   ```

   It reads each document's stored chunk text, embeds it again and replaces the vectors, one document per transaction. The text, the chunks, the stored file, the dates a document is in force and its id are not touched, so a legal hold does not block it. It can be interrupted and run again. `--include-unrecorded` also re-embeds the documents with no model recorded. Each run that changes something is one `embedding_reembed` audit event (who, from which models, how many).
4. **Start the application.** It starts only when no document of another model remains. The script works on `TENANT_ID`, so run it once per tenant, or through `scripts/for_each_tenant.py` with `TENANTS_FILE`. The startup check covers every tenant the deployment serves.
5. On Postgres with `POSTGRES_VECTOR_SEARCH_MODE=hnsw`, every vector was rewritten, which leaves dead entries in the index: `REINDEX INDEX CONCURRENTLY ix_child_chunks_embedding_hnsw`, then `VACUUM (ANALYZE) child_chunks`, and run `scripts/measure_hnsw_recall.py` if the corpus is large.

**When the vectors are already the configured model's** (the model was renamed, or a revision was pinned to the one already in use), record that instead of computing them again: [`scripts/reembed_documents.py` `--stamp-from`](../../scripts/reembed_documents.py) for documents recorded under another id, `--stamp-unrecorded` for the ones with none. A stamp is the operator's statement; nothing checks it, and it is audited with the operator's user name.

**A model with another vector dimension is refused** before anything is written. That needs a new vector column (`EMBEDDING_DIMENSIONS`, a migration) and every document uploaded again, on a second deployment.

Not measured: how long a re-embed takes on a real corpus (the tests use a stand-in model), and retrieval quality after one beyond "the stored vector is exactly what the new model makes of the chunk text". Re-run the evaluations (step 3 above) before accepting the new model.

## Retiring a model

When a model is withdrawn by its publisher, loses its licence terms, or is replaced:

1. Follow "Changing a model" for its successor.
2. Remove the old weights from images and caches once no deployment can roll back to them.
3. Keep, for as long as your retention schedule says: the register entry (mark it retired with the date), the evaluation results produced with it, and the drift baselines. Each completed chat in the audit log names the embedding and reranker models with their pinned versions, and the language model when `LLM_MODEL` or `SYNTHESIS_MODEL` is set, so an answer can be tied to the models behind it. When neither is set the endpoint chooses the model and the audit log cannot name it: set one in production.
4. If the model was a hosted service, end the contract's data processing: confirm deletion of what the provider retained, and revoke its credentials (`LLM_API_KEY`, the reranker endpoint's token).

## Retiring the system

1. **Freeze**: take the service out of rotation, or leave it read-only by removing the roles that can upload and delete at the identity provider.
2. **Preserve what must be kept.** Place legal holds first if any apply ([retention-schedule.md](retention-schedule.md)). Export the audit log to archives and verify them ([audit-retention.md](../operations/audit-retention.md)). Take a final database backup and prove it restores ([backup-restore.md](../operations/backup-restore.md)).
3. **Hand records back.** Source documents belong in the insurer's system of record. Download what is not already there before deleting anything.
4. **Delete the rest on schedule**: purge claims, empty the bucket including old versions, and let backups expire. State the date on which the last backup is gone.
5. **Revoke**: the service's database roles, bucket access and KMS key grants, the OIDC client, the claims-system token, and the model endpoint's credentials. Schedule the KMS key for deletion only after the bucket is empty and the backups have expired.
6. **Record the retirement**: date, who approved it, what was kept and where, and what was destroyed.

## What keeps this true

`tests/test_embedding_model.py` proves the record, the refusal to start and the re-embed against SQLite and both Postgres vector modes. `tests/test_model_register.py` fails when the versions in this register differ from the ones the image is built with, when the pre-cache script and the application would load different versions, or when a default model in `config.py` has no entry here. `tests/test_governance_map.py` checks the pinned strings above against the files they cite. Neither test can check a licence: re-read the model cards when a version changes.
