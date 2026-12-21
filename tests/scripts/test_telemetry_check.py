import datetime as dt
import urllib.parse

from scripts.telemetry_check import (
    Watch,
    burn_filter,
    latest_value,
    pages,
    prom_rows,
    promql_url,
)

SLO = "projects/123/services/otel-demo/serviceLevelObjectives/s5-cart"


def test_promql_url_targets_managed_prometheus_and_encodes_the_query() -> None:
    url = promql_url("p", 'count({__name__=~"k8s_.+"})')
    base, query = url.split("?")
    assert base == "https://monitoring.googleapis.com/v1/projects/p/location/global/prometheus/api/v1/query"
    assert urllib.parse.parse_qs(query)["query"] == ['count({__name__=~"k8s_.+"})']


def test_prom_rows_reads_labels_and_values() -> None:
    resp = {"data": {"result": [{"metric": {"job": "opentelemetry-demo/cart"}, "value": [1.0, "42"]}]}}
    assert prom_rows(resp) == [({"job": "opentelemetry-demo/cart"}, 42.0)]
    assert prom_rows({}) == []


def test_latest_value_takes_the_newest_point_of_either_type() -> None:
    double = {"timeSeries": [{"points": [{"value": {"doubleValue": 3.5}}, {"value": {"doubleValue": 1.0}}]}]}
    integer = {"timeSeries": [{"points": [{"value": {"int64Value": "7"}}]}]}
    assert latest_value(double) == 3.5
    assert latest_value(integer) == 7.0
    assert latest_value({}) is None


def test_burn_filter_names_the_slo_and_window() -> None:
    assert burn_filter(SLO, "3600s") == f'select_slo_burn_rate("{SLO}", "3600s")'


def test_pages_needs_both_windows_above_the_threshold() -> None:
    assert pages({"3600s": 20.0, "300s": 30.0})
    assert not pages({"3600s": 20.0, "300s": 10.0})
    assert not pages({"3600s": 20.0, "300s": None})


def test_watch_records_peak_and_first_page() -> None:
    w = Watch("cache-down", ["s5-cart", "s1-shop-up"])
    w.record(1, {"s5-cart": {"3600s": 5.0, "300s": 60.0}, "s1-shop-up": {"3600s": None, "300s": None}})
    w.record(2, {"s5-cart": {"3600s": 16.0, "300s": 80.0}, "s1-shop-up": {"3600s": 1.0, "300s": 2.0}})
    w.record(3, {"s5-cart": {"3600s": 25.0, "300s": 90.0}, "s1-shop-up": {"3600s": 1.5, "300s": 2.0}})
    assert w.paged_at == {"s5-cart": 2}
    assert w.peak == {"s5-cart": 25.0, "s1-shop-up": 1.5}
    report = w.markdown(dt.datetime(2026, 12, 21, 7, 0, tzinfo=dt.UTC), "p")
    assert "Paged: s5-cart at minute 2" in report
    assert "| 1 | 5.0 / 60.0 | n/a / n/a |" in report
