"""
Punkt wejścia: python -m dns_server [-c config.yaml]

Kolejność inicjalizacji:
  1. Wczytaj konfigurację YAML
  2. Zbuduj ZoneStore (strefy lokalne)
  3. Wczytaj state_file (journal P2P z poprzedniej sesji)
  4. Zbuduj Cache, ACL, RecursiveResolver, Resolver
  5. Uruchom PeerManager (P2P)
  6. Uruchom serwer DNS (UDP + TCP)
  7. Uruchom REST API server (opcjonalnie)
  8. Pętla główna — sygnały SIGINT/SIGTERM → graceful shutdown
  9. Zapisz state_file
"""
import argparse
import asyncio
import logging
from logging.handlers import SysLogHandler
import os
import signal
import sys

import yaml

from .acl import Acl
from .api import ApiServer
from .cache import Cache
from .peer import PeerManager
from .recursive import RecursiveResolver
from .resolver import Resolver
from .server import DnsServer
from .zone import ZoneStore
from .zone_config import ZoneConfig


# ── konfiguracja logowania ─────────────────────────────────────────────────────

def setup_logging(cfg: dict) -> None:
    level = getattr(logging, cfg.get("level", "INFO").upper(), logging.INFO)
    if cfg.get("syslog", False) and os.path.exists("/dev/log"):
        handlers = [SysLogHandler(address="/dev/log", facility=SysLogHandler.LOG_DAEMON)]
        handlers[0].ident = "easydns: "
    else:
        handlers = [logging.StreamHandler(sys.stdout)]
    logfile = cfg.get("file", "")
    if logfile:
        directory = os.path.dirname(logfile)
        if directory:
            os.makedirs(directory, exist_ok=True)
        handlers.append(logging.FileHandler(logfile, encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


# ── główna funkcja async ───────────────────────────────────────────────────────

async def run(config_path: str) -> None:
    # 1. Wczytaj konfigurację
    with open(config_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    setup_logging(cfg.get("logging", {}))
    logger = logging.getLogger("dns_server")
    logger.info("Startuję serwer DNS, konfiguracja: %s", config_path)

    server_id  = cfg["server"].get("id", "node")
    configured_state_file = cfg.get("state_file")
    state_file = configured_state_file or "/var/lib/easydns/state.yaml"
    load_state_file = state_file
    legacy_state_file = None
    migrate_state = False
    if not configured_state_file:
        legacy_state_file = "/var/cache/easydns/state.yaml"
    else:
        cache_dir = os.path.abspath("/var/cache/easydns")
        configured_path = os.path.abspath(configured_state_file)
        try:
            is_cache_path = (
                configured_path != cache_dir
                and os.path.commonpath((cache_dir, configured_path)) == cache_dir
            )
        except ValueError:
            is_cache_path = False
        if is_cache_path:
            legacy_state_file = configured_path
            state_file = os.path.join(
                "/var/lib/easydns", os.path.relpath(configured_path, cache_dir)
            )
    if (
        legacy_state_file
        and not os.path.exists(state_file)
        and os.path.exists(legacy_state_file)
    ):
        load_state_file = legacy_state_file
        migrate_state = True

    # 2 + 3. Strefy lokalne i persystencja
    zones = ZoneStore(server_id)
    zones.load_from_config(cfg.get("zones", []))
    zone_config_path = cfg.get("zone_config_file") or state_file + ".zones.yaml"
    if os.path.realpath(zone_config_path) in {
        os.path.realpath(config_path), os.path.realpath(state_file),
        os.path.realpath(load_state_file),
    }:
        raise ValueError("zone_config_file must differ from the main configuration and state file")
    zone_config = ZoneConfig(zone_config_path)
    zone_config.load(zones)
    protected_zones = zone_config.protected_zones()
    protected_records = zone_config.protected_records()
    if protected_zones or protected_records:
        zones.load_state(load_state_file, protected_zones, protected_records,
                         zone_config.legacy_generations)
    else:
        zones.load_state(load_state_file)
    if migrate_state:
        zones.save_state(state_file)

    # 4. Komponenty
    cache_cfg = cfg.get("cache", {})
    cache = Cache(
        max_size=int(cache_cfg.get("max_size", 10_000)),
        min_ttl=int(cache_cfg.get("min_ttl", 30)),
    ) if cache_cfg.get("enabled", True) else Cache(max_size=0)

    acl = Acl.from_config(cfg.get("acl", []))

    recursive = RecursiveResolver(
        forwarders=[str(h) for h in cfg.get("forwarders", [])]
    )

    # forward_zones: opcjonalne przekierowanie konkretnych stref do wskazanych serwerów
    # Przykład w config.yaml:
    #   forward_zones:
    #     "bb.mkw.": ["192.168.32.16"]
    #     "krk.mkw.": ["192.168.16.16"]
    fwd_cfg = cfg.get("forward_zones", {})
    forward_zones = {
        zone: [str(s) for s in servers]
        for zone, servers in fwd_cfg.items()
    } if fwd_cfg else {}

    resolver = Resolver(
        zones=zones, cache=cache, acl=acl,
        recursive=recursive, forward_zones=forward_zones,
    )

    # 5. P2P
    peers_cfg     = cfg.get("peers", [])
    peer_listen   = cfg.get("peer_listen", {})
    peer_host     = peer_listen.get("host", "0.0.0.0")
    peer_port     = int(peer_listen.get("port", 5353))

    peer_mgr = PeerManager(
        server_id=server_id,
        zones=zones,
        cache=cache,
        peers_cfg=peers_cfg,
        listen_host=peer_host,
        listen_port=peer_port if peers_cfg or peer_port else 0,
    )
    await peer_mgr.start()

    # 6. Serwer DNS
    srv_cfg = cfg["server"]
    dns_srv = DnsServer(
        host=srv_cfg.get("listen", "0.0.0.0"),
        port=int(srv_cfg.get("port", 53)),
        resolver=resolver,
        enable_udp=bool(srv_cfg.get("udp", True)),
        enable_tcp=bool(srv_cfg.get("tcp", True)),
    )
    await dns_srv.start()

    # 7. REST API server (opcjonalny)
    api_srv = None
    api_cfg = cfg.get("api", {})
    if api_cfg.get("enabled", False):
        # Pobierz API-Key z konfiguracji (mogą być listy lub pojedyncze stringi)
        api_keys = api_cfg.get("keys", [])
        if isinstance(api_keys, str):
            api_keys = [api_keys]
        
        api_srv = ApiServer(
            host=api_cfg.get("listen", "0.0.0.0"),
            port=int(api_cfg.get("port", 8080)),
            resolver=resolver,
            zones=zones,
            acl=acl,
            cache=cache,
            cert_file=api_cfg.get("cert_file"),
            key_file=api_cfg.get("key_file"),
            api_keys=api_keys,
            state_file=state_file,
            zone_config=zone_config,
        )
        await api_srv.start()

    # 8. Graceful shutdown
    loop = asyncio.get_event_loop()
    stop_event = asyncio.Event()

    def _signal_handler():
        logger.info("Otrzymano sygnał zatrzymania")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            # Windows nie obsługuje add_signal_handler
            pass

    logger.info("Serwer gotowy. Ctrl+C aby zatrzymać.")
    await stop_event.wait()

    # 9. Sprzątanie
    logger.info("Zatrzymuję…")
    if api_srv:
        await api_srv.stop()
    peer_mgr.stop()
    await dns_srv.stop()
    zones.save_state(state_file)
    logger.info("Stan zapisany. Do widzenia.")


# ── entry point ────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Lekki serwer DNS z P2P sync"
    )
    parser.add_argument(
        "-c", "--config",
        default="/etc/easydns/easydns.yaml",
        help="Ścieżka do konfiguracji (domyślnie: /etc/easydns/easydns.yaml)",
    )
    args = parser.parse_args()

    if not os.path.exists(args.config):
        # Podpowiedź: jeśli istnieje config.example, zaproponuj skopiowanie
        example = os.path.splitext(args.config)[0] + ".example"
        hint = ""
        if os.path.exists(example):
            hint = f"\n  Skopiuj przykładową konfigurację:\n  cp {example} {args.config}"
        print(
            f"Błąd: plik konfiguracyjny '{args.config}' nie istnieje.{hint}",
            file=sys.stderr,
        )
        sys.exit(1)

    asyncio.run(run(args.config))


if __name__ == "__main__":
    main()
