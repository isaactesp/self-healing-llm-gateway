"""The dashboard is only a file, so nothing else would notice that a metric was renamed."""

import json
import re
from pathlib import Path

import promql_parser
import pytest
import yaml
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from gateway.app import create_app
from gateway.providers import ErrorKind, SimulatedProvider

ROOT = Path(__file__).parent.parent
GRAFANA = ROOT / "monitoring" / "grafana"
DASHBOARD = json.loads((GRAFANA / "dashboards" / "gateway.json").read_text())
TARGETS = [
    pytest.param(target, id=panel["title"])
    for panel in DASHBOARD["panels"]
    for target in panel["targets"]
]


@pytest.fixture
def exported(monkeypatch, redis, metadata_headers) -> dict[str, set[str]]:
    """The labels of every metric, after a request that was rerouted."""
    monkeypatch.setenv("GATEWAY_CHAOS_ENABLED", "true")
    providers = [
        SimulatedProvider("openai", "gpt-5.4-mini"),
        SimulatedProvider("anthropic", "claude-haiku-5-5"),
    ]
    providers[0].failure = ErrorKind.SERVER_ERROR
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    with TestClient(create_app(providers, redis)) as client:
        client.post("/v1/chat/completions", json=body, headers=metadata_headers)
        text = client.get("/metrics").text
    return {
        sample.name: set(sample.labels)
        for family in text_string_to_metric_families(text)
        for sample in family.samples
    }


@pytest.mark.parametrize("target", TARGETS)
def test_queries_are_valid_and_use_metrics_that_exist(target, exported):
    query = target["expr"]
    # Grafana replaces its variables before Prometheus sees them.
    promql_parser.parse(query.replace("$__rate_interval", "20s"))

    metrics = re.findall(r"gateway_\w+", query)
    assert metrics
    groups = re.findall(r"by \(([^)]*)\)", query)
    used = {label.strip() for group in groups for label in group.split(",")}
    filtered = set(re.findall(r"(\w+)=", query))
    for metric in metrics:
        assert used | filtered <= exported[metric]
    assert set(re.findall(r"{{(\w+)}}", target["legendFormat"])) == used


def test_every_query_goes_to_the_provisioned_data_source():
    path = GRAFANA / "provisioning" / "datasources" / "prometheus.yaml"
    source = yaml.safe_load(path.read_text())["datasources"][0]
    scrape = yaml.safe_load((ROOT / "monitoring" / "prometheus.yml").read_text())["global"]

    for panel in DASHBOARD["panels"]:
        for target in panel["targets"]:
            assert target["datasource"]["uid"] == source["uid"]
    # $__rate_interval is too short to hold two samples if these do not agree.
    assert source["jsonData"]["timeInterval"] == scrape["scrape_interval"]


def test_the_containers_find_the_files_that_they_mount():
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    mounts = dict(
        volume.split(":")[:2]
        for service in services.values()
        for volume in service["volumes"]
        if volume.startswith("./")
    )
    provider = yaml.safe_load(
        (GRAFANA / "provisioning" / "dashboards" / "gateway.yaml").read_text()
    )["providers"][0]

    assert all((ROOT / source).exists() for source in mounts)
    assert mounts["./monitoring/grafana/dashboards"] == provider["options"]["path"]
