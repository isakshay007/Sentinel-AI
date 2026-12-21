"""The live evaluation's scenarios point at real faults and services."""

from __future__ import annotations

import pytest

from backend import telemetry
from evaluation import live_eval
from faults import catalog


def test_every_scenario_runs_a_known_fault_on_a_watched_service() -> None:
    for scenario in live_eval.LIVE_SCENARIOS:
        fault = catalog.get(scenario["fault"])
        assert scenario["target"] == fault.target
        assert fault.target in scenario["services"]
        assert set(scenario["services"]) <= set(telemetry.SERVICES)


def test_scenarios_cover_the_v1_fault_types_and_a_bad_deploy() -> None:
    names = {s["name"] for s in live_eval.LIVE_SCENARIOS}
    v1 = {f.v1 for f in catalog.FAULTS if f.v1}
    assert v1 | {"bad_deployment"} == names


def test_v1_scenarios_use_the_fault_mapped_to_them() -> None:
    for scenario in live_eval.LIVE_SCENARIOS:
        fault = catalog.get(scenario["fault"])
        if fault.v1:
            assert fault.v1 == scenario["name"]


@pytest.mark.anyio
async def test_offline_eval_scenarios_name_real_faults_services_and_tools() -> None:
    pytest.importorskip("deepeval", reason="needs the eval dependency group (uv sync --group eval)")
    from evaluation import eval_pipeline
    from mcp_servers import alert_server, k8s_server, logs_server, metrics_server

    served = set()
    for server in (alert_server, k8s_server, logs_server, metrics_server):
        served |= {t.name for t in await server.mcp.list_tools()}
    for config in eval_pipeline.SCENARIO_TEST_CASES.values():
        assert catalog.get(config["fault"]).target == config["service"]
        expected = (
            config["watcher_expected_tools"]
            + config["diagnostician_expected_tools"]
            + config["executor_expected_tools"]
        )
        assert {t.name for t in expected} <= served
