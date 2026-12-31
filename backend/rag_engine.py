import os
# Force offline-only execution for Hugging Face transformers/sentence-transformers
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"

import logging
import re
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from collections import Counter
from copy import deepcopy
import numpy as np
import pypdf
import docx
import pandas as pd

from backend.document_limits import clean_text, text_encoding
from backend.legal_hold import committing_under_holds, refuse_replacing_held
from backend.metrics import stage, timed
# NOTE: sentence_transformers/torch are imported lazily inside EmbeddingEngine
# and RerankingEngine so that the pure-numpy SQLiteVectorStore (and document
# parsing) can be imported and exercised without loading the heavy ML stack.

# ---------------------------------------------------------------------------
# Storage paths. Anchored to the repository root so the server behaves the
# same regardless of the working directory it is started from (a CWD-relative
# default silently created a fresh, empty rag_store.db when uvicorn was
# launched elsewhere). Both are overridable via env vars -- Phase 1 of the
# enterprise migration (docs/enterprise-migration.md) replaces this SQLite
# backend behind the VectorStore interface.
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("RAG_DB_PATH") or os.path.join(REPO_ROOT, "rag_store.db")
STORED_DOCUMENTS_DIR = os.environ.get("STORED_DOCUMENTS_DIR") or os.path.join(REPO_ROOT, "stored_documents")


def safe_filename(filename):
    """Strips any directory components so a client-supplied filename can't
    escape stored_documents/ via path traversal (../, ..\\, or an absolute
    path). Must be applied before any filename touches a filesystem path --
    os.path.basename handles both '/' and '\\' on Windows; on POSIX there is
    no backslash-traversal risk in the first place.
    """
    name = os.path.basename((filename or "").strip())
    if not name or name in (".", ".."):
        raise ValueError(f"Invalid filename: {filename!r}")
    return name


def _blob_key(claim_id: str | None, filename: str) -> str:
    """Builds the object-store key for a source document. The scope (claim id,
    or ``global`` for the global set) is part of the key so one bucket never
    mixes a claim's and the global corpus's copy of the same filename. The
    tenant prefix itself lives in the blob-store adapter.
    """
    scope = claim_id if claim_id else "global"
    return f"{scope}/{filename}"


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


def _nearest(element, *tags):
    """The closest enclosing element with one of `tags`, or None."""
    return next((parent for parent in element.iterancestors() if parent.tag in tags), None)


def _docx_paragraph_text(paragraph):
    """A paragraph's own text, wherever Word nested the runs (a content control, a hyperlink, a
    tracked insertion). A text box inside it holds paragraphs of its own, which are read separately.
    Text that a tracked move took away is left out: it is read where it was moved to."""
    parts = []
    for node in paragraph.iter(f"{_W}t", f"{_W}tab", f"{_W}br", f"{_W}cr", f"{_W}noBreakHyphen"):
        if _nearest(node, f"{_W}p") is not paragraph or _nearest(node, f"{_W}moveFrom") is not None:
            continue
        if node.getparent().tag == f"{_W}tabs":  # a tab stop's position, not a typed tab
            continue
        if node.tag == f"{_W}t":
            parts.append(node.text or "")
        elif node.tag == f"{_W}noBreakHyphen":
            parts.append("-")
        else:
            parts.append("\t" if node.tag == f"{_W}tab" else "\n")
    return "".join(parts)


def _repeat_vertical_merges(body):
    """Word stores a vertically merged cell's text once, in its first row. Copies it into the cells
    below, so that every row the cell spans reads with its value."""
    for table in body.iter(f"{_W}tbl"):
        above = {}  # grid column -> the paragraphs of the merge running down it
        for row in table.iter(f"{_W}tr"):
            if _nearest(row, f"{_W}tbl") is not table:
                continue
            before = row.find(f"{_W}trPr/{_W}gridBefore")
            column = int(before.get(f"{_W}val", "0")) if before is not None else 0
            for cell in row.iter(f"{_W}tc"):
                if _nearest(cell, f"{_W}tr") is not row:
                    continue
                merge = cell.find(f"{_W}tcPr/{_W}vMerge")
                if merge is not None and merge.get(f"{_W}val", "continue") == "continue":
                    cell.extend(deepcopy(paragraph) for paragraph in above.get(column, ()))
                else:
                    # A text box's paragraphs travel inside the paragraph that holds the box.
                    above[column] = [p for p in cell.iter(f"{_W}p") if _nearest(p, f"{_W}p", f"{_W}tc") is cell]
                span = cell.find(f"{_W}tcPr/{_W}gridSpan")
                column += int(span.get(f"{_W}val", "1")) if span is not None else 1


