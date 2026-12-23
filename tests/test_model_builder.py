"""Exercise the public generation CLI on a project with no PolyFEM dependencies."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from generator.id_relationships import namespace_groups, parse_relationship_config
from generator.relationship_store import RelationshipBuilder, SelectionPool
from tests.generator_test_helpers import RUNNER_PATH


def sensor_spec(field):
    return [
        {"pointer": "/", "type": "object", "optional": [field, "tests"]},
        {"pointer": "/" + field, "type": "object", "optional": ["reading"]},
        {"pointer": "/" + field + "/reading", "type": "float"},
        {"pointer": "/tests", "type": "int"},
    ]


class ModelBuilderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.schema = self.root / "schema.json"
        self.schema.write_text(json.dumps(sensor_spec("temperature")), encoding="utf-8")

    def generate(self, *options, success=True):
        result = subprocess.run(
            [sys.executable, str(RUNNER_PATH), "--schema-file", str(self.schema),
             "--output-file", str(self.out / "generated_class.py"),
             "--api-output-file", str(self.out / "generated_api.py"), *map(str, options)],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(success, result.returncode == 0, result.stdout + result.stderr)
        return result

    def probe(self, code):
        # A new interpreter imports the files as a normal user would after regeneration.
        result = subprocess.run([sys.executable, "-c", code], cwd=self.out, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_api_tracks_changes_to_spec_in_same_directory(self):
        for name, old_name in [("temperature", "pressure"), ("pressure", "temperature"), ("humidity", "pressure")]:
            self.schema.write_text(json.dumps(sensor_spec(name)), encoding="utf-8")
            self.generate()
            result = self.probe(
                "import json, generated_api as api\n"
                "m = api.model()\n"
                f"model_cfg = m.{name}(reading=12).tests(5).config().as_dict()\n"
                f"factory_cfg = api.config({name}=api.{name}(reading=12), tests=5).as_dict()\n"
                f"for key in ['mesh', 'rhs', 'materials', {old_name!r}]:\n"
                "    assert not hasattr(m, key) and not hasattr(api, key), key\n"
                "print(json.dumps([model_cfg, factory_cfg]))"
            )
            expected = {name: {"reading": 12.0}, "tests": 5}
            self.assertEqual([expected, expected], result)

        schema = sensor_spec("humidity")
        schema[1]["optional"] = ["percent"]
        schema[2]["pointer"] = "/humidity/percent"
        schema[2]["type"] = "int"
        self.schema.write_text(json.dumps(schema), encoding="utf-8")
        self.generate()
        result = self.probe(
            "import json, generated_api as api\n"
            "from unittest import TestCase\n"
            "m = api.model()\n"
            "for method in (m.humidity, api.humidity):\n"
            "    TestCase().assertRaises(TypeError, method, reading=12)\n"
            "model_cfg = m.humidity(percent=12).config().as_dict()\n"
            "factory_cfg = api.config(humidity=api.humidity(percent=12)).as_dict()\n"
            "print(json.dumps([model_cfg, factory_cfg]))"
        )
        expected = {"humidity": {"percent": 12}}
        self.assertEqual([expected, expected], result)

    def test_hash_id_pool_handles_collisions_pending_writes_and_exhaustion(self):
        pool = SelectionPool({"sensor": "logs", "meter": "logs", "zone": "zone"}, hash_id_max=6)
        pool.reserve("sensor", 1)
        ids = {pool.allocate("meter").backend_id for _ in range(4)}
        self.assertEqual(4, len(ids))
        self.assertNotIn(1, ids)
        with self.assertRaisesRegex(ValueError, "No available"):
            with pool._assign("sensor") as pending:
                pool.allocate("meter")
        self.assertEqual(pending.backend_id, pool.allocate("meter").backend_id)
        self.assertEqual(set(range(1, 7)), ids | {1, pending.backend_id})
        with self.assertRaisesRegex(ValueError, "No available"):
            pool.allocate("sensor")
        self.assertIn(pool.allocate("zone").backend_id, range(1, 7))

    def write_station_schema(self):
        self.schema.write_text(json.dumps([
            {"pointer": "/", "type": "object", "optional": ["sites", "notes"]},
            {"pointer": "/sites", "type": "list"},
            {"pointer": "/sites/*", "type": "object", "type_name": "Station", "optional": ["zone"]},
            {"pointer": "/sites/*/zone", "type": "int"},
            {"pointer": "/notes", "type": "list"},
            {"pointer": "/notes/*", "type": "object", "type_name": "Note", "required": ["key"]},
            {"pointer": "/notes/*/key", "type": "int"},
        ]), encoding="utf-8")

    def test_configured_hash_range_reaches_the_generated_builder(self):
        self.write_station_schema()
        config = self.root / "builder.json"
        rels = self.root / "relationships.json"
        rels.write_text(json.dumps({"probe": {
            "producer": "sites[*].zone", "whole_selection": True, "methods": {"save": "notes[*].key"},
        }}))
        config.write_text(json.dumps({"builder": {"hash_id_max": 0}}))
        result = self.generate("--overrides", config, "--relationships", rels, success=False)
        self.assertIn("hash_id_max", result.stdout + result.stderr)
        config.write_text(json.dumps({"builder": {"hash_id_max": 3}}))
        self.generate("--overrides", config, "--relationships", rels)
        self.assertEqual([1, 2, 3], self.probe(
            "import json, generated_api as api\n"
            "from unittest import TestCase\n"
            "m = api.model(id_strategy='hash')\n"
            "for _ in range(3): m.station().probe_all().save({})\n"
            "data = m.config().as_dict()\n"
            "assert [s['zone'] for s in data['sites']] == [n['key'] for n in data['notes']]\n"
            "TestCase().assertRaisesRegex(ValueError, 'No available', m.station().probe_all)\n"
            "print(json.dumps(sorted(s['zone'] for s in data['sites'])))"
        ))

    def test_external_tags_bind_using_the_declared_consumer_key(self):
        methods = SimpleNamespace(METHOD_GROUPS={}, WHOLE_SELECTION_RULES={}, SHAREABLE_NAMESPACES=())
        store = RelationshipBuilder(
            SimpleNamespace(config=dict), methods=methods, namespaces={"region": "region"},
            relationships=[{"namespace": "region", "builder_api": "region.save",
                            "producer": "sites[*].zones", "consumer": "saved[*].key"}],
        )
        owner = store._register_record("sites[*]", {})
        handle = store._select_existing_tag(
            owner, "region", "zones", [4, 11], tag=4, factory=dict, fields={"source": "survey"},
        )
        store.bind("region.save", handle.selection_ref, {"note": "west"})
        self.assertEqual(store.config()["saved"], [{"note": "west", "key": 4}])
        self.assertEqual(store._allocate_selection("region").backend_id, 12)

    def test_config_assembly_merges_bound_objects_before_finalizing(self):
        methods = SimpleNamespace(METHOD_GROUPS={}, WHOLE_SELECTION_RULES={}, SHAREABLE_NAMESPACES=())
        store = RelationshipBuilder(
            SimpleNamespace(config=dict), methods=methods, namespaces={"tag": "tag"},
            relationships=[{
                "namespace": "tag", "builder_api": "tag.save",
                "producer": "sites[*].region", "consumer": "report.entries[*].key",
            }],
        )
        store.bind("tag.save", store._allocate_selection("tag"), {"note": "west"})

        def add_title(values, report):
            report["title"] = values.pop("title")

        def finish(values, defaulted):
            self.assertEqual(values["report"]["entries"], [{"note": "west", "key": 1}])
            values["used_defaults"] = sorted(defaulted)

        report = {"unit": "m"}
        for overrides, expected_defaults in [({}, ["sites"]), ({"sites": []}, [])]:
            cfg = store._assemble_config(
                {**overrides, "report": report, "title": "survey"},
                defaults={"sites": lambda: ["station"]}, object_sections={"report": add_title}, finalize=finish,
            )
            self.assertEqual(cfg, {
                "sites": overrides.get("sites", ["station"]), "used_defaults": expected_defaults,
                "report": {"unit": "m", "title": "survey", "entries": [{"note": "west", "key": 1}]},
            })
        self.assertEqual(report, {"unit": "m"})

    def test_selection_helpers_follow_named_variants_in_relationship_producer(self):
        rels = self.root / "relationships.json"
        overrides = self.root / "overrides.json"
        overrides.write_text(json.dumps({
            "builder": {"handle_scopes": {"Station": [None, "tag"], "SavedRecord": ["tag"]}},
        }), encoding="utf-8")
        for field, variant, argument in [("regions", "Band", "width"), ("zones", "Arc", "radius")]:
            pointer = f"/sites/*/{field}"
            schema = [
                {"pointer": "/", "type": "object", "optional": ["sites", "saved"]},
                {"pointer": "/sites", "type": "list"},
                {"pointer": "/sites/*", "type": "object", "type_name": "Station", "optional": [field]},
                {"pointer": pointer, "type": "list"},
                {"pointer": pointer + "/*", "type": "object", "type_name": variant, "required": ["key", argument]},
                {"pointer": pointer + "/*/key", "type": "int"},
                {"pointer": pointer + "/*/" + argument, "type": "float"},
                {"pointer": "/saved", "type": "list"},
                {"pointer": "/saved/*", "type": "object", "type_name": "Record", "required": ["key"], "optional": ["note"]},
                {"pointer": "/saved/*/key", "type": "int"},
                {"pointer": "/saved/*/note", "type": "string"},
            ]
            self.schema.write_text(json.dumps(schema), encoding="utf-8")
            rels.write_text(json.dumps([{
                "namespace": "tag", "producer": f"sites[*].{field}", "consumer": "saved[*].key",
                "builder_api": "tag.save", "status": "required",
            }]), encoding="utf-8")
            manifest_dir = self.out if variant == "Band" else self.root / "metadata"
            self.generate("--relationships", rels, "--manifest-dir", manifest_dir, "--overrides", overrides)
            manifest = json.loads((manifest_dir / "builder_api_manifest.json").read_text())
            name = "tag_" + variant.lower()
            self.assertEqual({name}, set(manifest["selection_rules"]))
            rule = manifest["selection_rules"][name]
            self.assertEqual(field, rule["field"])
            self.assertEqual({"key", argument}, set(rule["allowed_fields"]))
            self.assertEqual({"tag": "tag"}, manifest["namespaces"])
            exported = self.probe(
                "import json, generated_api as api\n"
                "from handle_methods import StationMethods, SavedRecordMethods\n"
                "from unittest import TestCase\n"
                "assert StationMethods.save is SavedRecordMethods.save\n"
                f"assert callable(StationMethods.{name}) and not hasattr(SavedRecordMethods, {name!r})\n"
                "model = api.model()\n"
                f"station = model.station({field}=[{{'key': 7, '{argument}': 1}}])\n"
                f"TestCase().assertRaises(TypeError, station.{name}, unknown=2)\n"
                f"station.{name}({argument}=2).save(note='west')\n"
                f"station.{name}({argument}=2).save(note='west')\n"
                f"model.station().{name}({argument}=2).save(note='east')\n"
                "print(json.dumps(model.config().as_dict()))"
            )
            self.assertEqual(exported, {
                "sites": [{field: [{"key": 7, argument: 1}, {"key": 8, argument: 2}]},
                          {field: [{"key": 9, argument: 2}]}],
                "saved": [{"key": 8, "note": "west"}, {"key": 9, "note": "east"}],
            })
            mixed = self.probe(
                "import json, generated_api as api\n"
                "model = api.model()\n"
                "station = model.station()\n"
                f"model.sites([api.station({field}=[{{'key': 12, '{argument}': 1}}])])\n"
                f"station.{name}({argument}=2).save(note='west')\n"
                "print(json.dumps(model.config().as_dict()))"
            )
            self.assertEqual(mixed["sites"], [{field: [{"key": 12, argument: 1}]}, {field: [{"key": 13, argument: 2}]}])
            self.assertEqual(mixed["saved"], [{"key": 13, "note": "west"}])

    def test_whole_selection_uses_the_configured_producer_and_consumer_key(self):
        self.write_station_schema()
        relationships = self.root / "relationships.json"
        config = {"whole_selections": ["tag"], "relationships": [{
            "namespace": "tag", "producer": "sites[*].zone", "consumer": "notes[*].key",
            "builder_api": "tag.save", "status": "required",
        }]}
        relationships.write_text(json.dumps(config), encoding="utf-8")
        self.generate("--relationships", relationships)
        result = self.probe(
            "import inspect, json, generated_api as api\n"
            "from handle_methods import METHOD_GROUPS\n"
            "from relationship_store import WholeSelectionOwner\n"
            "class DirectStation(WholeSelectionOwner, METHOD_GROUPS['tag']): pass\n"
            "model = api.model()\n"
            "station = model.station()\n"
            "assert tuple(inspect.signature(station.tag_all).parameters) == ('key',)\n"
            "station.tag_all(key=7).save({})\n"
            "assert station.tag_all().selection_ref.backend_id == 7\n"
            "assert DirectStation(model, station.owner_id).save({}).selection_ref.backend_id == 7\n"
            "other = model.station()\n"
            "assert DirectStation(model, other.owner_id).save({}).selection_ref.backend_id == 8\n"
            "print(json.dumps(model.config().as_dict()))"
        )
        self.assertEqual({"sites": [{"zone": 7}, {"zone": 8}], "notes": [{"key": 7}, {"key": 8}]}, result)
        del config["whole_selections"]
        relationships.write_text(json.dumps(config), encoding="utf-8")
        self.generate("--relationships", relationships)
        self.assertFalse(self.probe(
            "import json, generated_api as api; print(json.dumps(hasattr(api.model().station(), 'tag_all')))"
        ))

    def test_project_section_hook_follows_the_spec_without_importing_the_adapter(self):
        self.out.mkdir()
        (self.out / "adapter.py").write_text(
            "class Builder:\n"
            "    def __init__(self, api): pass\n"
            "    def _section_temperature(self) -> int: return 42\n",
            encoding="utf-8",
        )
        config = self.root / "builder.json"
        config.write_text(json.dumps({"builder": {"base": "adapter.Builder", "source_root": "out"}}))
        self.generate("--overrides", config)
        source = (self.out / "generated_api.py").read_text(encoding="utf-8")
        self.assertNotIn("def temperature(self", source)
        self.assertEqual(42, self.probe("import generated_api as api; print(api.model().temperature())"))

        self.schema.write_text(json.dumps(sensor_spec("humidity")), encoding="utf-8")
        self.generate("--overrides", config)
        self.assertFalse(self.probe(
            "import json, generated_api as api; print(json.dumps(hasattr(api.model(), 'temperature')))"
        ))

    def test_item_factories_use_the_container_or_variant_signature(self):
        self.schema.write_text(json.dumps([
            {"pointer": "/", "type": "object", "optional": ["sensors"]},
            {"pointer": "/sensors", "type": "list"},
            {"pointer": "/sensors/*", "type": "object", "type_name": "Indoor", "optional": ["room"]},
            {"pointer": "/sensors/*/room", "type": "string"},
            {"pointer": "/sensors/*", "type": "object", "type_name": "Outdoor", "optional": ["zone"]},
            {"pointer": "/sensors/*/zone", "type": "string"},
        ]))
        self.out.mkdir()
        (self.out / "adapter.py").write_text(
            "from typing import Callable, TypeAlias\n"
            "class Builder:\n"
            "    _item_sensors_signature: TypeAlias = Callable[[], str]\n"
            "    _item_sensors_outdoor_signature: TypeAlias = Callable[[], int]\n"
            "    def __init__(self, api): pass\n"
            "    def _item_sensors(self, name, /): return 42 if name == 'outdoor' else name\n"
        )
        config = self.root / "builder.json"
        config.write_text(json.dumps({"builder": {"base": "adapter.Builder", "source_root": "out"}}))
        self.generate("--overrides", config)
        source = (self.out / "generated_api.py").read_text(encoding="utf-8")
        for name, signature in [("indoor", "_item_sensors_signature"), ("outdoor", "_item_sensors_outdoor_signature")]:
            self.assertIn(f'{name} = _typing.cast("_BaseModelBuilder.{signature}"', source)
        self.assertEqual(["indoor", 42], self.probe(
            "import json, generated_api as api; print(json.dumps([api.model().indoor(), api.model().outdoor()]))"
        ))

    def test_item_return_rule_drives_signatures_and_runtime(self):
        self.schema.write_text(json.dumps([
            {"pointer": "/", "type": "object", "optional": ["sensors"]},
            {"pointer": "/sensors", "type": "list"},
            *[{"pointer": "/sensors/*", "type": "object", "type_name": name,
               "optional": ["remote", "key", "channel"]} for name in ("Indoor", "Outdoor")],
            {"pointer": "/sensors/*/remote", "type": "bool"},
            {"pointer": "/sensors/*/key", "type": "int"},
            {"pointer": "/sensors/*/channel", "type": "int"},
        ]))
        self.out.mkdir()
        (self.out / "adapter.py").write_text(
            "class Sensor:\n    def __init__(self, owner, fields): self.data = [owner, fields]\n"
            "class Group:\n    def __init__(self, record): self.record = record\n"
            "class Builder:\n"
            "    sensor = Sensor\n    group = Group\n"
            "    def __init__(self, api): pass\n"
            "    def _item_sensors(self, name, **fields):\n"
            "        from handle_methods import make_sensors_handle\n"
            "        return make_sensors_handle(self, name, fields, 'device-1', name)\n"
        )
        rule = {"flag": "remote",
                "false": {"field": "key", "missing": "Sensor", "positive_int": "Sensor", "other": "Group"},
                "true": {"field": "channel", "missing": {"default": "Group", "outdoor": None},
                         "positive_int": "Sensor", "other": None},
                "constructors": {"Sensor": {"factory": "sensor", "args": ["owner_id", "fields"]},
                                 "Group": {"factory": "group", "args": ["record"]}}}
        config = self.root / "builder.json"
        for outdoor in (None, "Sensor"):
            rule["true"]["missing"]["outdoor"] = outdoor
            config.write_text(json.dumps({"builder": {"base": "adapter.Builder", "source_root": "out",
                                                      "item_returns": {"sensors": rule}}}))
            self.generate("--overrides", config)
            source = (self.out / "generated_api.py").read_text()
            arg = "_project_handles.Sensor" if outdoor else "None"
            self.assertIn(f'outdoor = _typing.cast("_SensorsFactory[{arg}]"', source)
            self.assertEqual(7, source.count("@_typing.overload"))
            self.assertEqual(["Sensor", "Group", "Group", outdoor or "NoneType", "Sensor", "NoneType"], self.probe(
                "import json, generated_api as api\nm = api.model()\n"
                "items = [m.indoor(), m.indoor(key=-5), m.indoor(remote=True), m.outdoor(remote=True), "
                "m.outdoor(remote=True, channel=8), m.outdoor(remote=True, channel=-5)]\n"
                "assert items[4].data == ['device-1', {'remote': True, 'channel': 8}]\n"
                "assert items[1].record == 'indoor'\n"
                "print(json.dumps([type(item).__name__ for item in items]))"
            ))

    def test_alias_file_shortcuts_and_relationship_file_groups(self):
        aliases = self.root / "api_aliases.json"
        aliases.write_text(json.dumps({"api_aliases": [], "shortcuts": {"temperature": ["reading"]}}))
        rels = self.root / "relationships.json"
        producers = {"sensor": "tests", "probe": "temperature.reading"}
        config = {
            "id_groups": {"devices": {"members": list(producers), "same_methods": True}, "reserved": {}},
            "relationships": [
                {"namespace": name, "producer": source, "consumer": "temperature.reading",
                 "builder_api": name + ".sample", "status": "required"}
                for name, source in producers.items()
            ],
        }
        rels.write_text(json.dumps(config))
        self.generate("--api-aliases", aliases, "--relationships", rels)
        self.assertEqual({"temperature": {"reading": 3.0}}, self.probe(
            "import json, generated_api as api; print(json.dumps(api.config(temperature_reading=3).as_dict()))"
        ))
        metadata = json.loads((self.out / "builder_api_manifest.json").read_text())
        self.assertEqual({"sensor": "devices", "probe": "devices", "reserved": "reserved"}, metadata["namespaces"])

        handles = (self.out / "handle_methods.py").read_bytes()
        shared = {"producers": producers, "methods": {"sample": "temperature.reading"}, "status": "required"}
        rels.write_text(json.dumps({**config, "relationships": [shared]}))
        self.generate("--api-aliases", aliases, "--relationships", rels)
        self.assertEqual(metadata, json.loads((self.out / "builder_api_manifest.json").read_text()))
        self.assertEqual(handles, (self.out / "handle_methods.py").read_bytes())

        config["relationships"][1]["builder_api"] = "probe.other"
        rels.write_text(json.dumps(config))
        result = self.generate("--relationships", rels, success=False)
        self.assertIn("Relationship methods differ between sensor and probe", result.stdout)

    def test_selection_config_generates_the_same_files_as_legacy_rules(self):
        rels = self.root / "relationships.json"
        selections = {
            "reading": {"producer": "tests", "api": "device", "methods": {"save": "temperature.reading"}},
            "probe": {"producer": "tests", "same_methods_as": "sensor"},
            "sensor": {"producer": "temperature.reading", "methods": {"sample": "temperature.reading"}},
            "reserved": {"producer": "tests"},
            "shared_id_counters": [["sensor", "probe"]],
        }
        legacy = {
            "relationships": [
                {"namespace": "reading", "producer": "tests", "consumer": "temperature.reading",
                 "builder_api": "device.save", "status": "required"},
                {"producers": {"probe": "tests", "sensor": "temperature.reading"},
                 "methods": {"sample": "temperature.reading"}, "status": "required"},
            ],
            "id_groups": {"sensor": {"members": ["sensor", "probe"], "same_methods": True},
                          "reserved": {"producer": "tests"}},
        }

        def generate_files(config):
            rels.write_text(json.dumps(config))
            self.generate("--relationships", rels)
            return {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}

        self.assertEqual(generate_files(legacy), generate_files(selections))

    def test_method_reuse_is_independent_of_counter_sharing(self):
        config = {
            "sensor": {"producer": "sensors[*].id", "whole_selection": True, "methods": {"save": "logs[*].id"}},
            "probe": {"producer": "probes[*].id", "same_methods_as": "sensor"},
            "reserved": {"producer": "labels[*].id"},
            "shared_id_counters": [["reserved", "sensor"]],
        }
        rows, rules = parse_relationship_config(config)
        self.assertEqual(["sensor"], rules["whole_selections"])
        self.assertEqual(["sensor.save", "probe.save"], [row["builder_api"] for row in rows])
        self.assertEqual("probes[*].id", rows[1]["producer"])
        pool = SelectionPool(namespace_groups(rows, rules))
        pool.reserve("reserved", 7)
        self.assertEqual(8, pool.allocate("sensor").backend_id)
        self.assertEqual(1, pool.allocate("probe").backend_id)

    def test_one_producer_can_expose_methods_in_multiple_api_scopes(self):
        selection = {"producer": "sites[*].zone", "methods": {"save": "notes[*].key"}}
        rows, _ = parse_relationship_config({"zone": {**selection, "api": ["station", "zone"]}})
        self.assertEqual(["station.save", "zone.save"], [r["builder_api"] for r in rows])
        self.assertEqual([{"namespace": "zone", "producer": "sites[*].zone", "consumer": "notes[*].key",
                           "builder_api": scope + ".save", "status": "required"}
                          for scope in ("station", "zone")], rows)
        for invalid in ([], ["station", "station"], ["station", "not.valid"], [None], {}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "api"):
                parse_relationship_config({"zone": {**selection, "api": invalid}})

    def test_invalid_named_selections_are_rejected(self):
        sensor = {"producer": "tests", "methods": {"save": "temperature.reading"}}
        probe = {"producer": "tests", "same_methods_as": "sensor"}
        for changes, reason in [
            ({"probe": {**probe, "same_methods_as": "missing"}}, "same_methods_as"),
            ({"sensor": {**probe, "same_methods_as": "probe"}}, "Circular"),
            ({"probe": {**probe, "methods": sensor["methods"]}}, "same_methods_as"),
            ({"sensor": {"producer": "tests"}}, "methods"),
            ({"sensor": {**sensor, "methods": {"bad.name": "tests"}}}, "methods"),
            ({"sensor": {**sensor, "whole_selection": "false"}}, "boolean"),
            ({"sensor": {**sensor, "method": {}}}, "Unknown options"),
            ({"shared_id_counters": [["sensor", "missing"]]}, "Unknown"),
            ({"shared_id_counters": [["sensor", "probe"], ["probe", "sensor"]]}, "repeated"),
            ({"shared_id_counters": ["sensor", "probe"]}, "at least two"),
            ({"relationships": []}, "mix"),
        ]:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                parse_relationship_config({"sensor": sensor, "probe": probe, **changes})

    def test_failed_rule_preserves_outputs_and_removing_config_clears_metadata(self):
        rels = self.root / "relationships.json"
        rule = {"namespace": "instrument", "producer": "tests", "consumer": "temperature.reading",
                "builder_api": "sensor.reading", "status": "required"}
        rels.write_text(json.dumps([rule]), encoding="utf-8")
        self.generate("--relationships", rels)
        manifest = self.out / "builder_api_manifest.json"
        self.assertEqual("instrument", json.loads(manifest.read_text())["relationships"][0]["namespace"])
        original = {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}

        self.schema.write_text(json.dumps(sensor_spec("humidity")), encoding="utf-8")
        error = self.generate("--relationships", rels, success=False)
        self.assertIn("temperature.reading", error.stdout)
        self.assertEqual(original, {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()})
        # Removing relationships preserves separately configured ID groups.
        overrides = self.root / "builder.json"
        overrides.write_text(json.dumps({"builder": {"namespaces": {"instrument": "sensor"}}}))
        self.generate("--overrides", overrides)
        metadata = json.loads(manifest.read_text())
        self.assertEqual([], metadata["relationships"])
        self.assertEqual({"instrument": "sensor"}, metadata["namespaces"])
        self.generate()
        self.assertFalse(manifest.exists())
        self.assertEqual({"humidity": {"reading": 1.0}}, self.probe(
            "import json, generated_api as api; print(json.dumps(api.model().humidity(reading=1).config().as_dict()))"
        ))
