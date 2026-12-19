"""Persistent configuration overrides made through the API."""
import copy
import json
import os
import tempfile

from ruamel.yaml import YAML

from .zone import ResourceRecord, ZoneStore


class ZoneConfig:
    def __init__(self, path: str):
        self.path = path
        self.data = {"zone_operations": [], "zones": {}}
        self._known_zones: set[str] = set()
        self._yaml = YAML()
        self._yaml.preserve_quotes = True
        self._zones: ZoneStore | None = None
        self.legacy_generations: dict[str, str] = {}

    def load(self, zones: ZoneStore) -> None:
        self._zones = zones
        self.legacy_generations = {
            zone.origin: zone.generation for zone in zones.all_zones()
        }
        try:
            with open(self.path, encoding="utf-8") as file:
                data = self._yaml.load(file)
        except FileNotFoundError:
            self._known_zones = set(zones.zones)
            return
        if not isinstance(data, dict):
            raise ValueError(f"Invalid zone configuration: {self.path}")
        operations = data.get("zone_operations", [])
        overrides = data.get("zones", {})
        if not isinstance(operations, list) or not isinstance(overrides, dict):
            raise ValueError(f"Invalid zone configuration: {self.path}")
        data.setdefault("zone_operations", operations)
        data.setdefault("zones", overrides)
        for operation in operations:
            action = operation["action"]
            if action == "add":
                zones.add_zone(operation["name"], operation.get("generation"))
                if operation.get("legacy_source"):
                    self.legacy_generations[operation["name"]] = operation["generation"]
            elif action == "rename":
                zones.rename_zone(operation["name"], operation["new_name"])
            elif action == "delete":
                zones.delete_zone(operation["name"])
            else:
                raise ValueError(f"Invalid zone operation: {action}")
        for name, records in overrides.items():
            zone = zones.zones.get(name)
            if zone is None or not isinstance(records, dict):
                raise ValueError(f"Invalid zone override: {name}")
            for uid, record in records.items():
                rr = ResourceRecord.from_dict(json.loads(json.dumps(record)))
                if uid != rr.uid:
                    raise ValueError(f"Invalid record UID in zone override: {uid}")
                with zone._lock:
                    config_uid = record.get("config_uid")
                    if config_uid and config_uid != uid and config_uid in zone._config_uids:
                        del zone._records[config_uid]
                        zone._config_uids.discard(config_uid)
                        zone._config_origins.pop(config_uid, None)
                    if config_uid:
                        zone._config_origins[uid] = config_uid
                    zone._records[uid] = rr
                    zone._config_uids.discard(uid)
                    zone._seq = max(zone._seq, rr.seq)
        self.data = data
        self._known_zones = set(zones.zones)

    def record(self, action: str, name: str, record=None, new_name=None,
               generation=None) -> None:
        data = copy.deepcopy(self.data)
        known_zones = self._known_zones.copy()
        if action != "add" and name not in known_zones:
            data["zone_operations"].append({
                "action": "add", "name": name, "generation": generation,
                "legacy_source": True,
            })
            known_zones.add(name)
        if action in ("add", "rename", "delete"):
            if action == "add" and name in known_zones:
                data["zone_operations"].append({"action": "delete", "name": name})
                data["zones"].pop(name, None)
                known_zones.remove(name)
            if action == "rename" and new_name != name and new_name in known_zones:
                data["zone_operations"].append({"action": "delete", "name": new_name})
                data["zones"].pop(new_name, None)
                known_zones.remove(new_name)
            operation = {"action": action, "name": name}
            if action == "add":
                operation["generation"] = generation
            if action == "rename":
                operation["new_name"] = new_name
                if name != new_name and name in data["zones"]:
                    data["zones"][new_name] = data["zones"].pop(name)
                known_zones.remove(name)
                known_zones.add(new_name)
            elif action == "delete":
                data["zones"].pop(name, None)
                known_zones.remove(name)
            else:
                known_zones.add(name)
            data["zone_operations"].append(operation)
        else:
            records = data["zones"].setdefault(name, {})
            saved_record = record.to_dict()
            if self._zones is None:
                raise RuntimeError("Zone configuration has not been loaded")
            zone = self._zones.zones[name]
            config_uid = zone._config_origins.get(record.uid)
            if config_uid:
                saved_record["config_uid"] = config_uid
            if record.uid in records:
                records[record.uid].update(saved_record)
            else:
                records[record.uid] = saved_record

        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".zones-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                self._yaml.dump(data, file)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        self.data = data
        self._known_zones = known_zones

    def protected_zones(self) -> set[str]:
        names = set()
        for operation in self.data["zone_operations"]:
            names.add(operation["name"])
            if operation["action"] == "rename":
                names.add(operation["new_name"])
        return names

    def protected_records(self) -> dict[str, dict[str, str]]:
        result = {}
        for name, records in self.data["zones"].items():
            uids = {}
            for uid, record in records.items():
                uids[uid] = uid
                if record.get("config_uid"):
                    uids[record["config_uid"]] = uid
            result[name] = uids
        return result