def _cell_text(value) -> str:
    """One spreadsheet cell as a person reads it: whole numbers without `.0`, a date without a
    midnight time, never scientific notation, and the 15 digits a spreadsheet itself keeps (0.1 + 0.2
    is stored as 0.30000000000000004 and shown as 0.3)."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return ""
    if isinstance(value, float):
        value = float(f"{value:.15g}")
        return str(int(value)) if value.is_integer() else np.format_float_positional(value, trim="-")
    if hasattr(value, "strftime") and str(value).endswith(" 00:00:00"):
        return str(value)[:-len(" 00:00:00")]
    return " ".join(str(value).split())


# How much of a parent chunk the next one repeats. Rebuilding a document must not look for more:
# rows that repeat would be taken for overlap and dropped.
PARENT_CHUNK_OVERLAP = 200


def join_overlapping_chunks(chunks, max_overlap=PARENT_CHUNK_OVERLAP, min_overlap=20) -> str:
    """Rebuilds a document's text from its parent chunks. The chunker repeats the end of one chunk
    at the start of the next, so that shared text is kept once."""
    text = ""
    for chunk in chunks:
        if not text:
            text = chunk
            continue
        for size in range(min(max_overlap, len(chunk), len(text)), min_overlap - 1, -1):
            if text.endswith(chunk[:size]):
                text += chunk[size:]
                break
        else:
            text += "\n\n" + chunk
    return text


class DocumentParser:
    @staticmethod
    def parse(file_path, file_type):
        """Extracts text content from PDF, DOCX, XLSX, and TXT files."""
        return clean_text(DocumentParser._extract(file_path, file_type))

    @staticmethod
    def _extract(file_path, file_type):
        if file_type == "pdf":
            return DocumentParser._parse_pdf(file_path)
        elif file_type == "docx":
            return DocumentParser._parse_docx(file_path)
        elif file_type in ["xlsx", "xls"]:
            return DocumentParser._parse_excel(file_path)
        elif file_type == "txt":
            with open(file_path, "rb") as f:
                encoding = text_encoding(f.read(4))
            with open(file_path, "r", encoding=encoding, errors="ignore") as f:
                return f.read()
        else:
            raise ValueError(f"Unsupported file type: {file_type}")

    @staticmethod
    def _parse_pdf(file_path):
        reader = pypdf.PdfReader(file_path)
        text_parts = []
        for page in reader.pages:
            page_text = page.extract_text()
            if page_text:
                text_parts.append(page_text)
        return "\n\n".join(text_parts)

    @staticmethod
    def _parse_docx(file_path):
        # Read from the XML: python-docx's `paragraphs` and `tables` leave out anything inside a
        # content control and any table inside a table, so a form's filled-in fields were lost.
        body = docx.Document(file_path).element.body
        _repeat_vertical_merges(body)
        text_parts, rows, cells = [], {}, {}
        for paragraph in body.iter(f"{_W}p"):
            if _nearest(paragraph, _MC_FALLBACK) is not None:
                continue  # the same text box again, for old versions of Word
            text = _docx_paragraph_text(paragraph)
            if not text.strip():
                continue
            cell = _nearest(paragraph, f"{_W}tc")
            if cell is None:
                text_parts.append(text)
                continue
            if cell not in cells:
                cells[cell] = []
                rows.setdefault(_nearest(cell, f"{_W}tr"), []).append(cells[cell])
            cells[cell].append(text.strip())

        # Tables follow the paragraphs, one line per row.
        for row in rows.values():
            text_parts.append(" | ".join("\n".join(cell) for cell in row))

        return "\n\n".join(text_parts)

    @staticmethod
    def _parse_excel(file_path):
        xls = pd.ExcelFile(file_path)
        text_parts = []
        for sheet_name in xls.sheet_names:
            # No header row and no type guessing: a one-row sheet is data, "N/A" is text, and a
            # policy number in a column with blanks must not become a rounded float.
            df = pd.read_excel(xls, sheet_name=sheet_name, header=None, dtype=object, keep_default_na=False)
            lines = []
            for row in df.itertuples(index=False, name=None):
                cells = [_cell_text(value) for value in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    lines.append(" | ".join(cells))
            if lines:
                text_parts.append(f"--- Sheet: {sheet_name} ---")
                text_parts.append("\n".join(lines))
        return "\n\n".join(text_parts)


class TextChunker:
    @staticmethod
    def chunk(text, chunk_size=800, chunk_overlap=150):
        """Splits text into smaller, overlapping chunks."""
        chunks = []
        text_len = len(text)
        start = 0

        if text_len == 0:
            return []

        while start < text_len:
            end = min(start + chunk_size, text_len)

            # Find a clean boundary (whitespace or newline)
            if end < text_len:
                last_space = text.rfind(' ', end - 100, end)
                if last_space != -1:
                    end = last_space

            chunk = text[start:end].strip()
            if chunk:
                chunks.append(chunk)

            if end >= text_len:
                # This chunk already reaches the end of the text -- there's no
                # tail left to add. (Previously a "prevent infinite loops"
                # fallback ran unconditionally here too and re-appended an
                # overlapping duplicate of the tail just added -- every short
                # document, and the end of every long one, got a redundant
                # near-duplicate chunk. Confirmed via rag_store.db: e.g.
                # custom_equipment_receipts_Chen.xlsx, ~350 chars, produced 2
                # parent chunks -- the full text, then its own last ~200 chars
                # again.)
                break

            next_start = end - chunk_overlap
            if next_start <= start:
                # Boundary snapping (the whitespace search above) left no
                # forward progress -- stop rather than loop without advancing.
                break
            start = next_start

        return chunks


def _model_revision(explicit, env_name):
    """The model version to load: the caller's, else the environment's, else unpinned (None).

    The environment is read here as well as in config.py so that the scripts and the eval harness,
    which build engines without Settings, load the same pinned version inside the image.
    """
    return explicit or os.environ.get(env_name, "").strip() or None


def _revision_kwargs(revision):
    # Passed only when pinned, so an unpinned load is exactly the call it always was.
    return {"revision": revision} if revision else {}


def _revision_note(revision):
    return f" at revision {revision[:12]}" if revision else ""


_MODEL_ID_MAX = 200


def embedding_model_id(model_name, revision=None):
    """The name a store records next to the vectors a model produced: `name@revision`, or the
    name alone when no revision is pinned. Two ids that differ mean vectors that must not be
    compared: a query embedded by one model has no meaningful distance to a document embedded
    by another, even when the dimensions agree."""
    name = str(model_name or "").strip()
    if not name:
        return None
    return (f"{name}@{revision}" if revision else name)[:_MODEL_ID_MAX]


def engine_model_id(embedding_engine):
    """The model id an embedding engine declares, or None when it declares none (a test double,
    an engine written before 2026-12-04). None is recorded as "not recorded", never guessed."""
    declared = getattr(embedding_engine, "model_id", None)
    return str(declared)[:_MODEL_ID_MAX] if isinstance(declared, str) and declared.strip() else None


class EmbeddingEngine:
    def __init__(self, model_name="all-MiniLM-L6-v2", revision=None):
        from sentence_transformers import SentenceTransformer
        revision = _model_revision(revision, "EMBEDDING_MODEL_REVISION")
        print(f"Loading embedding model '{model_name}'{_revision_note(revision)} (cached locally)...")
        self.model = SentenceTransformer(model_name, **_revision_kwargs(revision))
        self.model_name, self.revision = model_name, revision
        print("Model loaded successfully.")

    @property
    def model_id(self):
        """What a store records with this engine's vectors (see `embedding_model_id`)."""
        return embedding_model_id(self.model_name, self.revision)

    def embed_chunks(self, chunks):
        """Generates embeddings for list of text chunks."""
        if not chunks:
            return []
        return self.model.encode(chunks, show_progress_bar=False)

    @timed("embed_query")
    def embed_query(self, query):
        """Generates embedding for a single search query."""
        return self.model.encode(query, show_progress_bar=False)


def resolve_rerank_device(preference="auto"):
    """Maps a RERANK_DEVICE preference onto a device torch can actually use.

    "auto" picks the GPU when one is present and falls back to CPU otherwise,
    so the same default works on a ROCm/CUDA box and in CI. An explicit "cuda"
    on a machine without a visible GPU falls back too (with a warning) rather
    than crashing the whole app at startup over a reranker. Note that ROCm
    builds of torch expose AMD cards through the "cuda" device name -- there is
    no separate "rocm" device.
    """
    if preference == "cpu":
        return "cpu"

    import torch

    if torch.cuda.is_available():
        return "cuda"
    if preference == "cuda":
        print("RERANK_DEVICE=cuda requested but no GPU is visible to torch; using CPU.")
    elif preference == "auto":
        print(
            "RERANK_DEVICE=auto resolved to CPU: no GPU is visible to torch. "
            "Expected on a CPU-only host (e.g. CI); on a GPU box, check that the "
            "ROCm/CUDA torch build is installed -- a plain `pip install -r "
            "requirements.txt` can silently replace it with the CPU-only wheel "
            "since torch has no version/variant pin there."
        )
    return "cpu"


class RerankingEngine:
    def __init__(self, model_name="cross-encoder/ms-marco-MiniLM-L-6-v2", device="auto", revision=None):
        from sentence_transformers import CrossEncoder
        resolved = resolve_rerank_device(device)
        revision = _model_revision(revision, "RERANKER_MODEL_REVISION")
        print(f"Loading reranking model '{model_name}'{_revision_note(revision)} on {resolved}...")
        self.model = CrossEncoder(model_name, device=resolved, **_revision_kwargs(revision))
        self.model_name, self.revision = model_name, revision
        self.device = resolved
        print("Reranking model loaded successfully.")

    def score_pairs(self, pairs, inference_batch_size=16):
        """Return one raw cross-encoder score per pair, in input order."""
        if not pairs:
            return []
        scores = self.model.predict(
            pairs,
            show_progress_bar=False,
            batch_size=inference_batch_size,
        )
        return [float(score) for score in scores]

    def rerank(self, query, passages, top_k=4):
        """Scores passages against query and returns top_k sorted copies."""
        if not passages:
            return []

        pairs = [(query, p["content"]) for p in passages]
        scores = self.score_pairs(pairs)
        scored_passages = []
        for passage, score in zip(passages, scores, strict=True):
            # The cross-encoder emits raw logits (unbounded, often >1), but
            # every consumer treats scores as 0-1 relevance (the UI renders
            # them as percentages -- raw logits displayed as "386% similarity").
            # Sigmoid squashes to 0-1 and is monotonic, so ranking order is
            # unchanged everywhere.
            scored_passage = dict(passage)
            scored_passage["rerank_score"] = float(1.0 / (1.0 + np.exp(-score)))
            scored_passages.append(scored_passage)

        scored_passages.sort(key=lambda x: x["rerank_score"], reverse=True)
        return scored_passages[:top_k]


_PIN_TYPE_WORDS = {"sop", "guideline", "guide", "rider", "endorsement", "directive"}
_PIN_GENERIC_WORDS = {"auto", "claim", "vehicle", "adjuster", "insurance", "policy", "plan", "form", "plus"}


def _pin_singularize(token):
    if len(token) > 3 and token.endswith("s"):
        return token[:-1]
    return token


def _pin_is_droppable(token):
    """Purely numeric tokens ("2026") and letters+digits ("form402") carry no title signal."""
    return bool(re.fullmatch(r"[0-9]+", token) or re.fullmatch(r"[a-z]+[0-9]+", token))


def _pin_tokenize_query(text):
    return [_pin_singularize(t) for t in re.findall(r"[a-z0-9]+", text.lower())]


def _pin_title_tokens(filename):
    """Filename stem, split on separators and camelCase boundaries, lowercased,
    singularized, with purely numeric/alnum-suffix tokens dropped."""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    stem = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", stem)
    tokens = []
    for part in re.split(r"[_\-\s]+", stem):
        if not part:
            continue
        token = _pin_singularize(part.lower())
        if _pin_is_droppable(token):
            continue
        tokens.append(token)
    return tokens


