from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from netbox2prom.generators.probe_icmp import generate_probe_icmp_targets
from netbox2prom.models import Device


@pytest.mark.parametrize(
    ("tags", "os_type", "vendor", "role", "expected_device", "expected_alloy"),
    [
        (["management"], "windows", "example", "workstation", "management", "true"),
        (["management"], "linux", "example", "server", "management", "true"),
        (["management"], None, "example", "server", "management", None),
        (["management"], "linux", "synology", "server", "management", None),
        (["management"], "linux", "example", "switch", "management", None),
        ([], "windows", "example", "workstation", "device", "true"),
    ],
)
def test_example_config_labels_management_icmp_targets(
    tmp_path, tags, os_type, vendor, role, expected_device, expected_alloy
):
    example_config = Path(__file__).resolve().parents[1] / "config.example.yml"
    config = yaml.safe_load(example_config.read_text(encoding="utf-8"))["probe_icmp"]
    output = tmp_path / "icmp.json"
    config["targets_file"] = str(output)
    device = Device(
        name="example-node",
        main_ip="192.0.2.10",
        os_type=os_type,
        vendor=vendor,
        role=role,
        tags=tags,
    )

    generate_probe_icmp_targets([device], [], config)

    (target,) = json.loads(output.read_text(encoding="utf-8"))
    assert target["targets"] == [device.main_ip]
    assert target["labels"]["name"] == device.name
    assert target["labels"]["device"] == expected_device
    assert target["labels"].get("alloy") == expected_alloy
