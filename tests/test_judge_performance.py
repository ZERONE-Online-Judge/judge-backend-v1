import json

import pytest

from app.services import judge_performance as performance
from app.services import verification_agent as agent
from app.services import verification_agent_tools as caps
from test_verification_agent import agent_context, queued, call
from test_verification_ai import context


def test_reference_preserves_raw_maxima_and_separates_vm_and_submission_limits():
    reference = performance.reference()
    config = reference["environment"]
    assert config["host"]["cpu_sockets"] == 2
    assert config["host"]["memory_capacity_gb"] == 256
    assert config["host"]["memory_effective_rate_mt_s"] == 2933
    assert config["vm"]["planned_count"] == 12
    assert config["vm"]["vcpus_per_agent"] == 4
    assert config["vm"]["memory_gib_per_agent"] == 14
    assert config["vm"]["submission_slots_per_agent"] == 1
    assert config["runtime_verification"]["runtime_probe_nodes"] == 1
    assert config["agent_configuration"]["max_parallel_testcases_per_agent"] == 3
    assert config["vm"]["physical_cores_per_agent"] == 4
    assert config["vm"]["max_parallel_testcases"] == 36
    assert config["runtime_verification"]["agent_version"] == "0.4.2"
    assert len(config["runtime_verification"]["versions"]) == 22
    assert config["measurement_configuration"]["agent_version"] == "0.4.0"
    raw = json.loads((performance.DATA / "judge_tle_benchmark.json").read_text())
    assert len(raw["cases"]) == 88
    assert reference["benchmark"]["runtime_metric"] == "isolate_cpu_time_ms"
    assert reference["benchmark"]["clock_policy"]["target_mhz"] == 2000
    assert sum(r["testcases"] for c in raw["cases"] for r in c["runs"]) == 264
    for case, published in zip(raw["cases"], reference["benchmark"]["cases"]):
        runs = case["runs"]
        assert len(runs) == 3
        assert all(r["status"] == "accepted" and r["other_jobs_observed"] == 0 for r in runs)
        assert published["runtimeMs"]["max"] == max(r["runtime_ms"] for r in runs)
        assert case["serialMaxMs"] == max(r["runtime_ms"] for r in runs if r["condition"] == "serial")
        assert all(r["condition"] == "serial" for r in runs)
        assert "loadMaxMs" not in case
    config["vm"]["planned_count"] = 100
    assert performance.reference()["environment"]["vm"]["planned_count"] == 12


def test_estimates_use_operation_specific_maximum_and_explicit_margin():
    raw = json.loads((performance.DATA / "judge_tle_benchmark.json").read_text())
    for c in raw["cases"]:
        estimate = performance.estimate(c["language"], "linear", c["iterations"], 1, c["profile"], 2, 1)
        assert estimate["planning_budget_ms"] == c["runtimeMs"]["max"] * 2
        assert estimate["scaled_observed_max_ms"] == c["runtimeMs"]["max"]
        assert estimate["kind"] == "conservative_budget_not_worst_case_bound"
        assert estimate["reference_runtime_metric"] == "isolate_cpu_time_ms"
        assert estimate["reference_clock_policy"]["target_mhz"] == 2000
        assert "verdict" not in estimate
        assert not estimate["extrapolated"]
    legacy = performance.estimate("cpp17", "quadratic", 10000, 1)
    matching = [c for c in raw["cases"] if c["language"] == "cpp17" and c["profile"] != "search"]
    worst = max(matching, key=lambda c: c["runtimeMs"]["max"]/c["iterations"])
    assert legacy["profile"] == worst["profile"]
    assert legacy["estimated_iterations"] == 100000000
    assert legacy["planning_budget_ms"] == round(worst["runtimeMs"]["max"] * (100000000 / worst["iterations"]) * 2, 6)
    assert performance.estimate("c99", "pairs", 10000, 1)["estimated_iterations"] == 49995000
    assert performance.estimate("c99", "pairs", 1, 1)["planning_budget_ms"] == 0
    assert performance.estimate("c99", "n_log_n", 1, 1)["estimated_iterations"] == 0
    assert performance.estimate("c99", "n_log_n", 3, 1)["estimated_iterations"] == 6
    assert performance.estimate("c99", "cubic", 100, 2, "memory", 3, 5)["estimated_iterations"] == 10000000
    assert performance.estimate("c99", "linear", 100000001, 1, "memory")["extrapolated"]