def _pin_is_named(doc, query_tokens):
    """True if `query_tokens` names `doc` by document type plus distinctive title words."""
    if doc.get("claim_id") is not None:
        return False
    tokens = _pin_title_tokens(doc["filename"])
    type_words = [t for t in tokens if t in _PIN_TYPE_WORDS]
    if not type_words or not any(t in query_tokens for t in type_words):
        return False
    distinctive = list(dict.fromkeys(t for t in tokens if t not in _PIN_TYPE_WORDS and t not in _PIN_GENERIC_WORDS))
    if not distinctive:
        return False
    hits = sum(1 for t in distinctive if t in query_tokens)
    return hits * 2 >= len(distinctive)


def _pin_doc_key(doc):
    return (doc.get("claim_id"), doc["filename"])


def pin_named_documents(query_text, ranked, top_k, max_pins=2):
    """Pin global reference documents (SOPs/guidelines/etc.) that the query names
    explicitly by type + distinctive title words into the final top_k, even if the
    cross-encoder ranked them lower.

    A document is only eligible if it is global (`claim_id is None`); claim
    documents are never pinned. Only documents already present in `ranked` --
    which the caller has already filtered to the requesting scope -- are ever
    considered, and no other lookup is performed, so this cannot leak another
    claim's or tenant's documents. Pinned copies are marked
    `"pinned": "named_document"`; the input list and its dicts are not mutated.
    Output stays sorted by each item's original position in `ranked`, so scores
    remain monotone non-increasing.
    """
    n = len(ranked)
    if top_k >= n or top_k <= 0:
        return ranked[:top_k]

    query_tokens = set(_pin_tokenize_query(query_text))

    # (position in `ranked`, item, is_pin)
    selection = [[i, ranked[i], False] for i in range(top_k)]
    # Keyed by document identity (claim_id, filename): a claim file named like a
    # global SOP must not stop the SOP from being pinned.
    selected_docs = {_pin_doc_key(entry[1]) for entry in selection}

    pins_done = 0
    processed_docs = set()
    for idx, doc in enumerate(ranked):
        if pins_done >= max_pins:
            break
        key = _pin_doc_key(doc)
        if key in processed_docs:
            continue
        processed_docs.add(key)
        if key in selected_docs:
            continue
        if not _pin_is_named(doc, query_tokens):
            continue

        replaceable = [i for i, entry in enumerate(selection) if not entry[2]]
        if not replaceable:
            break
        replace_at = max(replaceable, key=lambda i: selection[i][0])

        selected_docs.discard(_pin_doc_key(selection[replace_at][1]))
        pinned_doc = dict(doc)
        pinned_doc["pinned"] = "named_document"
        selection[replace_at] = [idx, pinned_doc, True]
        selected_docs.add(key)
        pins_done += 1

    selection.sort(key=lambda entry: entry[0])
    return [entry[1] for entry in selection]


# English function words plus question scaffolding that carries no topic. The
# keyword leg ORs the remaining terms, so these would otherwise match nearly
# every chunk and drown the bm25 ranking.
_FTS_STOPWORDS = frozenset("""
a an and are as at be been being but by can could did do does doing for from had
has have how i if in into is it its may me might must my no nor not of on or our
should so than that the their them then there these they this those to under up
us was we were what when where which while who whom why will with would you your
""".split())
FTS_MAX_TERMS = 32


def fts_terms(query_text):
    """Distinct lowercase content words of the query, in order, capped at
    FTS_MAX_TERMS. Splits on any non-alphanumeric character, so "claim's",
    "$1,500" and "OEM?" still contribute "claim", "1", "500" and "oem"."""
    seen = []
    for token in re.findall(r"[a-z0-9]+", query_text.lower()):
        if len(token) > 1 and token not in _FTS_STOPWORDS and token not in seen:
            seen.append(token)
    return seen[:FTS_MAX_TERMS]


CURRENCY_FIELDS = ("effective_from", "effective_to", "superseded_by")


def today_iso() -> str:
    """Today's date as retrieval sees it (the server's local date, like `uploaded_at`)."""
    return time.strftime("%Y-%m-%d")


def clean_iso_date(value, field):
    """A `YYYY-MM-DD` date, or None. ISO dates compare correctly as text, which both stores rely on."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"{field} must be a date written YYYY-MM-DD")
    try:
        time.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{field} is not a real date") from None
    return value


def currency_status(effective_from, effective_to, as_of=None) -> str:
    """`scheduled` before `effective_from`, `retired` from `effective_to` on, else `current`.
    A document with no dates is always current."""
    as_of = as_of or today_iso()
    if effective_to and str(effective_to) <= as_of:
        return "retired"
    if effective_from and str(effective_from) > as_of:
        return "scheduled"
    return "current"


def document_row(filename, file_type, file_size, uploaded_at, effective_from, effective_to, superseded_by):
    """The listing shape both stores return for a document."""
    effective_from = str(effective_from) if effective_from else None
    effective_to = str(effective_to) if effective_to else None
    return {"filename": filename, "file_type": file_type, "file_size": file_size, "uploaded_at": uploaded_at,
            "effective_from": effective_from, "effective_to": effective_to, "superseded_by": superseded_by,
            "currency": currency_status(effective_from, effective_to)}


def fts_match_query(query_text, joiner=" OR "):
    """The keyword leg's query: every content term quoted and OR'ed.

    Quoting keeps FTS5 operator words literal (a bare OR/NOT/NEAR is query
    syntax and a stray one is a syntax error). OR, not the implicit AND,
    because a natural-language question almost never has every one of its
    words in a single chunk: the AND form matched nothing for 33 of 34 golden
    queries. bm25 (FTS5 `rank`, Postgres `ts_rank`) then orders by how many
    and how rare the matched terms are. Postgres passes joiner=" or ", which
    websearch_to_tsquery reads as OR."""
    return joiner.join(f'"{t}"' for t in fts_terms(query_text))


CLAIM_RERANK_CANDIDATES = 6


def add_claim_candidates(candidates, claim_ranked, limit=CLAIM_RERANK_CANDIDATES):
    """Append the active claim's own parent chunks to the rerank pool.

    The rerank pool is the top `candidate_pool` of the fused list, and a claim
    document whose wording is far from the query (a narrative loss statement
    against a checklist query) can fall outside it, so the cross-encoder never
    scores it. The router already treats the claim's documents as always
    relevant (the guaranteed dossier); this lets them compete in the rerank too.
    `claim_ranked` is the claim's parents, best vector score first. At most
    `limit` new items are added; ones already in the pool are skipped. They
    still have to win on rerank score to reach top_k.
    """
    present = {c["id"] for c in candidates}
    extra = [c for c in claim_ranked if c["id"] not in present][:limit]
    return candidates + extra if extra else candidates


class VectorStore(ABC):
    """Contract every storage backend must implement.

    Callers (backend/app.py, backend/agentic_router.py, ingest_all.py, the
    eval harness, and the parity runner) depend only on this interface, so a
    backend can be swapped without touching them. SQLiteVectorStore is the
    current implementation; PostgresVectorStore (pgvector + Postgres FTS,
    tenant scoping) lands in Phase 1 of docs/enterprise-migration.md.

    File-backed backends copy source documents to a storage directory; the
    DB keeps the metadata + chunks + embeddings, and the two stay consistent
    (writes to disk happen only after a successful DB commit).
    """

    @abstractmethod
    def add_document(self, filename, file_type, file_size, text, embedding_engine, claim_id=None, file_path=None):
        """Indexes a document (chunk + embed + physical copy) and returns (doc_id, parent_chunk_count)."""

    @abstractmethod
    def delete_document(self, filename, claim_id=None, only_key=None) -> bool:
        """Removes a document scoped to (claim_id, filename); False if absent."""

    @abstractmethod
    def get_all_documents(self):
        """Global (claim_id IS NULL) documents, newest first."""

    @abstractmethod
    def get_claim_documents(self, claim_id):
        """Documents attached to one claim, newest first."""

    def claim_blob_keys(self, claim_id) -> dict:
        """Filename to storage key (as `get_blob_key` gives it) for every document of one claim,
        in a single read, so that no key belongs to a version uploaded after the listing."""
        raise NotImplementedError

    def claim_document_summary(self):
        """One row per claim that has documents: ``claim_id``, ``documents`` and
        ``newest_uploaded_at`` (the stored text timestamp). Used by the retention run."""
        raise NotImplementedError

    def set_document_currency(self, filename, claim_id=None, *, effective_from=None, effective_to=None,
                              superseded_by=None):
        """Sets when a document is in force. Returns its listing row, or None when it does not
        exist. Search leaves out a document that is not in force on the search's `as_of` date."""
        raise NotImplementedError

    def embedding_model_counts(self):
        """How many documents each embedding model produced the vectors of, as
        `{model_id: documents}`. The key None counts documents indexed before the model was
        recorded (2026-12-04) or by an engine that declares no id."""
        raise NotImplementedError

    def documents_embedded_by_other_than(self, model_id, *, include_unrecorded=False):
        """Ids of this store's documents whose recorded embedding model is not `model_id`,
        oldest first. Unrecorded documents are included only when asked for."""
        raise NotImplementedError

    def reembed_document(self, document_id, embedding_engine) -> bool:
        """Replaces the vectors of one document's chunks with `embedding_engine`'s and records
        its model id, in one transaction. The text, the chunks, the stored file, the dates and
        the document's id are untouched, so nothing a legal hold protects is changed. Returns
        False when the document no longer exists or changed while it was being embedded (run
        again). Raises ValueError when the new vectors have a different dimension."""
        raise NotImplementedError

    def stamp_embedding_model(self, model_id, *, recorded_as=None) -> int:
        """Records `model_id` on every document recorded as `recorded_as` (None: the documents
        with no model recorded), without touching a vector. It is the operator's statement that
        those documents were embedded by the same weights `model_id` names. Returns how many."""
        raise NotImplementedError

    @abstractmethod
    def get_claim_chunks(self, claim_id, as_of=None):
        """Every parent chunk of a claim's own documents in force on `as_of` (today by default),
        unranked (score=1.0 sentinel)."""

    @abstractmethod
    def get_document_content(self, filename, claim_id=None) -> str:
        """Reconstructs a document's full text by joining its parent chunks in order."""

    @abstractmethod
    def search_similarity(self, query_embedding, query_text, claim_id=None, reranking_engine=None, top_k=15, use_fts=True, candidate_pool=50, as_of=None):
        """Hybrid retrieval (vector + keyword + RRF), optionally reranked."""


