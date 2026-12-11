from __future__ import annotations

from contextlib import nullcontext
import logging
import sys
import time

from .config import load_config
from .log import setup_logging
from .models import enrich_ip_address
from .netbox_client import NetBoxClient
from .reload import reload_services
from .generators.mac_inventory import MacInventory
from .generators.probe_icmp import generate_probe_icmp_targets
from .generators.probe_http import generate_probe_http_targets
from .generators.probe_tcp import generate_probe_tcp_targets
from .generators.prometheus import generate_prometheus_configs
from .generators.syslog import generate_syslog_config

logger = logging.getLogger(__name__)


def run_once(config, inventory: MacInventory | None = None) -> None:
    enabled = config.enabled_generators
    client = NetBoxClient(config)

    if "mac_inventory" in enabled and inventory is None:
        inventory = MacInventory(config.mac_inventory)

    need_devices = bool(enabled & {"prometheus", "probe_icmp", "syslog"})
    need_services = bool(enabled & {"probe_http", "probe_tcp"})

    inventory_error = None
    try:
        devices = client.get_devices() if need_devices or inventory is not None else []
    except Exception as exc:
        if inventory is not None:
            inventory.mark_failed()
        if need_devices or not need_services:
            raise
        inventory_error = exc
        devices = []

    if inventory is not None and inventory_error is None:
        try:
            inventory.refresh(devices, client)
        except Exception as exc:
            inventory.mark_failed()
            inventory_error = exc

    if inventory_error is not None:
        logger.error("Could not refresh the MAC inventory", exc_info=inventory_error)
        enabled = enabled - {"mac_inventory"}

    services = []
    if need_services:
        website_field = config.probe_http.get("website_field", "website")
        services = client.get_services(website_field=website_field)

    syslog_changed = False

    if "prometheus" in enabled:
        logger.info("=== Prometheus generator ===")
        generate_prometheus_configs(devices, config.prometheus)

    if "probe_icmp" in enabled:
        logger.info("=== probe_icmp generator ===")
        ip_addresses = client.get_ip_addresses()
        device_lookup = {dev.id: dev for dev in devices if dev.id is not None}
        ip_devices: list = []
        for ip in ip_addresses:
            enriched = enrich_ip_address(ip, device_lookup)
            if enriched is not None:
                ip_devices.append(enriched)
        logger.info(
            "Tagged IP addresses: %d total, %d enriched (parent device found)",
            len(ip_addresses), len(ip_devices),
        )
        generate_probe_icmp_targets(devices, ip_devices, config.probe_icmp)

    if "probe_http" in enabled:
        logger.info("=== probe_http generator ===")
        generate_probe_http_targets(services, config.probe_http)

    if "probe_tcp" in enabled:
        logger.info("=== probe_tcp generator ===")
        generate_probe_tcp_targets(services, config.probe_tcp)

    if "syslog" in enabled:
        logger.info("=== Syslog generator ===")
        syslog_changed = generate_syslog_config(devices, config.syslog)

    logger.info("=== Reloading services ===")
    reload_services(config, enabled, syslog_changed)
    if config.run_once and inventory_error is not None:
        raise inventory_error


def main() -> None:
    config = load_config()
    setup_logging(config.log_level)

    enabled = config.enabled_generators
    if not enabled:
        logger.error(
            "No generators enabled. Set at least one of: "
            "ENABLE_PROMETHEUS=true, ENABLE_PROBE_ICMP=true, "
            "ENABLE_PROBE_HTTP=true, ENABLE_PROBE_TCP=true, "
            "ENABLE_SYSLOG=true, ENABLE_MAC_INVENTORY=true"
        )
        sys.exit(1)

    logger.info("Enabled generators: %s", ", ".join(sorted(enabled)))

    inventory = MacInventory(config.mac_inventory) if "mac_inventory" in enabled else None
    if config.run_once:
        logger.info("Running in single-run mode")
        if inventory is not None and inventory.metrics_file is None:
            raise ValueError("mac_inventory.metrics_file is required with RUN_ONCE=true")
        run_once(config, inventory)
        return

    interval = config.poll_interval
    logger.info("Starting poll loop (interval=%ds)", interval)
    with inventory.serve() if inventory is not None else nullcontext():
        while True:
            try:
                run_once(config, inventory)
            except Exception:
                logger.error("Error during generation", exc_info=True)
            time.sleep(interval)


if __name__ == "__main__":
    main()
