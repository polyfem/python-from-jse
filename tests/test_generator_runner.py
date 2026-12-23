"""Tests for the generation CLI, default paths, and config-file handling.

These tests cover the standalone default schema, schema patch inputs, optional
project config, and generated package import behavior.
"""

import contextlib
import importlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.generator_test_helpers import (
    PROJECT_ROOT,
    RUNNER_PATH,
    import_generator,
    import_runner,
    module_from_generated_text,
)


class GeneratorRunnerTests(unittest.TestCase):
    def test_required_hints_follow_named_variants_in_an_included_spec(self):
        runner = import_runner("generate_required_hints")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            schema = folder / "spec.json"
            schema.write_text(json.dumps([
                {"pointer": "/", "type": "object"},
                {"pointer": "/sensors", "type": "list"},
                {"pointer": "/sensors/*", "type": "include", "spec_file": "probe.json"},
            ]), encoding="utf-8")
            rules = folder / "export.json"
            rules.write_text('{"required_field_hints": {"sensors": "kind"}}', encoding="utf-8")
            output = folder / "generated_class.py"
            for field in ("reading", "voltage"):
                (folder / "probe.json").write_text(json.dumps([
                    {"pointer": "/", "type": "object", "type_name": "Probe", "required": ["kind", field, "unit"]},
                    {"pointer": "/", "type": "object", "type_name": "Probe", "required": ["kind", "samples"]},
                    {"pointer": "/kind", "type": "string", "options": ["Probe"]},
                    {"pointer": f"/{field}", "type": "float"},
                    {"pointer": "/unit", "type": "string"},
                    {"pointer": "/samples", "type": "int"},
                ]), encoding="utf-8")
                runner.main(["--schema-file", str(schema), "--backend-export", str(rules),
                             "--output-file", str(output), "--api-output-file", str(folder / "generated_api.py")])
                manifest = json.loads((folder / "class_tree_manifest.json").read_text(encoding="utf-8"))
                probe = next(row for row in manifest if row["class_path"] == "Root.Sensors.Probe")
                self.assertEqual(probe["params"], ["kind", field, "unit", "samples"])
                self.assertEqual(probe["alternatives"], [
                    {"required": ["kind", field, "unit"], "optional": []},
                    {"required": ["kind", "samples"], "optional": []},
                ])
                self.assertNotIn("required", probe)
                hint = module_from_generated_text(output.read_text(encoding="utf-8")).required_fields_hint
                self.assertEqual(hint({"sensors": [{"kind": "Probe", "samples": 0}, {"kind": "Probe"}]}),
                                 f"sensors[1] (Probe) requires both {field} and unit, or samples.")
                self.assertIsNone(hint({"sensors": {"kind": "Probe", field: 0, "unit": "V"}}))
                self.assertIsNone(hint({"sensors": [None, {"kind": []}, {"kind": "Other"}]}))

    def test_hidden_python_field_remains_in_backend_hint(self):
        generator = import_generator("hidden_hint")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            schema = folder / "spec.json"
            schema.write_text(json.dumps([
                {"pointer": "/", "type": "object", "optional": ["parts"]},
                {"pointer": "/parts", "type": "list"},
                {"pointer": "/parts/*", "type": "object", "type_name": "Part", "required": ["kind", "serial"]},
                {"pointer": "/parts/*/kind", "type": "string"},
                {"pointer": "/parts/*/serial", "type": "int"},
            ]), encoding="utf-8")
            code = generator.generate(
                schema, folder / "generated_class.py", folder / "generated_api.py",
                generator_overrides={
                    "exclude_paths": ["/parts/*/serial"],
                    "backend_export": {"required_field_hints": {"parts": "kind"}},
                },
            )
            manifest = json.loads((folder / "class_tree_manifest.json").read_text(encoding="utf-8"))
            part = next(row for row in manifest if row["class_path"] == "Root.Parts.Part")
            self.assertEqual(part["required"], ["kind"])
            hint = module_from_generated_text(code).required_fields_hint
            self.assertEqual(hint({"parts": [{"kind": "Part"}]}), "parts[0] (Part) requires serial.")

    def test_manifest_keeps_per_alternative_fields_and_nested_list_lengths(self):
        generator = import_generator("manifest_constraints")
        schema = [
            {"pointer": "/", "type": "object", "required": ["regions"], "optional": ["count"]},
            {"pointer": "/count", "type": "int", "min": 0, "max": 3},
            {"pointer": "/regions", "type": "list", "min": 0},
            {"pointer": "/regions/*", "type": "object", "#type_name": "box",
             "required": ["corners"], "optional": ["relative"]},
            {"pointer": "/regions/*", "type": "object", "#type_name": "span",
             "required": ["start"], "optional": ["width"]},
            {"pointer": "/regions/*", "type": "object", "#type_name": "span",
             "required": ["end"], "optional": ["height"]},
            {"pointer": "/regions/*/corners", "type": "list", "min": 2, "max": 2},
            {"pointer": "/regions/*/corners/*", "type": "list", "max": 3},
            {"pointer": "/regions/*/corners/*/*", "type": "float"},
            {"pointer": "/regions/*/relative", "type": "bool", "default": False},
            *({"pointer": f"/regions/*/{name}", "type": "float"} for name in ("start", "end", "width", "height")),
        ]
        root = generator.build_tree(schema)
        rows = {row["class_path"]: row for row in generator.class_tree_manifest(root)}
        self.assertEqual(rows["Root"]["list_lengths"], {"regions": {"min": 0}})
        box = rows["Root.Regions.Box"]
        self.assertEqual(box["required"], ["corners"])
        self.assertEqual(box["optional"], ["relative"])
        self.assertEqual(box["list_lengths"], {"corners": {"min": 2, "max": 2}, "corners/*": {"max": 3}})
        self.assertEqual(rows["Root.Regions.Span"]["alternatives"], [
            {"required": ["start"], "optional": ["width"]},
            {"required": ["end"], "optional": ["height"]},
        ])
        self.assertNotIn("list_lengths", rows["Root.Regions.Span"])

    def test_file_paths_follow_typed_fields_of_registered_id_sources(self):
        runner = import_runner("generate_file_paths")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            schema = folder / "spec.json"
            schema.write_text(json.dumps([
                {"pointer": "/", "type": "object", "optional": ["sites", "output"]},
                {"pointer": "/sites", "type": "list"},
                {"pointer": "/sites/*", "type": "object", "optional": ["regions"]},
                {"pointer": "/sites/*/regions", "type": "file"},
                {"pointer": "/sites/*/regions", "type": "list"},
                {"pointer": "/sites/*/regions/*", "type": "object", "required": ["source"]},
                {"pointer": "/sites/*/regions/*/source", "type": "file"},
                {"pointer": "/output", "type": "file"},
            ]), encoding="utf-8")
            relationships = folder / "relationships.json"
            relationships.write_text(json.dumps({
                "id_groups": {"region": {"producer": "sites[*].regions"}}, "relationships": [],
            }), encoding="utf-8")
            output = folder / "generated_class.py"
            runner.main(["--schema-file", str(schema), "--relationships", str(relationships),
                         "--output-file", str(output), "--api-output-file", str(folder / "generated_api.py")])
            resolve = module_from_generated_text(output.read_text(encoding="utf-8")).resolve_backend_files
            file = folder / "labels.txt"
            file.touch()
            for value, expected in [
                (file.name, str(file)), ({"source": file.name}, {"source": str(file)}),
                ([{"source": file.name}], [{"source": str(file)}]), (7, 7), ("missing.txt", "missing.txt"),
            ]:
                payload = {"sites": [{"regions": value}], "output": file.name}
                resolve(payload, schema)
                self.assertEqual(payload, {"sites": [{"regions": expected}], "output": file.name})

    def test_backend_export_uses_project_paths_and_included_schema_defaults(self):
        runner = import_runner("generate_backend_export")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            schema = folder / "schema.json"
            schema.write_text(json.dumps([
                {"pointer": "/", "type": "object"},
                {"pointer": "/groups", "type": "list"},
                {"pointer": "/groups/*", "type": "object"},
                {"pointer": "/groups/*/key", "type": "int"},
                {"pointer": "/groups/*/scores", "type": "list"},
                {"pointer": "/groups/*/scores/*", "type": "int"},
                {"pointer": "/inherits", "type": "string"},
                {"pointer": "/opts", "type": "include", "spec_file": "opts.json"},
            ]), encoding="utf-8")
            options = folder / "opts.json"
            rules = folder / "export.json"
            rules.write_text(json.dumps({
                "rename_fields": {"/opts/rank": "level", "/groups/*/label": "key"},
                "unwrap_singletons": ["/groups/*/scores"],
                "unwrap_singletons_without": {"/groups": "key"},
                "omit_defaults": {"/opts": ["level"]},
                "runtime_defaults": ["/opts/level"],
                "settings_profiles": {
                    "generated": {"apply_export_rules": True, "omit_nulls": True},
                    "patch": {"omit_fields": ["scratch"], "omit_nulls": True, "keep_nulls_when": "inherits"},
                },
                "omit_empty_objects": ["/opts"],
            }), encoding="utf-8")
            output = folder / "generated_class.py"
            args = ["--schema-file", str(schema), "--backend-export", str(rules),
                    "--output-file", str(output), "--api-output-file", str(folder / "generated_api.py")]
            for default in (3, 4):
                options.write_text(json.dumps([
                    {"pointer": "/", "type": "object"},
                    {"pointer": "/level", "type": "int", "default": default},
                ]), encoding="utf-8")
                self.assertEqual(0, runner.main(args))
                generated = module_from_generated_text(output.read_text(encoding="utf-8"))
                self.assertEqual({"/opts/level": default}, generated.RUNTIME_DEFAULTS)
                export = generated.apply_backend_export
                untagged = {"groups": [{"scores": [8]}], "opts": {"rank": default}}
                export(untagged)
                self.assertEqual({"groups": {"scores": 8}}, untagged)
                tagged = {"groups": [{"label": 7}], "opts": {"rank": default, "level": -1}}
                export(tagged)
                self.assertEqual({"groups": [{"key": 7}], "opts": {"level": -1}}, tagged)

                payload = {"opts": {"rank": default}, "inherits": "base.json", "scratch": 2, "data": [None]}
                self.assertEqual(generated.export_backend_settings(payload, profile="patch"),
                                 {"opts": {"level": default}, "inherits": "base.json", "data": [None]})
                self.assertEqual(generated.export_backend_settings(payload),
                                 {"inherits": "base.json", "scratch": 2, "data": []})
                self.assertEqual(payload["opts"], {"rank": default})
                self.assertEqual(payload["data"], [None])

            # A value equal to the schema default can still override an inherited value.
            config = json.loads(rules.read_text(encoding="utf-8"))
            config["keep_defaults_when"] = "inherits"
            rules.write_text(json.dumps(config), encoding="utf-8")
            self.assertEqual(0, runner.main(args))
            generated = module_from_generated_text(output.read_text(encoding="utf-8"))
            inherited = {"inherits": "base.json", "opts": {"rank": 4}, "groups": [{"scores": [8]}]}
            self.assertEqual(generated.export_backend_settings(inherited),
                             {"inherits": "base.json", "opts": {"level": 4}, "groups": {"scores": 8}})
            self.assertEqual(generated.export_backend_settings({"opts": {"level": 4}}), {})
            self.assertEqual(generated.export_backend_settings({"inherits": "base.json", "opts": {}}),
                             {"inherits": "base.json", "opts": {}})

            previous = output.read_bytes()
            rules.write_text('{"keep_defaults_when": "missing"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "/missing"):
                runner.main(args)
            self.assertEqual(previous, output.read_bytes())

            rules.write_text('{"omit_defaults": {"/opts": ["removed"]}}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "/opts/removed"):
                runner.main(args)
            self.assertEqual(previous, output.read_bytes())

    def test_default_paths_target_standalone_example_and_generated_dir(self):
        generator = import_generator("json_to_tree_default_standalone_outputs")

        self.assertEqual(
            PROJECT_ROOT / "examples" / "basic_generation" / "input-spec.json",
            generator.DEFAULT_SCHEMA_FILE,
        )
        self.assertEqual(
            PROJECT_ROOT / "generated" / "generated_class.py",
            generator.DEFAULT_OUTPUT_FILE,
        )
        self.assertEqual(
            PROJECT_ROOT / "generated" / "generated_api.py",
            generator.DEFAULT_API_OUTPUT_FILE,
        )

    def test_generated_api_imports_generated_class_as_package_sibling(self):
        generator = import_generator("json_to_tree_package_import")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["contact"]},
            {"pointer": "/contact", "type": "object", "optional": ["enabled"]},
            {"pointer": "/contact/enabled", "type": "bool", "default": False},
        ])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            package_root = tmp_path / "sample_package"
            generated_dir = package_root / "generated_api"
            generated_dir.mkdir(parents=True)
            (package_root / "__init__.py").write_text("", encoding="utf-8")
            (generated_dir / "__init__.py").write_text("", encoding="utf-8")
            (generated_dir / "generated_class.py").write_text(
                generator.generated_class_text(root),
                encoding="utf-8",
            )
            (generated_dir / "generated_api.py").write_text(
                generator.generated_api_text(root),
                encoding="utf-8",
            )

            sys.path.insert(0, str(tmp_path))
            try:
                module = importlib.import_module("sample_package.generated_api.generated_api")
            finally:
                sys.path.remove(str(tmp_path))
                for name in list(sys.modules):
                    if name.startswith("sample_package"):
                        sys.modules.pop(name, None)

        self.assertEqual({"contact": {"enabled": True}}, module.config(contact={"enabled": True}).as_dict())

    def test_generated_api_loads_model_builder_without_bare_imports(self):
        generator = import_generator("json_to_tree_pylance_model_builder")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["geometry"]},
            {"pointer": "/geometry", "type": "object"},
        ])

        text = generator.generated_api_text(root)

        self.assertNotIn("spec_from_file_location", text)
        self.assertNotIn("model_builder.py", text)
        self.assertNotIn("from model_builder import", text)
        self.assertNotIn("sys.path.insert", text)

    def test_schema_patch_add_field_updates_class_tree_and_report(self):
        generator = import_generator("json_to_tree_schema_patch")
        schema = [
            {"pointer": "/", "type": "object", "optional": ["contact"]},
            {"pointer": "/contact", "type": "object"},
        ]
        overrides = {
            "version": 1,
            "schema_patches": [
                {
                    "id": "contact_temperature",
                    "op": "add_field",
                    "target": "/contact",
                    "name": "temperature",
                    "schema": {
                        "type": "float",
                        "default": 300.0,
                    },
                }
            ],
        }

        patched_schema, report = generator.apply_schema_patches(schema, overrides)
        root = generator.build_tree(patched_schema)
        generated_module = module_from_generated_text(generator.generated_class_text(root))

        self.assertEqual(
            [
                {
                    "id": "contact_temperature",
                    "op": "add_field",
                    "pointer": "/contact/temperature",
                    "status": "applied",
                }
            ],
            report,
        )
        self.assertEqual({}, generated_module.Root.Contact().as_dict())
        self.assertEqual(
            {"temperature": 310.0},
            generated_module.Root.Contact(temperature=310.0).as_dict(),
        )

    def test_schema_patch_add_field_updates_existing_optional_parent(self):
        generator = import_generator("json_to_tree_schema_patch_existing_parent")
        schema = [
            {"pointer": "/", "type": "object", "optional": ["contact"]},
            {"pointer": "/contact", "type": "object", "optional": ["enabled"]},
            {"pointer": "/contact/enabled", "type": "bool", "default": False},
        ]
        overrides = {
            "version": 1,
            "schema_patches": [
                {
                    "id": "contact_temperature",
                    "op": "add_field",
                    "target": "/contact",
                    "name": "temperature",
                    "schema": {
                        "type": "float",
                        "default": 300.0,
                    },
                }
            ],
        }

        patched_schema, _report = generator.apply_schema_patches(schema, overrides)
        root = generator.build_tree(patched_schema)
        generated_module = module_from_generated_text(generator.generated_class_text(root))

        self.assertEqual(
            {"temperature": 310.0},
            generated_module.Root.Contact(temperature=310.0).as_dict(),
        )

    def test_generate_works_without_generator_overrides_file(self):
        generator = import_generator("json_to_tree_no_overrides_generate")
        schema = [
            {"pointer": "/", "type": "object", "optional": ["contact"]},
            {"pointer": "/contact", "type": "object", "optional": ["enabled"]},
            {"pointer": "/contact/enabled", "type": "bool", "default": False},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema_path = tmp_path / "input.json"
            class_path = tmp_path / "generated_class.py"
            api_path = tmp_path / "generated_api.py"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")

            generator.generate(
                schema_file=schema_path,
                output_file=class_path,
                api_output_file=api_path,
                generator_overrides_file=None,
                manifest_dir=tmp_path,
            )

            self.assertTrue(class_path.exists())
            self.assertTrue(api_path.exists())
            self.assertTrue((tmp_path / "class_tree_manifest.json").exists())
            self.assertTrue((tmp_path / "generated_api_manifest.json").exists())
            self.assertTrue((tmp_path / "schema_patch_report.json").exists())

    def test_generate_with_overrides_runner_applies_override_file(self):
        schema = [
            {"pointer": "/", "type": "object", "optional": ["contact"]},
            {"pointer": "/contact", "type": "object"},
        ]
        overrides = {
            "version": 1,
            "schema_patches": [
                {
                    "id": "contact_temperature",
                    "op": "add_field",
                    "target": "/contact",
                    "name": "temperature",
                    "schema": {"type": "float", "default": 300.0},
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema_path = tmp_path / "input.json"
            overrides_path = tmp_path / "generator_overrides.json"
            class_path = tmp_path / "generated_class.py"
            api_path = tmp_path / "generated_api.py"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            overrides_path.write_text(json.dumps(overrides), encoding="utf-8")

            result = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER_PATH),
                    "--schema-file",
                    str(schema_path),
                    "--output-file",
                    str(class_path),
                    "--api-output-file",
                    str(api_path),
                    "--manifest-dir",
                    str(tmp_path),
                    "--overrides",
                    str(overrides_path),
                    "--skip-id-relationship-check",
                    "--skip-api-aliases",
                    "--skip-api-alias-check",
                ],
                cwd=PROJECT_ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual("", result.stderr)
            self.assertEqual(0, result.returncode)
            self.assertIn("Generated", result.stdout)
            self.assertTrue(class_path.exists())
            self.assertTrue(api_path.exists())
            report = json.loads((tmp_path / "schema_patch_report.json").read_text(encoding="utf-8"))
            self.assertEqual("applied", report[0]["status"])

    def test_generate_with_overrides_runner_defaults_to_standalone_generation(self):
        runner = import_runner("generate_with_overrides_runner_standalone")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            output_file = tmp_path / "generated_class.py"
            api_output_file = tmp_path / "generated_api.py"
            manifest_dir = tmp_path / "manifests"
            with mock.patch.object(runner, "generate") as generate_mock:
                with mock.patch.object(runner, "write_builder_api_manifest") as builder_manifest_mock:
                    with mock.patch.object(runner, "check_id_relationship_files", return_value=[]) as check_mock:
                        with mock.patch.object(runner, "check_api_aliases_files", return_value=[]) as alias_check_mock:
                            with contextlib.redirect_stdout(io.StringIO()):
                                result = runner.generate_checked(runner.parse_args([
                                    "--schema-file",
                                    str(tmp_path / "input.json"),
                                    "--output-file",
                                    str(output_file),
                                    "--api-output-file",
                                    str(api_output_file),
                                    "--manifest-dir",
                                    str(manifest_dir),
                                ]))

        self.assertEqual(0, result)
        generate_mock.assert_called_once()
        builder_manifest_mock.assert_not_called()
        check_mock.assert_not_called()
        alias_check_mock.assert_not_called()

    def test_generate_with_overrides_help_describes_standalone_schema_default(self):
        runner = import_runner("generate_with_overrides_runner_help")

        stdout = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with contextlib.redirect_stdout(stdout):
                runner.parse_args(["--help"])

        self.assertEqual(0, raised.exception.code)
        help_text = stdout.getvalue().replace("\\", "/")
        self.assertIn(
            "examples/basic_generation/input-spec.json",
            help_text,
        )
        self.assertNotIn("Defaults to json-specs/input-spec.json", help_text)

    def test_generate_with_overrides_runner_checks_optional_project_config(self):
        runner = import_runner("generate_with_overrides_runner_check")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            output_file = tmp_path / "generated_class.py"
            api_output_file = tmp_path / "generated_api.py"
            manifest_dir = tmp_path / "manifests"
            relationships_path = tmp_path / "relationships.json"
            aliases_path = tmp_path / "api_aliases.json"
            relationships_path.write_text("[]", encoding="utf-8")
            aliases_path.write_text('{"api_aliases": []}', encoding="utf-8")
            with mock.patch.object(runner, "generate") as generate_mock:
                with mock.patch.object(runner, "write_builder_api_manifest") as builder_manifest_mock:
                    with mock.patch.object(runner, "check_id_relationship_files", return_value=[]) as check_mock:
                        with mock.patch.object(runner, "check_api_aliases_files", return_value=[]) as alias_check_mock:
                            with contextlib.redirect_stdout(io.StringIO()):
                                result = runner.generate_checked(runner.parse_args([
                                    "--schema-file",
                                    str(tmp_path / "input.json"),
                                    "--output-file",
                                    str(output_file),
                                    "--api-output-file",
                                    str(api_output_file),
                                    "--manifest-dir",
                                    str(manifest_dir),
                                    "--relationships",
                                    str(relationships_path),
                                    "--api-aliases",
                                    str(aliases_path),
                                ]))

        self.assertEqual(0, result)
        generate_mock.assert_called_once()
        builder_manifest_mock.assert_called_once_with(
            relationships_path,
            manifest_dir / "class_tree_manifest.json",
            manifest_dir / "builder_api_manifest.json",
            model_entry=runner.DEFAULT_MODEL_ENTRY,
            rules={},
        )
        check_mock.assert_called_once_with(
            relationships_path,
            manifest_dir / "class_tree_manifest.json",
            manifest_dir / "generated_api_manifest.json",
            rules={},
        )
        alias_check_mock.assert_called_once_with(
            aliases_path,
            manifest_dir / "generated_api_manifest.json",
        )

    def test_generate_with_overrides_runner_forwards_include_spec_dirs(self):
        runner = import_runner("generate_with_overrides_runner_include_dirs")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            include_dir = tmp_path / "dependency-specs"
            include_dir.mkdir()
            output_file = tmp_path / "generated_class.py"
            api_output_file = tmp_path / "generated_api.py"
            manifest_dir = tmp_path / "manifests"
            with mock.patch.object(runner, "generate") as generate_mock:
                with contextlib.redirect_stdout(io.StringIO()):
                    result = runner.generate_checked(runner.parse_args([
                        "--schema-file",
                        str(tmp_path / "input.json"),
                        "--include-spec-dir",
                        str(include_dir),
                        "--output-file",
                        str(output_file),
                        "--api-output-file",
                        str(api_output_file),
                        "--manifest-dir",
                        str(manifest_dir),
                    ]))

        self.assertEqual(0, result)
        self.assertEqual([include_dir], generate_mock.call_args.kwargs["include_spec_dirs"])

    def test_generate_with_overrides_runner_fails_when_id_relationship_check_fails(self):
        runner = import_runner("generate_with_overrides_runner_check_failure")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "relationships.json").write_text("[]", encoding="utf-8")
            (tmp_path / "api_aliases.json").write_text(
                '{"api_aliases": []}',
                encoding="utf-8",
            )
            with mock.patch.object(runner, "generate"):
                with mock.patch.object(runner, "write_builder_api_manifest"):
                    with mock.patch.object(
                        runner,
                        "check_id_relationship_files",
                        return_value=["consumer path not found"],
                    ):
                        stdout = io.StringIO()
                        with contextlib.redirect_stdout(stdout):
                            result = runner.generate_checked(runner.parse_args([
                                "--schema-file",
                                str(tmp_path / "input.json"),
                                "--output-file",
                                str(tmp_path / "generated_class.py"),
                                "--api-output-file",
                                str(tmp_path / "generated_api.py"),
                                "--manifest-dir",
                                str(tmp_path / "manifests"),
                                "--relationships",
                                str(tmp_path / "relationships.json"),
                            ]))

        self.assertEqual(1, result)
        self.assertIn("FAILED: id relationship validation found issues", stdout.getvalue())
        self.assertIn("consumer path not found", stdout.getvalue())

    def test_generate_with_overrides_runner_fails_when_api_alias_check_fails(self):
        runner = import_runner("generate_with_overrides_runner_alias_check_failure")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "api_aliases.json").write_text(
                '{"api_aliases": []}',
                encoding="utf-8",
            )
            with mock.patch.object(runner, "generate"):
                with mock.patch.object(runner, "write_builder_api_manifest"):
                    with mock.patch.object(runner, "check_id_relationship_files", return_value=[]):
                        with mock.patch.object(
                            runner,
                            "check_api_aliases_files",
                            return_value=["alias_name mismatch"],
                        ):
                            stdout = io.StringIO()
                            with contextlib.redirect_stdout(stdout):
                                result = runner.generate_checked(runner.parse_args([
                                    "--schema-file",
                                    str(tmp_path / "input.json"),
                                    "--output-file",
                                    str(tmp_path / "generated_class.py"),
                                    "--api-output-file",
                                    str(tmp_path / "generated_api.py"),
                                    "--manifest-dir",
                                    str(tmp_path / "manifests"),
                                    "--api-aliases",
                                    str(tmp_path / "api_aliases.json"),
                                ]))

        self.assertEqual(1, result)
        self.assertIn("FAILED: api aliases validation found issues", stdout.getvalue())
        self.assertIn("alias_name mismatch", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