class SQLiteVectorStore(VectorStore):
    def __init__(self, db_path=DB_PATH, storage_dir=STORED_DOCUMENTS_DIR, blob_store=None):
        from backend.hold_records import sqlite_holds_path

        sqlite_holds_path(db_path)  # refuses a name that belongs to another store's holds file
        self.db_path = db_path
        # Directory for physical copies of source documents. Defaults to the
        # repo-root-anchored stored_documents/; tests pass an explicit temp
        # dir to stay hermetic.
        self.storage_dir = storage_dir
        # Optional object-storage adapter (Phase 2, S3). When set, add/delete
        # route source bytes through it instead of self.storage_dir, and the
        # serving path uses its create_download_url. When None, the legacy
        # filesystem behavior below is unchanged.
        self.blob_store = blob_store
        # In-memory, pre-normalized embedding index. Built lazily on first
        # search. Staleness is tracked by the `store_meta.vector_generation`
        # row in the DB itself, not a local counter: that row is bumped by
        # SQLite triggers on any write to `documents`, so a cache built in
        # one process is correctly detected as stale by every other process
        # sharing the same db file (e.g. `uvicorn --workers N`) -- a local
        # counter only ever sees writes made through this instance. This
        # avoids re-reading every embedding BLOB and recomputing corpus norms
        # on each query (the primary CPU bottleneck as the corpus scales).
        self._vector_cache = None
        # Guards reads/writes of _vector_cache.
        self._vector_cache_lock = threading.Lock()
        # Single-flights cache rebuilds: multiple searches that all find the
        # cache stale at once wait on one fetchall()+build instead of each
        # running their own.
        self._vector_cache_build_lock = threading.Lock()
        self._init_db()

    def _connect(self):
        """Opens a connection with foreign-key enforcement enabled. SQLite
        ships with PRAGMA foreign_keys OFF per-connection, so the schema's ON
        DELETE CASCADE clauses silently never fire on a raw connect() --
        deleting a document orphaned its parent/child chunk rows instead of
        cascading (verified empirically). Every connection in this class must
        go through here. timeout=30 covers the busy wait for the now-short
        write window in add_document/delete_document (chunking/embedding no
        longer happens while the write transaction is open, but 30s gives
        concurrent writers slack instead of the 5s default)."""
        conn = sqlite3.connect(self.db_path, timeout=30)  # sole raw connect in this class
        conn.execute("PRAGMA foreign_keys = ON")
        # secure_delete overwrites freed pages instead of leaving old row
        # bytes sitting in them -- per-connection, not persisted in the file.
        conn.execute("PRAGMA secure_delete = ON")
        return conn

    def _invalidate_vector_cache(self):
        """Drops the local cache so this process stops holding a matrix it
        knows is stale, without waiting for the next search's generation
        check to notice. Purely an optimization: correctness does not depend
        on this being called, since every search re-checks
        store_meta.vector_generation (see _get_vector_cache)."""
        with self._vector_cache_lock:
            self._vector_cache = None

    def _get_vector_cache(self, conn):
        """Returns the cached vector matrix, rebuilding it if the on-disk
        generation has moved past what's cached. `conn` is the connection the
        caller (search_similarity) already opened, reused here for the cheap
        generation check so a fresh cache costs no extra round trip.
        """
        generation = conn.execute(
            "SELECT value FROM store_meta WHERE key = 'vector_generation'"
        ).fetchone()[0]

        with self._vector_cache_lock:
            cache = self._vector_cache
        if cache is not None and cache["generation"] == generation:
            return cache

        with self._vector_cache_build_lock:
            # Re-check: another thread may have just finished a rebuild for
            # (at least) this generation while we were waiting on the lock.
            with self._vector_cache_lock:
                cache = self._vector_cache
            if cache is not None and cache["generation"] >= generation:
                return cache
            return self._build_vector_cache()

    def _build_vector_cache(self):
        """Loads all child embeddings once, L2-normalizes them, and caches the
        matrix plus parallel metadata arrays for fast masked cosine search.
        Each parent's content is stored once in `parent_contents`; child rows
        only carry an index into it (previously every child row of a parent
        carried its own copy of the parent's content -- 5-7x duplication at
        the typical children-per-parent ratio).

        The generation is read in the same read transaction as the row
        SELECT (BEGIN, then both SELECTs, then COMMIT) so it can never be
        newer than the rows it describes: with SQLite's rollback-journal
        mode, the transaction's first statement takes a SHARED lock that
        holds until COMMIT, so no writer can commit between the two SELECTs.
        Callers serialize through `_vector_cache_build_lock`, so only one
        rebuild (one fetchall() of every child row) runs at a time no matter
        how many concurrent searches find the cache stale.
        """
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute("BEGIN")
        try:
            generation = cursor.execute(
                "SELECT value FROM store_meta WHERE key = 'vector_generation'"
            ).fetchone()[0]
            cursor.execute("""
                SELECT c.embedding, p.id, d.filename, d.file_type, d.claim_id, d.id, d.document_version,
                       d.effective_from, d.effective_to
                FROM child_chunks c
                JOIN parent_chunks p ON c.parent_id = p.id
                JOIN documents d ON p.document_id = d.id
            """)
            rows = cursor.fetchall()
            # Parent text is fetched once per parent, not once per child row,
            # so the fetchall() peak doesn't carry the 5-7x duplication either.
            cursor.execute("""
                SELECT p.id, p.content FROM parent_chunks p
                JOIN documents d ON p.document_id = d.id
            """)
            content_by_parent = dict(cursor.fetchall())
            conn.commit()
        finally:
            conn.close()

        vectors, parent_content_idx, filenames, file_types, parent_ids, claim_ids = [], [], [], [], [], []
        doc_ids, versions, effective_from, effective_to = [], [], [], []
        parent_contents = []
        parent_content_index_by_id = {}
        # add_document keeps every vector in a store the same length. A store written before it
        # did may hold two: the common length is searched and the rest are reported.
        lengths = Counter(len(row[0]) for row in rows)
        if len(lengths) > 1:
            common = lengths.most_common(1)[0][0]
            logger.warning("%d of %d chunk vectors have another length than the rest and are left out of "
                           "vector search; upload those documents again", len(rows) - lengths[common], len(rows))
            rows = [row for row in rows if len(row[0]) == common]
        for emb_bytes, p_id, filename, file_type, claim_id, doc_id, version, starts, ends in rows:
            vec = np.frombuffer(emb_bytes, dtype=np.float32)
            content_idx = parent_content_index_by_id.get(p_id)
            if content_idx is None:
                content_idx = len(parent_contents)
                parent_content_index_by_id[p_id] = content_idx
                parent_contents.append(content_by_parent[p_id])
            vectors.append(vec)
            parent_content_idx.append(content_idx)
            filenames.append(filename)
            file_types.append(file_type)
            parent_ids.append(p_id)
            claim_ids.append(claim_id)
            doc_ids.append(str(doc_id))
            versions.append(version or "legacy-unversioned")
            effective_from.append(starts or "")
            effective_to.append(ends or "")

        if vectors:
            matrix = np.vstack(vectors).astype(np.float32)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            matrix = matrix / norms  # pre-normalized so cosine == dot product
        else:
            matrix = np.zeros((0, 384), dtype=np.float32)

        built = {
            "generation": generation,
            "matrix": matrix,
            "parent_contents": parent_contents,
            "parent_content_idx": parent_content_idx,
            "filenames": filenames,
            "file_types": file_types,
            "parent_ids": parent_ids,
            "document_ids": doc_ids, "document_versions": versions,
            "claim_ids": np.array(claim_ids, dtype=object),
            "global_mask": np.array([cid is None for cid in claim_ids], dtype=bool),
            # "" means no date. Fixed-width text so the in-force mask is one vectorized comparison.
            "effective_from": np.array(effective_from, dtype="U10"),
            "effective_to": np.array(effective_to, dtype="U10"),
            "dated": any(effective_from) or any(effective_to),
        }

        with self._vector_cache_lock:
            self._vector_cache = built
        return built

    @staticmethod
    def _delete_orphan_chunks(cursor, existing):
        """Delete chunk/FTS rows whose document no longer exists (migration helper)."""
        orphan_parents = "SELECT id FROM parent_chunks WHERE document_id NOT IN (SELECT id FROM documents)"
        if "child_chunks" in existing:
            cursor.execute(f"DELETE FROM child_chunks WHERE parent_id IN ({orphan_parents})")
        if "parent_chunks_fts" in existing:
            cursor.execute(f"DELETE FROM parent_chunks_fts WHERE rowid IN ({orphan_parents})")
        cursor.execute("DELETE FROM parent_chunks WHERE document_id NOT IN (SELECT id FROM documents)")

    def _init_db(self):
        conn = self._connect()
        cursor = conn.cursor()

        # WAL mode persists in the db file itself, so this only needs setting
        # once at store init -- readers never block on a writer's open
        # transaction, which is what lets stage_source run before the write
        # transaction (M12d-E17) without starving concurrent reads.
        cursor.execute("PRAGMA journal_mode = WAL")

        # Documents table (with claim_id tag). No column-level UNIQUE on
        # filename -- identity is (claim_id, filename), enforced below by
        # ix_documents_scope so the same filename can exist once per scope
        # (global = claim_id IS NULL).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT,
                file_type TEXT,
                file_size INTEGER,
                uploaded_at TEXT,
                claim_id TEXT
            )
        """)

        columns = {row[1] for row in cursor.execute("PRAGMA table_info(documents)")}
        for column in ("storage_key", "document_version", *CURRENCY_FIELDS, "embedding_model"):
            if column not in columns:
                cursor.execute(f"ALTER TABLE documents ADD COLUMN {column} TEXT")

        # Legacy DBs were created with `filename TEXT UNIQUE` (global filename
        # identity). sqlite_master still carries that literal DDL for them --
        # ALTER TABLE ADD COLUMN above doesn't rewrite it -- so detect it and
        # rebuild the table without the column-level UNIQUE, preserving ids
        # (parent_chunks.document_id references them) and every other column.
        # Idempotent: a migrated DB's DDL no longer contains the marker.
        table_sql = cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'documents'"
        ).fetchone()
        if table_sql and table_sql[0] and "filename TEXT UNIQUE" in table_sql[0]:
            # Build the replacement under a fresh name, drop the old table,
            # then rename the replacement into place -- never rename the live
            # `documents` table away first. SQLite's ALTER TABLE RENAME
            # rewrites *other* tables' FK references to the renamed table by
            # default, so renaming `documents` to `documents_old` first would
            # silently repoint parent_chunks.document_id's FK at
            # `documents_old`, breaking it the moment that table is dropped.
            #
            # PRAGMA foreign_keys is a no-op inside a transaction, so it must
            # be set before BEGIN. Everything from here to COMMIT runs as one
            # transaction: CREATE TABLE autocommits on its own otherwise, so a
            # failure partway through (e.g. the INSERT) used to leave an empty
            # `documents_new` behind and every subsequent restart failed with
            # "table documents_new already exists".
            cursor.execute("PRAGMA foreign_keys = OFF")
            cursor.execute("BEGIN")
            try:
                # A previous migration attempt may have failed after creating
                # documents_new but before the rename -- drop it so CREATE
                # TABLE below doesn't fail on "already exists".
                cursor.execute("DROP TABLE IF EXISTS documents_new")
                old_seq_row = cursor.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'documents'"
                ).fetchone()
                old_seq = old_seq_row[0] if old_seq_row else 0
                cursor.execute("""
                    CREATE TABLE documents_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        filename TEXT,
                        file_type TEXT,
                        file_size INTEGER,
                        uploaded_at TEXT,
                        claim_id TEXT,
                        storage_key TEXT,
                        document_version TEXT,
                        effective_from TEXT,
                        effective_to TEXT,
                        superseded_by TEXT,
                        embedding_model TEXT
                    )
                """)
                cursor.execute("""
                    INSERT INTO documents_new (id, filename, file_type, file_size, uploaded_at, claim_id, storage_key, document_version)
                    SELECT id, filename, file_type, file_size, uploaded_at, claim_id, storage_key, document_version FROM documents
                """)
                cursor.execute("DROP TABLE documents")
                cursor.execute("ALTER TABLE documents_new RENAME TO documents")

                # The rebuild above re-created `documents` as a fresh
                # AUTOINCREMENT table, which loses the old high-water mark.
                # Without restoring it, a previously-deleted id gets reused by
                # the next upload and that new document silently inherits any
                # orphaned chunk rows still carrying the old document_id.
                max_id_row = cursor.execute("SELECT MAX(id) FROM documents").fetchone()
                max_id = max_id_row[0] or 0
                new_seq = max(old_seq, max_id)
                updated = cursor.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = 'documents'", (new_seq,)
                ).rowcount
                if not updated:
                    cursor.execute(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES ('documents', ?)", (new_seq,)
                    )

                # Orphan parent/child/FTS rows (document_id pointing at an id
                # that no longer exists) predate this migration and were never
                # cascade-deleted; left in place they can attach to a future
                # upload that reuses the id. The chunk tables are created
                # further down, so a DB that predates them (2026-07-16) has
                # nothing to clean -- skip rather than fail on "no such table".
                existing = {
                    row[0] for row in cursor.execute(
                        "SELECT name FROM sqlite_master WHERE name IN "
                        "('parent_chunks', 'child_chunks', 'parent_chunks_fts')"
                    )
                }
                if "parent_chunks" in existing:
                    self._delete_orphan_chunks(cursor, existing)

                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                cursor.execute("PRAGMA foreign_keys = ON")

        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ix_documents_scope
            ON documents (filename, COALESCE(claim_id, ''))
        """)

        # Cross-process vector-cache invalidation: the generation is a row in
        # the DB itself (not a local counter) so every process sharing this
        # db file can detect a write made by any other. Bumped by triggers on
        # `documents` below rather than by application code, so it can't be
        # missed by a write path that forgets to call it -- and it must be
        # re-created after the documents_new rebuild above, since dropping a
        # table drops its triggers.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS store_meta (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            )
        """)
        cursor.execute(
            "INSERT OR IGNORE INTO store_meta (key, value) VALUES ('vector_generation', 0)"
        )
        for event in ("INSERT", "UPDATE", "DELETE"):
            cursor.execute(f"""
                CREATE TRIGGER IF NOT EXISTS documents_bump_vector_generation_{event.lower()}
                AFTER {event} ON documents
                BEGIN
                    UPDATE store_meta SET value = value + 1 WHERE key = 'vector_generation';
                END
            """)

        # Parent chunks table (larger text blocks for context)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS parent_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER,
                chunk_index INTEGER,
                content TEXT,
                FOREIGN KEY (document_id) REFERENCES documents (id) ON DELETE CASCADE
            )
        """)

        # Child chunks table (smaller text blocks for vector embeddings)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS child_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_id INTEGER,
                content TEXT,
                embedding BLOB,
                FOREIGN KEY (parent_id) REFERENCES parent_chunks (id) ON DELETE CASCADE
            )
        """)

        # FTS5 Virtual Table for keyword search on parent chunks
        cursor.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS parent_chunks_fts USING fts5(
                content,
                tokenize='porter'
            )
        """)

        conn.commit()
        conn.close()

    def add_document(self, filename, file_type, file_size, text, embedding_engine, claim_id=None, file_path=None):
        """Stage immutable source bytes, then publish their reference with the index.

        A failed stage or transaction leaves the previous indexed version intact.
        Unreferenced staged blobs can be reclaimed by the maintenance command.

        Chunking, embedding, and source staging all run BEFORE any write
        statement -- embedding a large document can take seconds and staging
        is an S3 PUT or an fsync, and running either inside the write
        transaction held SQLite's write lock that whole time, so any
        concurrent upload/delete hit "database is locked" against the default
        busy timeout. The write transaction below only covers the scope
        check and the inserts themselves. Staged keys are unique per call, so
        staging before the transaction is safe; if the transaction then
        fails, the just-staged blob is deleted since nothing references it.
        """
        from backend.source_storage import discard_staged, stage_source
        filename = safe_filename(filename)
        os.makedirs(self.storage_dir, exist_ok=True)

        # 1. Generate parent/child chunks and embeddings up front, with no
        # transaction open.
        parent_chunks = TextChunker.chunk(text, chunk_size=1200, chunk_overlap=PARENT_CHUNK_OVERLAP)
        parent_payloads = []
        for p_idx, p_text in enumerate(parent_chunks):
            child_chunks = TextChunker.chunk(p_text, chunk_size=250, chunk_overlap=50)
            embeddings = embedding_engine.embed_chunks(child_chunks) if child_chunks else []
            child_payloads = [
                (c_text, np.array(embedding, dtype=np.float32).tobytes())
                for c_text, embedding in zip(child_chunks, embeddings, strict=True)
            ]
            parent_payloads.append((p_idx, p_text, child_payloads))

        storage_key, document_version = stage_source(self, filename, file_type, text, file_path)

        try:
            conn = self._connect()
        except Exception:
            discard_staged(self, storage_key, "staged-source")
            raise
        cursor = conn.cursor()

        try:
            # Overwrite only the existing row in the SAME scope (identity is
            # (claim_id, filename); a NULL claim_id is the global scope). Must
            # run against current DB state inside this transaction, i.e. after
            # embedding above. Taking the write lock before the lookup makes a second
            # upload of the same name wait and replace the first; without it both saw "no
            # such document" and the loser failed on the unique index.
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                "SELECT id, storage_key, effective_from, effective_to, superseded_by FROM documents "
                "WHERE filename = ? AND claim_id IS ?", (filename, claim_id))
            existing = cursor.fetchone()
            replaced_storage_key = None
            # A re-upload replaces the content, not the decision about when the document is in
            # force: a retired document stays retired until someone clears its dates.
            currency = (None, None, None)
            if existing:
                refuse_replacing_held(self, filename, claim_id)
                doc_id, replaced_storage_key, *currency = existing
                # Delete FTS index
                cursor.execute("DELETE FROM parent_chunks_fts WHERE rowid IN (SELECT id FROM parent_chunks WHERE document_id = ?)", (doc_id,))
                # Delete document (its versioned blob is deleted after commit, below)
                cursor.execute("DELETE FROM documents WHERE id = ?", (doc_id,))

            # Vectors of different lengths cannot be searched together, and search would leave
            # the odd ones out without a word.
            sizes = {len(emb_bytes) for _, _, children in parent_payloads for _, emb_bytes in children}
            stored = cursor.execute("SELECT length(embedding) FROM child_chunks "
                                    "GROUP BY 1 ORDER BY count(*) DESC LIMIT 1").fetchone()
            if len(sizes | set(stored or ())) > 1:
                raise ValueError(f"embedding dimension {max(sizes) // 4} does not match the stored vectors: "
                                 "a model of another dimension needs every document re-indexed")

            # Insert document
            uploaded_at = time.strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute(
                "INSERT INTO documents (filename, file_type, file_size, uploaded_at, claim_id, storage_key, document_version, "
                "effective_from, effective_to, superseded_by, embedding_model) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (filename, file_type, file_size, uploaded_at, claim_id, storage_key, document_version, *currency,
                 engine_model_id(embedding_engine))
            )
            doc_id = cursor.lastrowid

            # 2. Insert the already-computed parent/child chunks and embeddings.
            for p_idx, p_text, child_payloads in parent_payloads:
                cursor.execute(
                    "INSERT INTO parent_chunks (document_id, chunk_index, content) VALUES (?, ?, ?)",
                    (doc_id, p_idx, p_text)
                )
                p_id = cursor.lastrowid

                cursor.execute(
                    "INSERT INTO parent_chunks_fts (rowid, content) VALUES (?, ?)",
                    (p_id, p_text)
                )

                for c_text, emb_bytes in child_payloads:
                    cursor.execute(
                        "INSERT INTO child_chunks (parent_id, content, embedding) VALUES (?, ?, ?)",
                        (p_id, c_text, emb_bytes)
                    )

            if existing:
                with committing_under_holds(self, claim_id, f"replacing {filename!r}"):
                    conn.commit()
            else:
                conn.commit()
            self._invalidate_vector_cache()
        except Exception as e:
            conn.rollback()
            discard_staged(self, storage_key, "staged-source")
            raise e
        finally:
            conn.close()

        # Now that the new version is durably committed, delete the replaced
        # row's blob. A failure here must not fail the upload -- the new
        # document is already indexed and searchable.
        # Only an app-written `versions/<uuid>/<file>` key is unique to the
        # replaced row; a legacy row's plain file is left to the collector.
        if replaced_storage_key and replaced_storage_key.startswith("versions/"):
            discard_staged(self, replaced_storage_key, "replaced-version")

        return doc_id, len(parent_chunks)

    def delete_document(self, filename, claim_id=None, only_key=None):
        """Deletes the document in the given scope (claim_id, filename) and
        cascade deletes its chunks and FTS index.

        The physical file is removed only after the DB delete has durably
        committed -- the mirror image of the add_document ordering fix (see
        its docstring): a failed/rolled-back DB delete must never leave the
        physical file gone while the document is still indexed and
        searchable.

        With `only_key`, deletes only the version stored under that key (as
        `get_blob_key` gives it) and returns False for any other. Raises
        SourceCleanupError when the row is deleted and its source is not.
        """
        filename = safe_filename(filename)
        conn = self._connect()
        cursor = conn.cursor()
        try:
            # The source to remove is the one the deleted row names, read under the write lock: a
            # key looked up earlier may belong to a version an upload has since replaced.
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT id, storage_key FROM documents WHERE filename = ? AND claim_id IS ?", (filename, claim_id))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return False
            doc_id, storage_key = row
            source_key = storage_key or _blob_key(claim_id, filename)
            if only_key is not None and source_key != only_key:
                conn.rollback()
                return False
            # Delete FTS index first
            cursor.execute("""
                DELETE FROM parent_chunks_fts
                WHERE rowid IN (SELECT id FROM parent_chunks WHERE document_id = ?)
            """, (doc_id,))

            # Delete document (cascade will clean up parent_chunks and child_chunks)
            cursor.execute("DELETE FROM documents WHERE id = ?", (doc_id,))

            # Legacy (pre-scope) rows have no storage_key and share a plain
            # storage_dir/<filename> physical file by name -- before per-scope
            # identity, filename was globally unique so at most one row ever
            # owned it. New uploads always get a scoped (versioned)
            # storage_key, so only another surviving legacy row can still
            # reference that same plain file.
            keep_legacy_file = False
            if storage_key is None:
                cursor.execute(
                    "SELECT 1 FROM documents WHERE filename = ? AND storage_key IS NULL LIMIT 1",
                    (filename,),
                )
                keep_legacy_file = cursor.fetchone() is not None

            # Last, so that a hold placed during the delete still stops it. Raises; the delete rolls back.
            with committing_under_holds(self, claim_id, "delete"):
                conn.commit()
            self._invalidate_vector_cache()
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

        # Delete from storage only now that the DB is guaranteed to no longer
        # reference it.
        from backend.source_storage import SourceCleanupError, source_store
        try:
            if self.blob_store is not None or source_key.startswith("versions/"):
                source_store(self).delete(source_key)
            elif not keep_legacy_file:
                source_store(self).delete(filename)
        except Exception as exc:
            raise SourceCleanupError(f"the document is deleted but its source could not be removed "
                                     f"({type(exc).__name__})") from exc
        return True

    def compact(self):
        """Reclaims deleted rows' bytes from the SQLite file on disk.

        FTS5's `optimize` merges the b-tree segments so deleted content stops
        sitting in old shadow-table pages, and VACUUM then rewrites the whole
        file to drop freed pages entirely. VACUUM fails inside a transaction,
        so it runs on its own connection with nothing else open on it.
        """
        conn = self._connect()
        try:
            conn.execute("INSERT INTO parent_chunks_fts(parent_chunks_fts) VALUES('optimize')")
            conn.commit()
        finally:
            conn.close()

        conn = self._connect()
        try:
            conn.execute("VACUUM")
        finally:
            conn.close()

    def get_all_documents(self):
        """Returns list of all uploaded global reference documents (claim_id is NULL)."""
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute("SELECT filename, file_type, file_size, uploaded_at, effective_from, effective_to, superseded_by "
                       "FROM documents WHERE claim_id IS NULL ORDER BY uploaded_at DESC")
        rows = cursor.fetchall()
        conn.close()
        return [document_row(*r) for r in rows]

    def claim_document_summary(self):
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT claim_id, COUNT(*), MAX(uploaded_at) FROM documents "
                "WHERE claim_id IS NOT NULL GROUP BY claim_id ORDER BY claim_id"
            ).fetchall()
        finally:
            conn.close()
        return [{"claim_id": r[0], "documents": r[1], "newest_uploaded_at": r[2]} for r in rows]

    def embedding_model_counts(self):
        conn = self._connect()
        try:
            rows = conn.execute("SELECT embedding_model, COUNT(*) FROM documents GROUP BY embedding_model").fetchall()
        finally:
            conn.close()
        return {row[0]: row[1] for row in rows}

    def documents_embedded_by_other_than(self, model_id, *, include_unrecorded=False):
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id FROM documents WHERE (embedding_model IS NOT NULL AND embedding_model <> ?) "
                "OR (? AND embedding_model IS NULL) ORDER BY id", (model_id, 1 if include_unrecorded else 0)).fetchall()
        finally:
            conn.close()
        return [row[0] for row in rows]

    def reembed_document(self, document_id, embedding_engine) -> bool:
        conn = self._connect()
        try:
            chunks = conn.execute(
                "SELECT c.id, c.content, length(c.embedding) FROM child_chunks c "
                "JOIN parent_chunks p ON c.parent_id = p.id WHERE p.document_id = ? ORDER BY c.id", (document_id,)).fetchall()
            exists = conn.execute("SELECT 1 FROM documents WHERE id = ?", (document_id,)).fetchone()
        finally:
            conn.close()
        if not exists:
            return False
        # Embedding runs with no transaction open, as in add_document.
        vectors = [np.asarray(vector, dtype=np.float32)
                   for vector in (embedding_engine.embed_chunks([row[1] for row in chunks]) if chunks else [])]
        if len(vectors) != len(chunks):
            raise ValueError("the embedding engine returned a different number of vectors than chunks")
        for (_chunk_id, _content, stored_bytes), vector in zip(chunks, vectors, strict=True):
            if stored_bytes and vector.nbytes != stored_bytes:
                raise ValueError(f"embedding dimension {vector.shape[0]} does not match the stored "
                                 f"{stored_bytes // 4}: a model of another dimension needs every document re-indexed")
        conn = self._connect()
        try:
            cursor = conn.cursor()
            # The document may have been replaced or deleted while its text was being embedded:
            # every row must still be there, or nothing is written. This UPDATE on `documents`
            # is also what moves `vector_generation` (its trigger), so every other process
            # holding a cached matrix rebuilds it; keep it even if the model id is unchanged.
            unchanged = cursor.execute(
                "UPDATE documents SET embedding_model = ? WHERE id = ?",
                (engine_model_id(embedding_engine), document_id)).rowcount == 1
            for (chunk_id, content, _stored_bytes), vector in zip(chunks, vectors, strict=True):
                if not unchanged:
                    break
                unchanged = cursor.execute(
                    "UPDATE child_chunks SET embedding = ? WHERE id = ? AND content = ?",
                    (vector.tobytes(), chunk_id, content)).rowcount == 1
            if unchanged:
                unchanged = cursor.execute(
                    "SELECT COUNT(*) FROM child_chunks c JOIN parent_chunks p ON c.parent_id = p.id "
                    "WHERE p.document_id = ?", (document_id,)).fetchone()[0] == len(chunks)
            if not unchanged:
                conn.rollback()
                return False
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._invalidate_vector_cache()
        return True

    def stamp_embedding_model(self, model_id, *, recorded_as=None) -> int:
        conn = self._connect()
        try:
            count = conn.execute("UPDATE documents SET embedding_model = ? WHERE embedding_model IS ?",
                                 (model_id, recorded_as)).rowcount
            conn.commit()
        finally:
            conn.close()
        return count

    def get_claim_documents(self, claim_id):
        """Returns list of all documents attached to a specific claim."""
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute("SELECT filename, file_type, file_size, uploaded_at, effective_from, effective_to, superseded_by "
                       "FROM documents WHERE claim_id = ? ORDER BY uploaded_at DESC", (claim_id,))
        rows = cursor.fetchall()
        conn.close()
        return [document_row(*r) for r in rows]

    def claim_blob_keys(self, claim_id) -> dict:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT filename, storage_key FROM documents WHERE claim_id = ? "
                                "ORDER BY uploaded_at DESC", (claim_id,)).fetchall()
        finally:
            conn.close()
        return {filename: key or _blob_key(claim_id, filename) for filename, key in rows}

    def get_claim_chunks(self, claim_id, as_of=None):
        """Returns every parent chunk of a claim's own documents in force on `as_of` (a YYYY-MM-DD
        date, today by default), unranked.

        Claim dossiers are small (a handful of documents, 1-2 chunks each), so
        there's no need to compete them against global policy documents for a
        semantic-similarity slot -- a chunk specific to the active claim is
        always relevant context when that claim is the one being discussed.
        Semantic search scoped to a claim was found to sometimes rank a
        globally-similar policy document over the claim's own narrowly-worded
        receipt/report, silently dropping the one fact that actually answers
        a claim-specific question (multi-hop math queries especially).
        """
        as_of = clean_iso_date(as_of, "as_of") or today_iso()
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT p.content, d.filename, d.file_type, p.id, d.id, d.document_version
            FROM parent_chunks p
            JOIN documents d ON p.document_id = d.id
            WHERE d.claim_id = ?
              AND (d.effective_from IS NULL OR d.effective_from <= ?)
              AND (d.effective_to IS NULL OR d.effective_to > ?)
            ORDER BY d.filename, p.chunk_index
        """, (claim_id, as_of, as_of))
        rows = cursor.fetchall()
        conn.close()
        # score=1.0 is a sentinel meaning "guaranteed relevant by claim scope,"
        # not a real similarity score -- callers format/round this as a float,
        # so it must stay numeric, not None.
        return [
            {"content": content, "filename": filename, "file_type": file_type, "score": 1.0,
             "id": pid, "document_id": str(did), "document_version": version or "legacy-unversioned",
             "claim_id": claim_id}
            for content, filename, file_type, pid, did, version in rows
        ]

    def get_document_content(self, filename, claim_id=None):
        """Reconstructs a document's full text by joining its parent chunks in
        order. Backend-neutral replacement for app.py's old inline sqlite read
        (which could not work on a Postgres backend)."""
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT p.content
            FROM parent_chunks p
            JOIN documents d ON p.document_id = d.id
            WHERE d.filename = ? AND d.claim_id IS ?
            ORDER BY p.chunk_index ASC
        """, (filename, claim_id))
        rows = cursor.fetchall()
        conn.close()
        return join_overlapping_chunks(r[0] for r in rows)

    def get_document_metadata(self, filename, claim_id=None):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, claim_id, filename, storage_key, document_version FROM documents WHERE filename = ? AND claim_id IS ?",
                (safe_filename(filename), claim_id),
            ).fetchone()
            return {"document_id": str(row[0]), "claim_id": row[1], "filename": row[2], "storage_key": row[3], "document_version": row[4] or "legacy-unversioned"} if row else None
        finally:
            conn.close()

    def set_document_currency(self, filename, claim_id=None, *, effective_from=None, effective_to=None,
                              superseded_by=None):
        filename = safe_filename(filename)
        conn = self._connect()
        try:
            # The UPDATE trigger on `documents` bumps vector_generation, so every process
            # rebuilds its cache and the new dates take effect on its next search.
            updated = conn.execute(
                "UPDATE documents SET effective_from = ?, effective_to = ?, superseded_by = ? "
                "WHERE filename = ? AND claim_id IS ?",
                (effective_from, effective_to, superseded_by, filename, claim_id)).rowcount
            conn.commit()
            if not updated:
                return None
            row = conn.execute(
                "SELECT filename, file_type, file_size, uploaded_at, effective_from, effective_to, superseded_by "
                "FROM documents WHERE filename = ? AND claim_id IS ?", (filename, claim_id)).fetchone()
        finally:
            conn.close()
        self._invalidate_vector_cache()
        return document_row(*row)

    def get_blob_key(self, filename, claim_id=None):
        metadata = self.get_document_metadata(filename, claim_id)
        if metadata is None:
            return None
        return metadata["storage_key"] or _blob_key(metadata["claim_id"], filename)


    @timed("retrieval")
    def search_similarity(self, query_embedding, query_text, claim_id=None, reranking_engine=None, top_k=15, use_fts=True, candidate_pool=50, as_of=None):
        """Computes hybrid similarity (Vector + FTS5) with RRF and optional Cross-Encoder reranking scoped by claim_id.

        use_fts=False skips keyword search/RRF entirely and returns pure vector-only
        results, used by the eval harness to produce a naive baseline for comparison.

        Documents not in force on `as_of` (a YYYY-MM-DD date, today by default) are left out of
        both legs: a retired or not-yet-effective document can never be a source.
        """
        as_of = clean_iso_date(as_of, "as_of") or today_iso()
        conn = self._connect()
        cursor = conn.cursor()

        # --- 1. Vector Search (Child Chunks) Scoped by claim_id ---
        cache = self._get_vector_cache(conn)
        matrix = cache["matrix"]

        vector_ranked = []
        if matrix.shape[0] > 0:
            query = np.array(query_embedding, dtype=np.float32)
            if query.shape != matrix.shape[1:]:
                conn.close()
                raise ValueError(f"query vector has {query.size} dimensions, the stored vectors have "
                                 f"{matrix.shape[1]}: the documents need re-indexing with this model")
            # Mask to global docs plus (optionally) the active claim's docs.
            mask = cache["global_mask"]
            if claim_id is not None:
                mask = mask | (cache["claim_ids"] == claim_id)
            if cache["dated"]:
                starts, ends = cache["effective_from"], cache["effective_to"]
                mask = mask & ((starts == "") | (starts <= as_of)) & ((ends == "") | (ends > as_of))

            selected = np.where(mask)[0]
            if selected.size > 0:
                query_norm = np.linalg.norm(query)
                query = query / (query_norm if query_norm != 0 else 1.0)

                # Both matrix rows and query are unit vectors → dot == cosine.
                similarities = matrix[selected] @ query

                parent_contents = cache["parent_contents"]
                parent_content_idx = cache["parent_content_idx"]
                filenames = cache["filenames"]
                file_types = cache["file_types"]
                parent_ids = cache["parent_ids"]

                # Map parent ID to maximum child score
                parent_best_scores = {}
                parent_metadata = {}
                for local_idx, global_idx in enumerate(selected):
                    p_id = parent_ids[global_idx]
                    score = float(similarities[local_idx])
                    if p_id not in parent_best_scores or score > parent_best_scores[p_id]:
                        parent_best_scores[p_id] = score
                        parent_metadata[p_id] = {
                            "content": parent_contents[parent_content_idx[global_idx]],
                            "filename": filenames[global_idx],
                            "file_type": file_types[global_idx],
                            "document_id": cache["document_ids"][global_idx],
                            "document_version": cache["document_versions"][global_idx],
                            "claim_id": cache["claim_ids"][global_idx]
                        }

                # Compile vector results
                for p_id, score in parent_best_scores.items():
                    meta = parent_metadata[p_id]
                    vector_ranked.append({
                        **meta,
                        "id": p_id,
                        "content": meta["content"],
                        "filename": meta["filename"],
                        "file_type": meta["file_type"],
                        "score": score
                    })
                vector_ranked.sort(key=lambda x: x["score"], reverse=True)

        # --- 2. Keyword Search (FTS5 on Parent Chunks) Scoped by claim_id ---
        fts_ranked = []
        # Quoted, OR'ed content terms; see fts_match_query.
        clean_query = fts_match_query(query_text)
        if use_fts and clean_query:
            try:
                # ORDER BY rank (bm25) is load-bearing: RRF below scores each
                # list by rank position, and without it FTS5 returns rows in
                # rowid (insertion) order -- arbitrary ranks for fusion, and
                # LIMIT truncating by age rather than relevance.
                cursor.execute("""
                    SELECT p.content, d.filename, d.file_type, p.id, d.id, d.document_version, d.claim_id
                    FROM parent_chunks p
                    JOIN documents d ON p.document_id = d.id
                    JOIN parent_chunks_fts f ON p.id = f.rowid
                    WHERE (d.claim_id IS NULL OR d.claim_id = ?)
                      AND (d.effective_from IS NULL OR d.effective_from <= ?)
                      AND (d.effective_to IS NULL OR d.effective_to > ?)
                      AND parent_chunks_fts MATCH ?
                    ORDER BY rank
                    LIMIT 40
                """, (claim_id, as_of, as_of, clean_query))
                fts_rows = cursor.fetchall()

                for content, filename, file_type, p_id, doc_id, version, fts_claim_id in fts_rows:
                    fts_ranked.append({
                        "id": p_id, "document_id": str(doc_id), "document_version": version or "legacy-unversioned",
                        "content": content,
                        "filename": filename,
                        "file_type": file_type,
                        "claim_id": fts_claim_id,
                        "score": 0.0
                    })
            except sqlite3.OperationalError:
                # FTS is unavailable or rejected the query: rank on the vector results alone.
                pass

        conn.close()

        # --- 3. Reciprocal Rank Fusion (RRF) ---
        k_const = 60
        rrf_scores = {}
        parent_info = {}

        for rank, item in enumerate(vector_ranked):
            p_id = item["id"]
            rrf_scores[p_id] = rrf_scores.get(p_id, 0.0) + (1.0 / (k_const + rank + 1))
            parent_info[p_id] = item

        for rank, item in enumerate(fts_ranked):
            p_id = item["id"]
            rrf_scores[p_id] = rrf_scores.get(p_id, 0.0) + (1.0 / (k_const + rank + 1))
            parent_info[p_id] = item

        fused_results = []
        for p_id, score in rrf_scores.items():
            meta = parent_info[p_id]
            fused_results.append({
                **meta,
                "id": p_id,
                "content": meta["content"],
                "filename": meta["filename"],
                "file_type": meta["file_type"],
                "score": score
            })

        fused_results.sort(key=lambda x: x["score"], reverse=True)
        # Bound reranking work by the configured candidate pool.
        top_candidates = fused_results[:candidate_pool]

        # --- 4. Cross-Encoder Reranking ---
        if reranking_engine and use_fts and claim_id is not None:
            # vector_ranked holds every in-scope parent, best first.
            claim_ranked = [r for r in vector_ranked if r.get("claim_id") == claim_id]
            top_candidates = add_claim_candidates(top_candidates, claim_ranked)
        if reranking_engine and top_candidates:
            with stage("rerank"):
                reranked = reranking_engine.rerank(query_text, top_candidates, top_k=len(top_candidates))
            for item in reranked:
                item["score"] = item["rerank_score"]
            if not use_fts:
                return reranked[:top_k]
            return pin_named_documents(query_text, reranked, top_k)

        if not use_fts:
            return top_candidates[:top_k]
        return pin_named_documents(query_text, top_candidates, top_k)
