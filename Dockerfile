# ClaimsRAG — single-image container for the FastAPI backend + static frontend.
#
# The app forces Hugging Face offline mode at import time (backend/app.py sets
# HF_HUB_OFFLINE=1), so the embedding + reranker models must already be in the
# HF cache before the server starts. This image pre-caches them at build time
# (scripts/precache_models.py, which needs network) so the resulting image
# never needs network access to boot -- matching the app's own "runs entirely
# locally" design constraint.
#
# Lemonade (the LLM) is a native host service, not something this image can
# contain -- point LLM_BASE_URL at the host (see docker-compose.yml) or leave
# LLM_PROVIDER unset/SIMULATION_MODE=true to run without a live model.
#
# APP_ENV defaults to production below, so `docker run` with no configuration
# refuses to start (production validation rejects the no-credential development
# auth provider) instead of serving the admin-with-no-credential dev identity on
# whatever interface/port it's exposed on. docker-compose.yml overrides APP_ENV
# back to development for local use and binds 127.0.0.1 only.

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/app/.cache/huggingface \
    PIP_NO_CACHE_DIR=1 \
    APP_ENV=production

WORKDIR /app

# Debian publishes security fixes between rebuilds of the python base image;
# take them at build time (the image scan in .github/workflows/image.yml blocks
# on a fixable HIGH or CRITICAL finding).
RUN apt-get update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*

# Layer-cache the (heavy: torch/transformers) dependency install separately
# from application code so code-only changes don't reinstall everything.
COPY requirements.txt .
RUN pip install --upgrade pip
# sentence-transformers pulls torch with no version/variant pin, so pip
# resolves the default CUDA build (~7GB of nvidia-cu13 wheels) even though
# this app is CPU-only end to end (embedding, reranking, generation all run
# via Lemonade, not in-process GPU inference). Installing the CPU-only wheel
# first, pinned to the same version requirements.txt pins torch to, satisfies
# that dependency before requirements.txt is processed (PEP 440 equality
# ignores the local version segment, so torch==2.13.0+cpu satisfies the bare
# torch==2.13.0 in requirements.txt without a second install).
RUN pip install torch==2.13.0 --index-url https://download.pytorch.org/whl/cpu
# Runtime packages only. Tests, lint, audits and the evaluation harness are in
# requirements-dev.txt and are never installed here (tests/test_requirements_split.py).
RUN pip install -r requirements.txt
# Nothing installs packages after this point, and a running container never
# should. Removing pip also removes the old setuptools pkg_resources it carries
# inside itself (setuptools 70.3.0 as of pip 26.3), which image scanners report.
RUN pip uninstall -y pip

# Pre-cache the embedding + cross-encoder reranker models (network required
# here only -- never again at runtime).
# The exact published version of each model, by model hub commit hash. The build downloads these
# and the application loads these and nothing else (docs/governance/model-register.md records
# their source and licence). Change a hash only together with the register and a new eval run.
ENV EMBEDDING_MODEL_REVISION=1110a243fdf4706b3f48f1d95db1a4f5529b4d41 \
    RERANKER_MODEL_REVISION=233902d25c440f23af6f7d6e94d2946bac0bee0a
COPY scripts/precache_models.py scripts/precache_models.py
RUN python scripts/precache_models.py

COPY config.py app_factory.py ./
COPY backend/ backend/
COPY frontend/ frontend/
COPY alembic/ alembic/
COPY alembic.ini ./
COPY generate_auto_pdfs.py create_sample_files.py ingest_all.py ./
COPY scripts/seed_demo.py scripts/collect_source_garbage.py scripts/verify_audit_chain.py \
     scripts/restore_drill.py scripts/reconcile_storage.py scripts/archive_audit_log.py \
     scripts/purge_claim.py scripts/expire_documents.py scripts/reembed_documents.py \
     scripts/for_each_tenant.py scripts/legal_holds.py scripts/

# Runtime data (rag_store.db, stored_documents/, jobs.db, audit.log.jsonl)
# defaults to relative paths under /app per .env.example; docker-compose.yml
# redirects them into /app/data and mounts a named volume there. That
# directory must already exist, owned by appuser, *before* the volume is
# mounted -- Docker seeds a fresh named volume from whatever is already at
# the mount point in the image, ownership included; an unmounted path there
# gets created by the daemon as root:root, which the non-root appuser below
# can't write to (verified empirically: sqlite3.OperationalError: unable to
# open database file without this).
RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=3)" || exit 1

CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8000"]
