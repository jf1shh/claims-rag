"""The Prometheus alert rules (deploy/monitoring/) stay tied to the application.

`promtool` checks the syntax and runs the rule unit tests in CI (the `alert-rules` job). These
tests cover what promtool cannot know: that every metric a rule names is one this application
exports, that label values exist in code, that each runbook link lands on a real section, and
that the expected alerts in the promtool test file are copies of the rules.
"""

import re
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

RULES = REPO_ROOT / "deploy" / "monitoring" / "prometheus-alerts.yml"
RULE_TESTS = REPO_ROOT / "deploy" / "monitoring" / "prometheus-alerts.test.yml"
RUNBOOK = REPO_ROOT / "docs" / "operations" / "incident-runbook.md"
SEVERITIES = {"page", "ticket"}


def _rules() -> list[dict]:
    document = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    return [rule for group in document["groups"] for rule in group["rules"]]


class _Worker:
    def stats(self):
        from backend.ingestion_worker import STATS_FIELDS

        return {field: 0 for field in STATS_FIELDS}


class _Reranker:
    def stats(self):
        return {"submitted_requests": 0, "dispatched_batches": 0, "overload_rejections": 0, "batch_failures": 0}


class _Pooled:
    vector_search_mode = "hnsw"
    hnsw_exact_fallbacks = 0
    _pool = None


class _Limiter:
    fallback_checks = 0


class _Runtime:
    """Every optional component present, so every gauge the application can export is registered."""

    _ingestion_worker = _Worker()
    _reranker = _Reranker()
    _rate_limiter = _Limiter()
    _state_pool = _Pooled()
    vector_store = _Pooled()


def _exported_names() -> set[str]:
    """Sample names a scrape can contain: counters with `_total`, histograms with their suffixes."""
    from backend.metrics import Metrics, register_runtime_gauges

    metrics = Metrics()
    register_runtime_gauges(metrics, _Runtime())
    metrics.observe_http("GET", "/api/claims", 200, 0.1)
    metrics.observe_stage("retrieval", 0.1)
    metrics.count_audited_action("chat", {"outcome": "completed", "guard_action": "none"})
    metrics.count_rejection("capacity")
    return {sample.name for family in metrics.registry.collect() for sample in family.samples}


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^a-z0-9 -]", "", heading.strip().lower()).replace(" ", "-")


def test_given_the_rule_file_then_every_rule_has_what_an_on_call_person_needs():
    rules = _rules()
    names = [rule["alert"] for rule in rules]

    assert len(names) == len(set(names)) and len(names) >= 12
    for rule in rules:
        assert rule["alert"].startswith("ClaimsRAG"), rule["alert"]
        assert rule["labels"]["severity"] in SEVERITIES, rule["alert"]
        assert set(rule["annotations"]) == {"summary", "description", "runbook"}, rule["alert"]
        assert "{{" not in str(rule["annotations"]), "annotations stay static: no request data, and the tests compare them"
        assert set(rule) <= {"alert", "expr", "for", "labels", "annotations"}, rule["alert"]


def test_given_a_rule_then_every_metric_it_names_is_exported_by_the_application():
    exported = _exported_names()

    for rule in _rules():
        named = set(re.findall(r"\b(?:claimsrag_[a-z0-9_]+|up)\b", rule["expr"]))
        assert named, rule["alert"]
        unknown = named - exported - {"up"}
        assert not unknown, f"{rule['alert']} names metrics the application does not export: {sorted(unknown)}"


def test_given_a_rule_then_the_label_values_it_selects_exist_in_code():
    from backend.ingestion_worker import STATS_FIELDS

    api = (REPO_ROOT / "backend" / "api.py").read_text(encoding="utf-8")
    text = RULES.read_text(encoding="utf-8")

    for reason in re.findall(r'reason="([a-z_]+)"', text):
        assert f'"{reason}"' in api, f"no rejection reason {reason!r} in backend/api.py"
    for outcomes in re.findall(r'outcome=~?"([a-z_|]+)"', text):
        for outcome in outcomes.split("|"):
            assert f'"{outcome}"' in api or outcome == "error", f"no outcome {outcome!r} in backend/api.py"
    for route in re.findall(r'route="([^"]+)"', text):
        assert f'"{route}"' in api, f"no route {route!r} in backend/api.py"
    assert {"poll_failures", "dead_lettered"} <= set(STATS_FIELDS)


def test_given_a_runbook_link_then_the_section_exists():
    headings = {_slug(line.lstrip("#")) for line in RUNBOOK.read_text(encoding="utf-8").splitlines()
                if line.startswith("## ")}

    for rule in _rules():
        path, _, anchor = rule["annotations"]["runbook"].partition("#")
        assert path == "docs/operations/incident-runbook.md", rule["alert"]
        assert anchor in headings, f"{rule['alert']} links to a section that does not exist: #{anchor}"


def test_given_the_promtool_test_file_then_each_expected_alert_is_a_copy_of_its_rule():
    rules = {rule["alert"]: rule for rule in _rules()}
    document = yaml.safe_load(RULE_TESTS.read_text(encoding="utf-8"))

    assert document["rule_files"] == ["prometheus-alerts.yml"]
    firing, quiet = set(), set()
    for group in document["tests"]:
        for series in group["input_series"]:
            name = re.match(r"[a-z_]+", series["series"]).group(0)
            assert name == "up" or name in _exported_names(), f"{group['name']}: unknown series {name}"
        for case in group["alert_rule_test"]:
            rule = rules[case["alertname"]]
            (firing if case["exp_alerts"] else quiet).add(case["alertname"])
            for expected in case["exp_alerts"]:
                assert expected["exp_annotations"] == rule["annotations"], case["alertname"]
                assert expected["exp_labels"]["severity"] == rule["labels"]["severity"], case["alertname"]
    assert firing <= quiet, "every alert tested as firing is also tested as not firing"
    paging = {name for name, rule in rules.items() if rule["labels"]["severity"] == "page"}
    assert len(firing & paging) >= 5


@pytest.mark.parametrize("heading, anchor", [
    ("The API is down or failing", "the-api-is-down-or-failing"),
    ("A credential leaked (API key, token, database password)", "a-credential-leaked-api-key-token-database-password"),
])
def test_given_a_heading_then_the_anchor_matches_githubs(heading, anchor):
    assert _slug(heading) == anchor