@pytest.mark.parametrize("profile,complexity", [("search", "n_log_n"), ("search", "quadratic"), ("invalid", "linear"), ("memory", "invalid")])
def test_search_call_cost_cannot_be_multiplied_by_log_again(profile, complexity):
    with pytest.raises(ValueError):
        performance.estimate("cpp17", complexity, 1000, 1, profile)


@pytest.mark.parametrize("factor,instances", [(0, 1), (11, 1), (float("nan"), 1), (True, 1), (2, 0), (2, 1.5), (2, True), (2, 1000001)])
def test_estimate_validates_margin_and_input_batches(factor, instances):
    with pytest.raises(ValueError):
        performance.estimate("cpp17", "linear", 1000, 1, "memory", factor, instances)


@pytest.mark.parametrize(
    "n,work",
    [
        (True, 1),
        (1.5, 1),
        (0, 1),
        (10**10, 1),
        (100, float("nan")),
        (100, float("inf")),
        (100, True),
        (100, 0),
        (100, 1001),
    ],
)
def test_estimate_rejects_invalid_or_unbounded_input(n, work):
    with pytest.raises(ValueError):
        performance.estimate("cpp17", "linear", n, work)


def test_registered_tools_expose_context_without_changing_problem_limits(agent_context):
    _, row, context_data, state = queued(agent_context)
    original_problem = dict(context_data["problem"])
    result = agent.handle_tool(row, context_data, state, call("inspect_judge"))
    assert result["time_limit_ms"] == original_problem["time_limit_ms"]
    assert result["memory_limit_mb"] == original_problem["memory_limit_mb"]
    assert result["active_agents"] == 0
    assert result["active_submission_slots"] == 0
    assert result["performance_reference"]["environment"]["vm"]["planned_count"] == 12
    assert result["performance_evidence_file"] == "judge-performance"
    estimate = agent.handle_tool(row, context_data, state, call(
        "estimate_runtime",language="cpp17",complexity="quadratic",n=10000,work_per_step=1))
    assert estimate["historical_measurement"] is False
    assert estimate["planning_budget_ms"] > 0
    assert context_data["problem"] == original_problem
    for mode in ({}, {"task_goal": "TLE를 검증해줘"}):
        assert "estimate_runtime" in {t["name"] for t in agent.tools_for(mode)}
        assert "inspect_judge" in agent.instructions(mode)
        assert "run_code" in agent.instructions(mode)
    files = caps.make_manifest(context_data, row.evidence, state["references"])
    assert files["judge-performance"]["read_only"]
    assert "benchmark" in json.loads(files["judge-performance"]["text"])


def test_current_calibration_covers22_and_preserves_historical_file():
    raw = json.loads((performance.DATA / "judge_tle_benchmark.json").read_text())
    active = performance.reference()["environment"]["runtime_verification"]["active_languages"]
    for language in active:
        for profile in ("modulo", "dependent", "memory", "search"):
            result = performance.estimate(language, "linear", 1000, 1, profile)
            assert result["language"] == language
            assert result["reference_source"].startswith("https://contest.zoj.kr/guides/")
    assert {c["language"] for c in raw["cases"]} == set(active)
    assert len(active) == 22
    historical = json.loads((performance.DATA / "judge_tle_benchmark_legacy_20261204.json").read_text())
    assert len(historical["cases"]) == 28
    assert historical.get("catalog_digest") != raw["catalog_digest"]
    assert raw["evidence"]["exactTimingCoverage"]["complete"]
    assert raw["evidence"]["nativeRawIsolateEvidence"]["complete"]
