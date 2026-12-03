"""Check the committed dataset fixtures; no model, tools, or network."""

import calendar
import json
from pathlib import Path
import re

import pytest


DATASETS = Path(__file__).resolve().parents[1] / "eval_harness/v2/platform/datasets"


@pytest.fixture
def manifest():
    return json.loads((DATASETS / "dev_expansion/cold_start.json").read_text(encoding="utf-8"))


def test_cold_start_contains_two_pinned_and_attributed_dev_fixtures(manifest):
    assert manifest["schema_version"] == 1
    assert manifest["layer"] == "dev_expansion"
    expected = [
        ("dev-cold-leap-year-v1", "python_function", "exercism/problem-specifications"),
        ("dev-cold-triangle-call-v1", "function_call", "ShishirPatil/gorilla"),
    ]
    assert [
        (sample["id"], sample["kind"], sample["provenance"]["repository"])
        for sample in manifest["samples"]
    ] == expected
    for sample, license_id in zip(manifest["samples"], ("MIT", "Apache-2.0"), strict=True):
        assert set(sample) == {"id", "kind", "prompt", "inputs", "checks", "provenance"}
        assert sample["prompt"]
        provenance = sample["provenance"]
        assert re.fullmatch(r"[0-9a-f]{40}", provenance["commit"])
        assert provenance["license"] == license_id
        assert provenance["license_path"] == "LICENSE"
        assert all(provenance[field] for field in ("source_path", "attribution", "adaptation"))


def test_gregorian_fixture_checks_all_four_rule_classes(manifest):
    coding = manifest["samples"][0]
    assert coding["inputs"] == {"entrypoint": "is_leap"}
    assert coding["checks"]["mode"] == "exact_boolean_returns"
    cases = coding["checks"]["cases"]
    assert len(cases) == 4
    rule_classes = set()
    for case in cases:
        year, = case["args"]
        assert type(year) is int and 1 <= year <= 9999
        assert case["expected"] is calendar.isleap(year)
        rule_classes.add((year % 4 == 0, year % 100 == 0, year % 400 == 0))
    assert rule_classes == {
        (False, False, False),
        (True, False, False),
        (True, True, False),
        (True, True, True),
    }


def test_function_call_fixture_selects_one_tool_with_exact_arguments(manifest):
    function_call = manifest["samples"][1]
    tools = {tool["name"]: tool["parameters"] for tool in function_call["inputs"]["tools"]}
    assert set(tools) == {"triangle_area", "rectangle_area"}
    assert len(function_call["inputs"]["tools"]) == 2
    assert function_call["checks"]["mode"] == "exact_call_sequence"
    call, = function_call["checks"]["expected_calls"]
    assert call == {
        "name": "triangle_area",
        "arguments": {"base_m": 12, "altitude_m": 7},
    }
    parameters = tools[call["name"]]
    assert parameters["additionalProperties"] is False
    assert set(call["arguments"]) == set(parameters["required"]) == set(parameters["properties"])
    for key, value in call["arguments"].items():
        assert parameters["properties"][key]["type"] == "integer" and type(value) is int
    assert function_call["provenance"]["upstream_case_id"] == "simple_python_0"


@pytest.mark.parametrize("layer", ["test_holdout", "live_smoke"])
def test_restricted_layer_is_policy_only(layer):
    assert [path.name for path in (DATASETS / layer).iterdir()] == ["README.md"]
    assert (DATASETS / layer / "README.md").is_file()
