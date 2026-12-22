"""Which model judges an evaluation run, kept apart from the model that wrote the answers.

Until 2026-12-04 the judge was whatever model the local server had loaded, which is also
the model that generated the answers: every reported faithfulness and correctness score was
a model grading its own work. These settings name the judge separately:

  EVAL_JUDGE_MODEL       the judge's model id. Default: the generator's model (the old
                         behaviour, recorded as `judge_is_generator: true`).
  EVAL_JUDGE_BASE_URL    an OpenAI-compatible endpoint for the judge. Default: the local
                         server the generator runs on.
  EVAL_JUDGE_API_KEY     its key, if it needs one. Read from the environment only; never
                         written to a results file or printed.
  EVAL_JUDGE_REPEATS     judge every answer this many times (1 to 10, default 1) and record
                         the mean and the spread, which measures the judge's own noise.
  EVAL_JUDGE_DISABLE_THINKING
                         set to 1 for Gemma on Lemonade. By default the judge uses its
                         own chat template settings.
  EVAL_JUDGE_ALLOW_REMOTE=synthetic-corpus-only
                         required when the judge endpoint is not on this machine: the judge
                         is sent the questions, the retrieved passages and the answers, so a
                         remote judge may only ever see the synthetic corpus.

On one GPU a second, larger model usually cannot be loaded next to the generator. Run the
evaluation in two stages instead (`run_eval.py --stage answers`, swap the model, then
`--stage judge`): see docs/operations/evaluation-runs.md.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "http://127.0.0.1:13305/v1"
REMOTE_ACKNOWLEDGEMENT = "synthetic-corpus-only"
MAX_REPEATS = 10


class JudgeConfigError(ValueError):
    """The judge settings cannot be used as given."""


@dataclass(frozen=True)
class JudgeConfig:
    base_url: str
    model: str
    repeats: int = 1
    local: bool = True
    api_key: str = field(default="not-needed", repr=False)
    disable_thinking: bool = False

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or ""

    def provenance(self, generator_model: str | None) -> dict:
        """What a results file records about the judge. Never the key, never the URL's path or query."""
        record = {
            "generator_model": generator_model,
            "judge_model": self.model,
            "judge_host": self.host,
            "judge_local": self.local,
            "judge_is_generator": bool(generator_model) and self.model == generator_model,
            "judge_repeats": self.repeats,
        }
        if self.disable_thinking:
            record["judge_disable_thinking"] = True
        return record


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _clean_base_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise JudgeConfigError("EVAL_JUDGE_BASE_URL must be an http or https URL")
    if parts.username or parts.password:
        raise JudgeConfigError("EVAL_JUDGE_BASE_URL must not carry credentials; use EVAL_JUDGE_API_KEY")
    if parts.query or parts.fragment:
        raise JudgeConfigError("EVAL_JUDGE_BASE_URL must not carry a query string")
    return value.rstrip("/")


def resolve_judge(environ: Mapping[str, str], *, generator_model: str | None,
                  generator_base_url: str = DEFAULT_BASE_URL, require_separate: bool = False) -> JudgeConfig:
    """Reads the judge settings. Raises `JudgeConfigError` rather than guessing."""
    base_url = _clean_base_url((environ.get("EVAL_JUDGE_BASE_URL") or generator_base_url).strip())
    model = (environ.get("EVAL_JUDGE_MODEL") or generator_model or "").strip()
    if not model:
        raise JudgeConfigError("no judge model: set EVAL_JUDGE_MODEL (the answers file names no generator model)")
    api_key = (environ.get("EVAL_JUDGE_API_KEY") or "").strip()

    raw_repeats = (environ.get("EVAL_JUDGE_REPEATS") or "1").strip()
    if not raw_repeats.isdigit() or not 1 <= int(raw_repeats) <= MAX_REPEATS:
        raise JudgeConfigError(f"EVAL_JUDGE_REPEATS must be a whole number from 1 to {MAX_REPEATS}")

    raw_disable_thinking = (environ.get("EVAL_JUDGE_DISABLE_THINKING") or "").strip().lower()
    if raw_disable_thinking not in {"", "0", "1", "false", "true"}:
        raise JudgeConfigError("EVAL_JUDGE_DISABLE_THINKING must be 1, 0, true or false")

    parts = urlsplit(base_url)
    local = is_loopback(parts.hostname or "")
    if not local:
        if (environ.get("EVAL_JUDGE_ALLOW_REMOTE") or "").strip() != REMOTE_ACKNOWLEDGEMENT:
            raise JudgeConfigError(
                f"the judge endpoint ({parts.hostname}) is not on this machine. It would be sent the questions, "
                "the retrieved passages and the answers. If the corpus is the synthetic one, set "
                f"EVAL_JUDGE_ALLOW_REMOTE={REMOTE_ACKNOWLEDGEMENT}. Never point a remote judge at real claim documents."
            )
        if api_key and parts.scheme != "https":
            raise JudgeConfigError("EVAL_JUDGE_API_KEY would be sent unencrypted: a remote judge endpoint must be https")

    if require_separate and generator_model and model == generator_model:
        raise JudgeConfigError(
            f"the judge is the model that wrote the answers ({model}). Set EVAL_JUDGE_MODEL to a different model, "
            "or drop --require-separate-judge to record a self-graded run."
        )
    return JudgeConfig(base_url=base_url, model=model, repeats=int(raw_repeats), local=local,
                       api_key=api_key or "not-needed", disable_thinking=raw_disable_thinking in {"1", "true"})
