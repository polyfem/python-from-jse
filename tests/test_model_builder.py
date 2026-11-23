"""Exercise the public generation CLI on a project with no PolyFEM dependencies."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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

    def test_selection_helpers_follow_named_variants_in_relationship_producer(self):
        rels = self.root / "relationships.json"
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
                {"pointer": "/saved/*", "type": "object", "type_name": "Record", "required": ["key"]},
                {"pointer": "/saved/*/key", "type": "int"},
            ]
            self.schema.write_text(json.dumps(schema), encoding="utf-8")
            rels.write_text(json.dumps([{
                "namespace": "tag", "producer": f"sites[*].{field}", "consumer": "saved[*].key",
                "builder_api": "tag.save", "status": "required",
            }]), encoding="utf-8")
            self.generate("--relationships", rels)
            manifest = json.loads((self.out / "builder_api_manifest.json").read_text())
            name = "tag_" + variant.lower()
            self.assertEqual({name}, set(manifest["selection_rules"]))
            rule = manifest["selection_rules"][name]
            self.assertEqual(field, rule["field"])
            self.assertEqual({"key", argument}, set(rule["allowed_fields"]))
            self.assertEqual({"tag": "tag"}, manifest["namespaces"])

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

    def test_alias_file_shortcuts_and_relationship_file_groups(self):
        aliases = self.root / "api_aliases.json"
        aliases.write_text(json.dumps({"api_aliases": [], "shortcuts": {"temperature": ["reading"]}}))
        rels = self.root / "relationships.json"
        members = ["sensor", "probe"]
        config = {
            "id_groups": {"devices": {"members": members, "same_methods": True}, "reserved": {}},
            "relationships": [
                {"namespace": name, "producer": "tests", "consumer": "temperature.reading",
                 "builder_api": name + ".sample", "status": "required"}
                for name in members
            ],
        }
        rels.write_text(json.dumps(config))
        self.generate("--api-aliases", aliases, "--relationships", rels)
        self.assertEqual({"temperature": {"reading": 3.0}}, self.probe(
            "import json, generated_api as api; print(json.dumps(api.config(temperature_reading=3).as_dict()))"
        ))
        metadata = json.loads((self.out / "builder_api_manifest.json").read_text())
        self.assertEqual({"sensor": "devices", "probe": "devices", "reserved": "reserved"}, metadata["namespaces"])

        config["relationships"][1]["builder_api"] = "probe.other"
        rels.write_text(json.dumps(config))
        result = self.generate("--relationships", rels, success=False)
        self.assertIn("Relationship methods differ between sensor and probe", result.stdout)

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
