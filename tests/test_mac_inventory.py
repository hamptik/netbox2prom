from __future__ import annotations

import re
from unittest.mock import Mock

import pytest
import requests
import yaml

from netbox2prom import __main__ as app
from netbox2prom.config import Config
from netbox2prom.generators.mac_inventory import MacInventory
from netbox2prom.models import Device
from netbox2prom.netbox_client import NetBoxError


def _settings(tmp_path):
    return {
        "listen_port": 0,
        "metrics_file": str(tmp_path / "targets.prom"),
        "scrape_file": str(tmp_path / "scrapes.yml"),
        "groups": {
            "endpoints": {
                "conditions": {"role": "example-endpoint", "vendor": "example"},
                "mac_label": "address",
                "scrape_config": {
                    "job_name": "example_presence",
                    "static_configs": [{"targets": ["exporter.example.net:9000"]}],
                    "metric_relabel_configs": [{"source_labels": ["state"], "action": "drop", "regex": "local"}],
                },
            },
        },
    }


def test_mac_inventory_is_opt_in(monkeypatch):
    for key in ("PROMETHEUS", "PROBE_ICMP", "ALLOY", "PROBE_HTTP", "PROBE_TCP", "SYSLOG", "MAC_INVENTORY"):
        monkeypatch.delenv(f"ENABLE_{key}", raising=False)
    assert "mac_inventory" not in Config({}).enabled_generators
    monkeypatch.setenv("ENABLE_MAC_INVENTORY", "true")
    assert Config({}).enabled_generators == {"mac_inventory"}


def test_mac_inventory_uses_the_shared_device_list_and_updates_filters(monkeypatch, tmp_path):
    config = _settings(tmp_path)
    inventory = MacInventory(config)
    selected = Device(id=11, name="example-node", role="example-endpoint", vendor="example")
    other = Device(id=12, role="example-endpoint", vendor="different")
    devices = [selected, other]
    client = Mock()
    client.get_devices.return_value = devices
    client.get_interface_macs.side_effect = lambda selected_devices: {
        (item.virtual, item.id): {"02-aa-00-00-00-01", "02:AA:00:00:00:01", "00:00:00:00:00:00"}
        for item in selected_devices if item is selected
    }
    other_generator = Mock()
    monkeypatch.setattr(app, "NetBoxClient", Mock(return_value=client))
    monkeypatch.setattr(app, "generate_prometheus_configs", other_generator)
    monkeypatch.setattr(app, "reload_services", Mock())
    monkeypatch.setenv("ENABLE_MAC_INVENTORY", "true")
    monkeypatch.setenv("ENABLE_PROMETHEUS", "true")

    app.run_once(Config({"mac_inventory": config}), inventory)
    client.get_devices.assert_called_once_with()
    other_generator.assert_called_once_with(devices, {})
    assert client.get_interface_macs.call_count == 1
    payload = (tmp_path / "targets.prom").read_text()
    revision, = set(re.findall(r'inventory_revision="([a-f0-9]+)"', payload))
    assert payload.count("netbox2prom_expected_mac{") == 1
    assert 'mac="02:AA:00:00:00:01"' in payload
    assert 'device_name="example-node"' in payload
    assert "netbox2prom_mac_inventory_success 1" in payload
    job, = yaml.safe_load((tmp_path / "scrapes.yml").read_text())["scrape_configs"]
    assert job["relabel_configs"][-1] == {"target_label": "inventory_revision", "replacement": revision}
    keep = job["metric_relabel_configs"][-1]
    assert keep["action"] == "keep"
    assert re.fullmatch(keep["regex"], "")  # Health samples have no MAC label.
    assert re.fullmatch(keep["regex"], "02:AA:00:00:00:01")
    assert not re.fullmatch(keep["regex"], "02:00:00:00:00:05")
    assert job["metric_relabel_configs"][0]["action"] == "drop"

    client.get_devices.return_value = [other]
    app.run_once(Config({"mac_inventory": config}), inventory)
    payload = (tmp_path / "targets.prom").read_text()
    assert "netbox2prom_expected_mac" not in payload and revision not in payload
    job, = yaml.safe_load((tmp_path / "scrapes.yml").read_text())["scrape_configs"]
    assert job["metric_relabel_configs"][-1]["regex"] == ""


def test_mac_inventory_names_are_escaped_and_do_not_change_scrape_revision(tmp_path):
    config = _settings(tmp_path)
    inventory = MacInventory(config)
    named = Device(id=11, name='Example "été" \\ wing\nnorth', role="example-endpoint", vendor="example")
    unnamed = Device(id=12, role="example-endpoint", vendor="example")
    shared = Device(id=11, virtual=True, name="another-node", role="example-endpoint", vendor="example")
    client = Mock()
    client.get_interface_macs.return_value = {
        (False, 11): {"02:00:00:00:00:01", "02:00:00:00:00:03"},
        (False, 12): {"02:00:00:00:00:02"},
        (True, 11): {"02:00:00:00:00:03"},
    }

    inventory.refresh([named, unnamed, shared], client)
    metrics_path = tmp_path / "targets.prom"
    scrape_path = tmp_path / "scrapes.yml"
    original_scrape = scrape_path.read_bytes()
    rows = [line for line in metrics_path.read_text().splitlines() if line.startswith("netbox2prom_expected_mac{")]
    assert len(rows) == 3
    assert rows[0].endswith(r'mac="02:00:00:00:00:01",device_name="Example \"été\" \\ wing\nnorth"} 1')
    assert rows[1].endswith('mac="02:00:00:00:00:02"} 1')
    assert rows[2].endswith('mac="02:00:00:00:00:03"} 1')

    named.name = "renamed-node"
    inventory.refresh([named, unnamed, shared], client)
    assert ',device_name="renamed-node"' in metrics_path.read_text()
    assert scrape_path.read_bytes() == original_scrape


