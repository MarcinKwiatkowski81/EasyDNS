import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from dns_server.api import ApiError, ApiServer
from dns_server.zone import ResourceRecord, ZoneStore
from dns_server.zone_config import ZoneConfig


def dispatch(api, method, path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else b""
    try:
        return api._dispatch(method, path, {}, body)
    except ApiError as exc:
        return exc.status, {"message": exc.message}


class ZoneApiPersistenceTests(unittest.TestCase):
    def make_api(self, zones, state_file, zone_config=None):
        return ApiServer(
            host="127.0.0.1",
            port=0,
            resolver=Mock(),
            zones=zones,
            acl=Mock(),
            cache=Mock(),
            state_file=str(state_file) if state_file is not None else None,
            zone_config=zone_config,
        )

    def test_api_configuration_recovers_without_state_and_preserves_base(self):
        config_zones = [{
            "name": "example.test",
            "records": [
                {"name": "@", "type": "A", "value": "192.0.2.1"},
                {"name": "other", "type": "A", "value": "192.0.2.2"},
            ],
        }]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            state = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            api = self.make_api(zones, state, overlay)
            apex = next(rr for rr in zones.zones["example.test."].all_active()
                        if rr.name == "")
            self.assertEqual(dispatch(api, "PUT", "/api/v1/zones/example.test/records", {
                "uid": apex.uid, "name": "@", "type": "A", "ttl": 300,
                "rdata": {"value": "192.0.2.9"},
            })[0], 200)
            self.assertEqual(dispatch(api, "POST", "/api/v1/zones", {
                "name": "new.test",
            })[0], 201)
            self.assertEqual(dispatch(api, "PUT", "/api/v1/zones/new.test", {
                "name": "renamed.test",
            })[0], 200)

            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            reloaded = ZoneConfig(str(path))
            reloaded.load(restored)
            restored.load_state(str(state), reloaded.protected_zones(),
                                reloaded.protected_records())
            self.assertEqual(set(restored.zones), {"example.test.", "renamed.test."})
            state.unlink()
            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            ZoneConfig(str(path)).load(restored)
            self.assertEqual(set(restored.zones), {"example.test.", "renamed.test."})
            records = {rr.name: rr.rdata["value"] for rr in
                       restored.zones["example.test."].all_active()}
            self.assertEqual(records, {"": "192.0.2.9", "other": "192.0.2.2"})

    def test_api_override_wins_over_stale_state_without_copying_peer_records(self):
        config_zones = [{"name": "example.test", "records": [
            {"name": "@", "type": "A", "value": "192.0.2.1"},
        ]}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            state = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            zone = zones.zones["example.test."]
            peer_record = ResourceRecord(name="peer", rtype="A", ttl=300,
                                         rdata={"value": "192.0.2.44"},
                                         origin="peer")
            zone.apply_remote(peer_record)
            zones.save_state(str(state))
            stale_state = state.read_text()
            api = self.make_api(zones, state, overlay)
            uid = next(rr.uid for rr in zone.all_active() if rr.name == "")
            self.assertEqual(dispatch(api, "DELETE", "/api/v1/zones/example.test/records",
                                      {"uid": uid})[0], 200)
            self.assertNotIn("192.0.2.44", path.read_text())
            state.write_text(stale_state)

            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(restored)
            restored.load_state(str(state), overlay.protected_zones(),
                                overlay.protected_records())
            self.assertEqual([rr.name for rr in restored.zones["example.test."].all_active()],
                             ["peer"])
            state.unlink()
            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            ZoneConfig(str(path)).load(restored)
            self.assertEqual(restored.zones["example.test."].all_active(), [])

    def test_newer_peer_update_wins_over_api_override(self):
        config_zones = [{"name": "example.test", "records": []}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            state = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            api = self.make_api(zones, state, overlay)
            status, created = dispatch(api, "POST", "/api/v1/zones/example.test/records", {
                "name": "www", "type": "A", "ttl": 300,
                "rdata": {"value": "192.0.2.1"},
            })
            self.assertEqual(status, 201)
            zone = zones.zones["example.test."]
            local = zone._records[created["uid"]]
            zone.apply_remote(ResourceRecord(
                name="www", rtype="A", ttl=300, rdata={"value": "192.0.2.2"},
                uid=local.uid, ts=local.ts + 1, origin="peer",
            ))
            zones.save_state(str(state))
            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(restored)
            restored.load_state(str(state), overlay.protected_zones(),
                                overlay.protected_records(), overlay.legacy_generations)
            self.assertEqual(restored.zones["example.test."].all_active()[0].rdata,
                             {"value": "192.0.2.2"})

    def test_zone_configuration_preserves_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            path.write_text("# manually maintained comment\nzone_operations: []\nzones: {}\n")
            zones = ZoneStore("test")
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            api = self.make_api(zones, None, overlay)
            self.assertEqual(dispatch(api, "POST", "/api/v1/zones", {
                "name": "example.test",
            })[0], 201)
            self.assertIn("# manually maintained comment", path.read_text())

    def test_api_reports_zone_configuration_write_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            zones = ZoneStore("test")
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            api = self.make_api(zones, None, overlay)
            with self.assertLogs("dns_server.api", level="ERROR"), \
                    patch.object(overlay, "record", side_effect=OSError("disk full")):
                status, result = dispatch(api, "POST", "/api/v1/zones",
                                          {"name": "example.test"})
            self.assertEqual(status, 500)
            self.assertIn("may be applied", result["message"])
            self.assertFalse(path.exists())

    def test_retry_after_failed_record_save_persists_the_record(self):
        config_zones = [{"name": "example.test", "records": []}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            api = self.make_api(zones, None, overlay)
            payload = {"name": "www", "type": "A", "ttl": 300,
                       "rdata": {"value": "192.0.2.1"}}
            with self.assertLogs("dns_server.api", level="ERROR"), \
                    patch.object(overlay, "record", side_effect=OSError("disk full")):
                self.assertEqual(dispatch(api, "POST", "/api/v1/zones/example.test/records",
                                          payload)[0], 500)
            self.assertEqual(dispatch(api, "POST", "/api/v1/zones/example.test/records",
                                      payload)[0], 200)
            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            ZoneConfig(str(path)).load(restored)
            self.assertEqual(restored.zones["example.test."].all_active()[0].rdata,
                             {"value": "192.0.2.1"})

    def test_api_change_to_legacy_record_survives_without_state(self):
        config_zones = [{"name": "example.test", "records": [
            {"name": "@", "type": "A", "value": "192.0.2.1"},
        ]}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            state = Path(directory) / "state.yaml"
            legacy = ZoneStore("test")
            legacy_record = legacy.add_zone("example.test").add(
                "example.test.", "A", 300, {"value": "192.0.2.1"}
            )
            legacy.save_state(str(state))
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            zones.load_state(str(state))
            api = self.make_api(zones, state, overlay)
            self.assertEqual(dispatch(api, "DELETE", "/api/v1/zones/example.test/records",
                                      {"uid": legacy_record.uid})[0], 200)
            state.unlink()
            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            ZoneConfig(str(path)).load(restored)
            self.assertEqual(restored.zones["example.test."].all_active(), [])

    def test_recreated_zone_does_not_restore_records_from_stale_state(self):
        config_zones = [{"name": "example.test", "records": [
            {"name": "@", "type": "A", "value": "192.0.2.1"},
        ]}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            state = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            zones.save_state(str(state))
            stale_state = state.read_text()
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            api = self.make_api(zones, state, overlay)
            self.assertEqual(dispatch(api, "DELETE", "/api/v1/zones/example.test")[0], 200)
            self.assertEqual(dispatch(api, "POST", "/api/v1/zones",
                                      {"name": "example.test"})[0], 201)
            state.write_text(stale_state)
            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(restored)
            restored.load_state(str(state), overlay.protected_zones(),
                                overlay.protected_records())
            self.assertEqual(restored.zones["example.test."].all_active(), [])

    def test_stale_legacy_state_follows_renamed_zone_not_recreated_zone(self):
        config_zones = [{"name": "example.test", "records": [
            {"name": "@", "type": "A", "value": "192.0.2.1"},
        ]}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zones.yaml"
            state = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            zones.zones["example.test."].apply_remote(
                ResourceRecord(name="peer", rtype="A", ttl=300,
                               rdata={"value": "192.0.2.44"}, origin="peer")
            )
            zones.save_state(str(state))
            stale = yaml.safe_load(state.read_text())
            del stale["zones"][0]["generation"]
            overlay = ZoneConfig(str(path))
            overlay.load(zones)
            api = self.make_api(zones, state, overlay)
            self.assertEqual(dispatch(api, "PUT", "/api/v1/zones/example.test",
                                      {"name": "renamed.test"})[0], 200)
            self.assertEqual(dispatch(api, "POST", "/api/v1/zones",
                                      {"name": "example.test"})[0], 201)
            state.write_text(yaml.safe_dump(stale))
            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            overlay = ZoneConfig(str(path))
            overlay.load(restored)
            restored.load_state(str(state), overlay.protected_zones(),
                                overlay.protected_records(), overlay.legacy_generations)
            self.assertEqual(restored.zones["example.test."].all_active(), [])
            self.assertEqual({rr.name for rr in restored.zones["renamed.test."].all_active()},
                             {"", "peer"})

    def test_api_record_changes_are_persisted_and_identical_adds_are_idempotent(self):
        config_zones = [{
            "name": "example.test",
            "records": [{
                "name": "@", "type": "A", "ttl": 300, "value": "192.0.2.1",
            }],
        }]

        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            api = self.make_api(zones, state_file)
            record = {
                "name": "www",
                "type": "A",
                "ttl": 300,
                "rdata": {"value": "192.0.2.2"},
            }

            first_status, first = dispatch(
                api, "POST", "/api/v1/zones/example.test/records", record
            )
            duplicate_status, duplicate = dispatch(
                api, "POST", "/api/v1/zones/example.test/records", record
            )

            self.assertEqual(first_status, 201)
            self.assertEqual(duplicate_status, 200)
            self.assertEqual(first["uid"], duplicate["uid"])
            self.assertTrue(state_file.is_file())

            updated_status, updated = dispatch(
                api,
                "PUT",
                "/api/v1/zones/example.test/records",
                {
                    "uid": first["uid"],
                    "name": "www",
                    "type": "A",
                    "ttl": 600,
                    "rdata": {"value": "192.0.2.3"},
                },
            )
            self.assertEqual(updated_status, 200)
            self.assertEqual(updated["rdata"]["value"], "192.0.2.3")

            apex_uid = next(
                rr.uid for rr in zones.zones["example.test."].all_active()
                if rr.name == ""
            )
            self.assertEqual(
                dispatch(
                    api,
                    "PUT",
                    "/api/v1/zones/example.test/records",
                    {
                        "uid": apex_uid,
                        "name": "@",
                        "type": "A",
                        "ttl": 300,
                        "rdata": {"value": "192.0.2.9"},
                    },
                )[0],
                200,
            )

            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            restored.load_state(str(state_file))
            active = restored.zones["example.test."].all_active()
            self.assertEqual(len(active), 2)
            self.assertEqual(
                next(rr for rr in active if rr.name == "www").rdata["value"],
                "192.0.2.3",
            )
            self.assertEqual(
                next(rr for rr in active if rr.name == "").rdata["value"],
                "192.0.2.9",
            )

            restored_api = self.make_api(restored, state_file)
            self.assertEqual(
                dispatch(
                    restored_api,
                    "DELETE",
                    "/api/v1/zones/example.test/records",
                    {"uid": first["uid"]},
                )[0],
                200,
            )
            restored_again = ZoneStore("test")
            restored_again.load_from_config(config_zones)
            restored_again.load_state(str(state_file))
            remaining = restored_again.zones["example.test."].all_active()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0].rdata["value"], "192.0.2.9")

    def test_zone_add_rename_and_delete_persist_across_restart(self):
        config_zones = [{"name": "example.test", "records": []}]

        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            api = self.make_api(zones, state_file)

            self.assertEqual(
                dispatch(api, "POST", "/api/v1/zones", {"name": "new.test"})[0],
                201,
            )
            self.assertEqual(
                dispatch(
                    api, "PUT", "/api/v1/zones/example.test",
                    {"name": "moved.test"},
                )[0],
                200,
            )

            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            restored.load_state(str(state_file))
            self.assertEqual(set(restored.zones), {"new.test.", "moved.test."})

            api = self.make_api(restored, state_file)
            self.assertEqual(
                dispatch(api, "DELETE", "/api/v1/zones/moved.test")[0],
                200,
            )
            restored_again = ZoneStore("test")
            restored_again.load_from_config(config_zones)
            restored_again.load_state(str(state_file))
            self.assertEqual(set(restored_again.zones), {"new.test."})

    def test_recreated_configured_zone_stays_empty_after_restart(self):
        config_zones = [{
            "name": "example.test",
            "records": [{
                "name": "@", "type": "A", "ttl": 300, "value": "192.0.2.1",
            }],
        }]

        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "state.yaml"
            zones = ZoneStore("test")
            zones.load_from_config(config_zones)
            api = self.make_api(zones, state_file)
            self.assertEqual(
                dispatch(api, "DELETE", "/api/v1/zones/example.test")[0],
                200,
            )
            self.assertEqual(
                dispatch(api, "POST", "/api/v1/zones", {"name": "example.test"})[0],
                201,
            )

            restored = ZoneStore("test")
            restored.load_from_config(config_zones)
            restored.load_state(str(state_file))
            self.assertEqual(restored.zones["example.test."].all_active(), [])

    def test_invalid_and_duplicate_zone_operations_return_client_errors(self):
        zones = ZoneStore("test")
        zones.add_zone("example.test")
        api = self.make_api(zones, None)

        self.assertEqual(
            dispatch(api, "POST", "/api/v1/zones", {"name": "bad..test"})[0],
            400,
        )
        self.assertEqual(
            dispatch(api, "POST", "/api/v1/zones", {"name": "example.test"})[0],
            409,
        )
        self.assertEqual(
            dispatch(
                api, "PUT", "/api/v1/zones/example.test",
                {"name": "example.test"},
            )[0],
            200,
        )
        self.assertEqual(
            dispatch(api, "DELETE", "/api/v1/zones/missing.test")[0],
            404,
        )


if __name__ == "__main__":
    unittest.main()
