from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import fields
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Thread
import time

import yaml

from ..conditions import match_conditions
from ..models import Device


_GROUP = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_MAC = re.compile(r"[0-9A-F]{2}([:-])(?:[0-9A-F]{2}\1){4}[0-9A-F]{2}")
_LABEL = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
_DEVICE_FIELDS = {item.name for item in fields(Device)} | {"tags_contains"}
_LABEL_ESCAPES = str.maketrans({"\\": r"\\", '"': r'\"', "\n": r"\n"})


def _normalize_mac(value: str) -> str:
    value = value.upper()
    if not _MAC.fullmatch(value):
        raise ValueError("Invalid MAC address in NetBox interface data")
    return value.replace("-", ":")


def _atomic_write(path: Path, payload: str) -> None:
    if path.exists() and path.read_text(encoding="utf-8") == payload:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as handle:
        written = Path(handle.name)
        try:
            handle.write(payload)
            handle.close()
            written.chmod(0o644)
            os.replace(written, path)
        finally:
            written.unlink(missing_ok=True)


class MacInventory:
    """Derive one versioned inventory and scrape filter from a shared device listing."""

    def __init__(self, config: dict):
        self.config = config
        self.groups = config.get("groups", {})
        self.metrics_file = Path(config["metrics_file"]) if config.get("metrics_file") else None
        self.scrape_file = Path(config["scrape_file"]) if config.get("scrape_file") else None
        self._metrics = self._with_health("", False)

        if not isinstance(self.groups, dict) or not self.groups:
            raise ValueError("mac_inventory.groups must contain at least one group")
        for name, group in self.groups.items():
            if not isinstance(name, str) or not _GROUP.fullmatch(name) or not isinstance(group, dict):
                raise ValueError("Invalid MAC inventory group")
            conditions = group.get("conditions")
            if not isinstance(conditions, dict) or any(
                not isinstance(key, str) or key.removesuffix("_exclude") not in _DEVICE_FIELDS
                for key in conditions
            ):
                raise ValueError("MAC inventory groups require valid device conditions")
            if "scrape_config" in group:
                label = group.get("mac_label", "mac")
                if not self.scrape_file or not isinstance(group["scrape_config"], dict):
                    raise ValueError("MAC inventory scrape_config requires a scrape_file and a job mapping")
                if not isinstance(label, str) or not _LABEL.fullmatch(label):
                    raise ValueError("Invalid MAC inventory mac_label")

    @staticmethod
    def _with_health(payload: str, ok: bool) -> tuple[str, str]:
        return payload, f"{payload}netbox2prom_mac_inventory_success {int(ok)}\n"

    def mark_failed(self) -> None:
        self._metrics = self._with_health(self._metrics[0], False)

    def refresh(self, devices: list[Device], client) -> None:
        selected = {
            group: [dev for dev in devices if match_conditions(dev, cfg["conditions"])]
            for group, cfg in sorted(self.groups.items())
        }
        source = client.get_interface_macs(dev for group_devices in selected.values() for dev in group_devices)
        names_by_group = {group: defaultdict(set) for group in selected}
        for group, group_devices in selected.items():
            for dev in group_devices:
                for value in source.get((dev.virtual, dev.id), ()):
                    mac = _normalize_mac(value)
                    if mac == "00:00:00:00:00:00" or int(mac[:2], 16) & 1:
                        continue
                    names = names_by_group[group][mac]
                    if dev.name:
                        names.add(dev.name)
        targets = {group: sorted(names_by_mac) for group, names_by_mac in names_by_group.items()}
        revision_data = [
            (group, macs, self.groups[group].get("mac_label"), self.groups[group].get("scrape_config"))
            for group, macs in targets.items()
        ]
        revision = sha256(json.dumps(revision_data, sort_keys=True).encode()).hexdigest()
        timestamp = int(time.time())
        lines = [
            f'netbox2prom_mac_inventory_last_success_timestamp_seconds{{inventory_revision="{revision}"}} {timestamp}\n',
        ]
        for group, macs in targets.items():
            for mac in macs:
                labels = f'inventory_group="{group}",inventory_revision="{revision}",mac="{mac}"'
                names = names_by_group[group][mac]
                if len(names) == 1:
                    name, = names
                    labels += f',device_name="{name.translate(_LABEL_ESCAPES)}"'
                lines.append(f"netbox2prom_expected_mac{{{labels}}} 1\n")
        snapshot = self._with_health("".join(lines), True)
        if self.scrape_file:
            jobs = self._scrape_configs(targets, revision)
            _atomic_write(self.scrape_file, yaml.safe_dump({"scrape_configs": jobs}, sort_keys=False))
        if self.metrics_file:
            _atomic_write(self.metrics_file, snapshot[1])
        self._metrics = snapshot

    def _scrape_configs(self, targets: dict[str, list[str]], revision: str) -> list[dict]:
        jobs = []
        job_names = set()
        for group, macs in targets.items():
            options = self.groups[group]
            if "scrape_config" not in options:
                continue
            job = dict(options["scrape_config"])
            name = job.get("job_name")
            if not isinstance(name, str) or not name or name in job_names:
                raise ValueError("MAC inventory scrape jobs need unique job_name values")
            job_names.add(name)
            job["relabel_configs"] = [
                *job.get("relabel_configs", []),
                {"target_label": "inventory_group", "replacement": group},
                {"target_label": "inventory_revision", "replacement": revision},
            ]
            job["metric_relabel_configs"] = [
                *job.get("metric_relabel_configs", []),
                {"source_labels": [options.get("mac_label", "mac")], "target_label": "mac", "action": "uppercase"},
                # Samples without a MAC (such as collector health) still pass.
                {"source_labels": ["mac"], "regex": "|".join(["", *macs]), "action": "keep"},
            ]
            jobs.append(job)
        return jobs

    @contextmanager
    def serve(self):
        inventory = self

        class MetricsHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/metrics":
                    self.send_error(404)
                    return
                body = inventory._metrics[1].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *args):
                return

        address = (self.config.get("listen_host", "127.0.0.1"), int(self.config.get("listen_port", 9808)))
        with ThreadingHTTPServer(address, MetricsHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield server.server_port
            finally:
                server.shutdown()
                thread.join()