@pytest.mark.parametrize("failure", ["devices", "interfaces"])
def test_failed_refresh_preserves_the_snapshot_and_marks_endpoint_unhealthy(monkeypatch, tmp_path, failure):
    config = _settings(tmp_path)
    inventory = MacInventory(config)
    device = Device(id=11, role="example-endpoint", vendor="example")
    client = Mock()
    client.get_devices.return_value = [device]
    client.get_interface_macs.return_value = {(False, 11): {"02:00:00:00:00:11"}}
    monkeypatch.setattr(app, "NetBoxClient", Mock(return_value=client))
    monkeypatch.setattr(app, "reload_services", Mock())
    monkeypatch.setenv("ENABLE_MAC_INVENTORY", "true")

    with inventory.serve() as port:
        url = f"http://127.0.0.1:{port}/metrics"
        assert requests.get(url, timeout=2).text == "netbox2prom_mac_inventory_success 0\n"
        app.run_once(Config({"mac_inventory": config}), inventory)
        observation_file = (tmp_path / "scrapes.yml").read_bytes()
        expected_file = (tmp_path / "targets.prom").read_text()
        assert requests.get(url, timeout=2).text == expected_file

        if failure == "devices":
            client.get_devices.side_effect = NetBoxError("synthetic API failure")
            with pytest.raises(NetBoxError):
                app.run_once(Config({"mac_inventory": config}), inventory)
        else:
            client.get_interface_macs.side_effect = NetBoxError("synthetic API failure")
            app.run_once(Config({"mac_inventory": config}), inventory)

        assert (tmp_path / "scrapes.yml").read_bytes() == observation_file
        assert (tmp_path / "targets.prom").read_text() == expected_file
        response = requests.get(url, timeout=2)
        assert response.headers["Content-Type"].startswith("text/plain; version=0.0.4")
        assert 'mac="02:00:00:00:00:11"' in response.text
        assert "netbox2prom_mac_inventory_success 0" in response.text


def test_one_shot_mac_failure_runs_the_other_generators_before_reporting_failure(monkeypatch, tmp_path):
    client = Mock()
    client.get_devices.return_value = [Device(
        id=11, name="example-node", main_ip="192.0.2.11", role="example-endpoint", vendor="example",
    )]
    client.get_interface_macs.side_effect = NetBoxError("synthetic API failure")
    reload = Mock()
    monkeypatch.setattr(app, "NetBoxClient", Mock(return_value=client))
    monkeypatch.setattr(app, "reload_services", reload)
    monkeypatch.setenv("ENABLE_MAC_INVENTORY", "true")
    monkeypatch.setenv("ENABLE_PROMETHEUS", "true")
    for generator in ("PROBE_ICMP", "ALLOY", "PROBE_HTTP", "PROBE_TCP", "SYSLOG"):
        monkeypatch.setenv(f"ENABLE_{generator}", "false")
    monkeypatch.setenv("RUN_ONCE", "true")
    config = Config({
        "mac_inventory": _settings(tmp_path),
        "prometheus": {
            "scrape_dir": str(tmp_path),
            "groups": {"example-snmp": {"ip_field": "main_ip"}},
        },
    })

    with pytest.raises(NetBoxError, match="synthetic API failure"):
        app.run_once(config)

    jobs = yaml.safe_load((tmp_path / "example-snmp.yml").read_text())["scrape_configs"]
    assert jobs[0]["static_configs"][0]["targets"] == ["192.0.2.11"]
    assert not (tmp_path / "scrapes.yml").exists()
    reload.assert_called_once_with(config, {"prometheus"}, False)


def test_mac_device_lookup_failure_does_not_skip_service_probes(monkeypatch, tmp_path):
    client = Mock()
    client.get_devices.side_effect = NetBoxError("synthetic API failure")
    client.get_services.return_value = []
    generate_http = Mock()
    generate_tcp = Mock()
    monkeypatch.setattr(app, "NetBoxClient", Mock(return_value=client))
    monkeypatch.setattr(app, "generate_probe_http_targets", generate_http)
    monkeypatch.setattr(app, "generate_probe_tcp_targets", generate_tcp)
    monkeypatch.setattr(app, "reload_services", Mock())
    for generator in ("MAC_INVENTORY", "PROBE_HTTP", "PROBE_TCP"):
        monkeypatch.setenv(f"ENABLE_{generator}", "true")
    for generator in ("PROMETHEUS", "PROBE_ICMP", "ALLOY", "SYSLOG"):
        monkeypatch.setenv(f"ENABLE_{generator}", "false")
    monkeypatch.setenv("RUN_ONCE", "false")

    app.run_once(Config({"mac_inventory": _settings(tmp_path)}))

    client.get_services.assert_called_once_with(website_field="website")
    client.get_interface_macs.assert_not_called()
    generate_http.assert_called_once_with([], {})
    generate_tcp.assert_called_once_with([], {})
