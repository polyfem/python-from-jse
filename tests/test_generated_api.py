import unittest

from generator.relationship_store import RelationshipStore, write_selection_field
from tests.generator_test_helpers import (
    FIXTURE_SPEC_DIR,
    UNIT_RECORD,
    import_generator,
    module_from_generated_api_text,
    module_from_generated_text,
)


class GeneratedApiTests(unittest.TestCase):
    def test_exports_follow_schema_helpers_and_shortcuts(self):
        generator = import_generator("api_exports")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["output"]},
            {"pointer": "/output", "type": "object", "optional": ["report"]},
            {"pointer": "/output/report", "type": "object", "optional": ["value"]},
            {"pointer": "/output/report/value", "type": "int"},
        ])
        overrides = {
            "builder": {"helpers": ["body"]},
            "factory_names": {"prefix_sections": ["Output"]},
        }
        classes = module_from_generated_text(generator.generated_class_text(root))
        api = module_from_generated_api_text(generator.generated_api_text(root, overrides), classes.Root)

        self.assertEqual(api.__all__, [
            "Root", "ModelBuilder", "config", "model", "body", "output", "report", "output_report",
        ])
        self.assertTrue(all(hasattr(api, name) for name in api.__all__))

    def test_json_fields_round_trip_through_python_parameters(self):
        generator = import_generator("escaped_fields")
        tree = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["settings"]},
            {"pointer": "/settings", "type": "object", "optional": ["class", "A::B", "A-B"]},
            {"pointer": "/settings/class", "type": "string"},
            {"pointer": "/settings/A::B", "type": "int"},
            {"pointer": "/settings/A-B", "type": "object", "optional": ["from"]},
            {"pointer": "/settings/A-B/from", "type": "int"},
        ])
        classes = module_from_generated_text(generator.generated_class_text(tree))
        api = module_from_generated_api_text(generator.generated_api_text(tree), classes.Root)

        data = {"class": "x", "A::B": 2, "A-B": {"from": 3}}
        expected = {"settings": data}
        self.assertEqual(api.config(**expected).as_dict(), expected)
        start = {"from": 3}
        settings = api.settings(class_="x", A_B=2, A_B_2=start)
        snapshot = api.config(settings=settings)
        self.assertEqual(snapshot.as_dict(), expected)
        start["from"] = 4
        self.assertEqual(settings.A_B_2.from_, 4)
        self.assertEqual(settings.as_dict()["A-B"], {"from": 4})
        self.assertEqual(snapshot.as_dict(), expected)
        with self.assertRaisesRegex(TypeError, "class.*class_"):
            api.settings(class_="x", **{"class": "y"})
        with self.assertRaises(TypeError):
            api.settings(**{"not-a-field": 3})

    def test_escaped_parameters_do_not_shadow_real_json_keys(self):
        generator = import_generator("field_name_collisions")
        data = {"class": 1, "class_": 2, "A:B": 3, "A-B": 4, "A_B_2": 5}
        tree = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": list(data)},
            *({"pointer": "/" + name, "type": "int"} for name in data),
        ])
        classes = module_from_generated_text(generator.generated_class_text(tree))
        api = module_from_generated_api_text(generator.generated_api_text(tree), classes.Root)
        self.assertEqual(api.config(**data).as_dict(), data)
        cfg = api.config(class__2=1, class_=2, A_B=3, A_B_3=4, A_B_2=5)
        self.assertEqual(cfg.as_dict(), data)

    def test_variant_choice_accepts_json_and_python_field_names(self):
        generator = import_generator("escaped_variants")
        tree = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["steps"]},
            {"pointer": "/steps", "type": "list"},
            {"pointer": "/steps/*", "type": "object", "type_name": "Start", "required": ["from"]},
            {"pointer": "/steps/*", "type": "object", "type_name": "Stop", "required": ["to"]},
            {"pointer": "/steps/*/from", "type": "int"},
            {"pointer": "/steps/*/to", "type": "int"},
        ])
        classes = module_from_generated_text(generator.generated_class_text(tree))
        api = module_from_generated_api_text(generator.generated_api_text(tree), classes.Root)
        steps = [{"from_": 1}, {"to": 2}]
        cfg = api.config(steps=steps)
        self.assertEqual(cfg.as_dict(), {"steps": [{"from": 1}, {"to": 2}]})
        self.assertEqual(api.config(**cfg.as_dict()).as_dict(), cfg.as_dict())
        self.assertEqual(steps[0], {"from_": 1})

    def test_variant_inference_uses_each_declaration_for_lists_and_objects(self):
        generator = import_generator("grouped_variants")
        for is_list in (True, False):
            with self.subTest(is_list=is_list):
                path = "/action/*" if is_list else "/action"
                schema = [{"pointer": "/", "type": "object", "optional": ["action"]}]
                if is_list:
                    schema.append({"pointer": "/action", "type": "list"})
                schema.extend([
                    {"pointer": path, "type": "object", "type_name": "Idle", "required": ["type"]},
                    {"pointer": path, "type": "object", "type_name": "Move",
                     "required": ["type", "from", "speed"], "optional": ["slow"]},
                    {"pointer": path, "type": "object", "type_name": "Move",
                     "required": ["type", "to"], "optional": ["fast"]},
                    {"pointer": path + "/type", "type": "string", "options": ["Move", "Idle"]},
                    {"pointer": path + "/from", "type": "int"},
                    {"pointer": path + "/to", "type": "int"},
                    {"pointer": path + "/speed", "type": "int", "default": 1},
                    {"pointer": path + "/slow", "type": "bool"},
                    {"pointer": path + "/fast", "type": "bool"},
                ])
                classes = generator.build_tree(schema)
                root = module_from_generated_text(generator.generated_class_text(classes)).Root
                api = module_from_generated_api_text(generator.generated_api_text(classes), root)

                def build(fields):
                    config = api.config(action=[fields] if is_list else fields).as_dict()["action"]
                    return config[0] if is_list else config

                for start in ("from", "from_"):
                    data = {start: 0, "slow": False}
                    result = build(data)
                    self.assertEqual(result["type"], "Move")
                    self.assertEqual(result["from"], 0)
                    self.assertIs(result["slow"], False)
                    self.assertEqual(data, {start: 0, "slow": False})
                self.assertEqual(build({"to": 0, "fast": True})["type"], "Move")
                with self.assertRaisesRegex(TypeError, "fast.*from"):
                    build({"from": 0, "fast": True})
                with self.assertRaisesRegex(TypeError, "from.*from_"):
                    build({"from": 1, "from_": 2})

    def test_list_edits_from_both_sides_share_one_source_until_config(self):
        generator = import_generator("shared_vectors")
        tree = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["transform"]},
            {"pointer": "/transform", "type": "object", "optional": ["offset"]},
            {"pointer": "/transform/offset", "type": "list"},
            {"pointer": "/transform/offset/*", "type": "float"},
        ])
        classes = module_from_generated_text(generator.generated_class_text(tree))
        api = module_from_generated_api_text(generator.generated_api_text(tree), classes.Root)
        source: list[int | str] = [0, 0]
        transform = api.transform(offset=source)
        alias = transform.offset
        old = api.config(transform=transform)
        source[0] = 2
        alias[1] = 3
        self.assertEqual(source, [2, 3])
        source[0] = 4
        self.assertIs(alias, source)
        self.assertEqual(transform.offset, [4, 3])
        current = api.config(transform=transform)
        self.assertEqual(current.as_dict()["transform"]["offset"], [4.0, 3.0])
        self.assertIsInstance(current.as_dict()["transform"]["offset"][0], float)
        transform.offset_add(5)
        alias[:1] = [-1, -2]
        self.assertEqual(source, [-1, -2, 3, 5])
        self.assertEqual(current.as_dict()["transform"]["offset"], [4, 3])
        self.assertEqual(old.as_dict()["transform"]["offset"], [0, 0])
        source[0] = "invalid"
        with self.assertRaises(TypeError):
            api.config(transform=transform)
        alias[0] = 6
        self.assertEqual(api.config(transform=transform).as_dict()["transform"]["offset"][0], 6)
        transform.offset = [9]
        self.assertIsNot(transform.offset, source)
        self.assertEqual(alias, [6, -2, 3, 5])

    def test_structured_list_edits_keep_typed_items_and_the_original_list(self):
        generator = import_generator("shared_catalog")
        tree = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["catalog"]},
            {"pointer": "/catalog", "type": "list"},
            {"pointer": "/catalog/*", "type": "object", "type_name": "Book", "required": ["title"]},
            {"pointer": "/catalog/*/title", "type": "string"},
        ])
        classes = module_from_generated_text(generator.generated_class_text(tree))
        api = module_from_generated_api_text(generator.generated_api_text(tree), classes.Root)
        first = {"title": "A"}
        source = [first]
        catalog = api.catalog(source)
        view = catalog.items
        self.assertIsInstance(view, list)
        book = view[0]
        old = api.config(catalog=catalog)
        book.title = "edited"
        source.insert(0, {"title": "B"})
        self.assertIs(view[1], book)
        self.assertEqual(catalog.as_dict()[1], {"title": "edited"})
        self.assertIs(source[1], first)
        catalog.items += [api.book(title="C")]
        view.reverse()
        view[1:2] = [{"title": "D"}]
        self.assertEqual(view.pop().title, "B")
        self.assertEqual(source[1], {"title": "D"})
        self.assertEqual([item.title for item in view], ["C", "D"])
        self.assertEqual(old.as_dict(), {"catalog": [{"title": "A"}]})
        self.assertEqual(api.config(catalog=catalog).as_dict(), {"catalog": [{"title": "C"}, {"title": "D"}]})

    def test_a_field_and_its_type_can_share_a_name_in_any_schema(self):
        generator = import_generator("field_reference_schema")
        tree = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["settings"]},
            {"pointer": "/settings", "type": "object", "optional": ["Limit"]},
            {"pointer": "/settings/Limit", "type": "object", "optional": ["amount"]},
            {"pointer": "/settings/Limit/amount", "type": "int"},
        ])
        classes = module_from_generated_text(generator.generated_class_text(tree))
        api = module_from_generated_api_text(generator.generated_api_text(tree), classes.Root)
        limit_type = api.Root.Settings.Limit
        fields = {"amount": 1}
        settings = api.settings(Limit=fields)
        self.assertIsInstance(settings.Limit, limit_type)
        before = api.config(settings=settings)
        fields["amount"] = 2
        self.assertEqual(settings.Limit.amount, 2)
        settings.Limit = limit_type(amount=3)
        fields["amount"] = 4
        self.assertEqual(settings.Limit.amount, 3)
        self.assertEqual(before.as_dict(), {"settings": {"Limit": {"amount": 1}}})

    def test_live_binding_uses_the_declared_key_and_keeps_previous_exports(self):
        store = RelationshipStore({"station": "station"}, [
            {"namespace": "station", "builder_api": "stop.at", "consumer": "stops[*].key"},
        ])
        source = {"cost": 10}
        for _ in range(2):
            ref = store._allocate_selection("station")
            store.bind("stop.at", ref, source)
        previous = store.merge_section("stops")
        source["cost"] = 20
        self.assertEqual(previous, [{"key": 1, "cost": 10}, {"key": 2, "cost": 10}])
        self.assertEqual(store.merge_section("stops"), [{"key": 1, "cost": 20}, {"key": 2, "cost": 20}])
        self.assertEqual(source, {"cost": 20})

    def test_referenced_ids_follow_declared_consumer_paths(self):
        store = RelationshipStore({"station": "station", "line": "line"}, [
            {"namespace": "station", "builder_api": "stop.at", "consumer": "routes[*].stops[*].station"},
            {"namespace": "station", "builder_api": "stop.backup", "consumer": "backup.station"},
            {"namespace": "line", "builder_api": "route.line", "consumer": "routes[*].line"},
        ])
        config = {
            "routes": [
                {"line": 20, "stops": [{"station": 2}, {"station": [2, 3, True]}]},
                {"line": 21, "stops": {"station": 4}},
            ],
            "backup": {"station": 8},
            "metadata": {"station": 99},
        }
        self.assertEqual(store._referenced_ids(config, namespace="station"), {2, 3, 4, 8})
        self.assertEqual(store._referenced_ids(config, namespace="station", exclude={"stop.backup"}), {2, 3, 4})
        self.assertEqual(store._referenced_ids(config, namespace="line"), {20, 21})

    def test_selection_fields_work_on_generated_objects_and_dicts(self):
        generator = import_generator("station_selections")
        tree = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["stations", "region"]},
            {"pointer": "/stations", "type": "list"},
            {"pointer": "/stations/*", "type": "int"},
            {"pointer": "/region", "type": "int"},
        ])
        classes = module_from_generated_text(generator.generated_class_text(tree))
        for record in ({}, classes.Root()):
            for station in (7, 3, 7):
                write_selection_field(record, "stations", station, append=True)
            for region in (5, 5):
                write_selection_field(record, "region", region, append=False)
            with self.assertRaisesRegex(ValueError, "region already exists"):
                write_selection_field(record, "region", 8, append=False)
            with self.assertRaisesRegex(ValueError, "cannot append region"):
                write_selection_field(record, "region", 8, append=True)
            fields = record if isinstance(record, dict) else record.as_dict()
            self.assertEqual(fields, {"stations": [7, 3], "region": 5})

    def test_read_write_list_section_from_spec(self):
        generator = import_generator("read_write_catalog")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["catalog"]},
            {"pointer": "/catalog", "type": "list"},
            {"pointer": "/catalog/*", "type": "object", "type_name": "Book", "required": ["title"]},
            {"pointer": "/catalog/*/title", "type": "string"},
        ])
        classes = module_from_generated_text(generator.generated_class_text(root))
        rules = {"builder": {"read_write_sections": ["catalog"]}}
        api = module_from_generated_api_text(generator.generated_api_text(root, rules), classes.Root)
        model = api.model()
        book = api.book(title="Mechanics")
        expected = [{"title": "Mechanics"}]
        for value in (book, [book]):
            self.assertIs(model.catalog(value), model)
            self.assertEqual(model.catalog(), expected)
            self.assertEqual(model.config().as_dict(), {"catalog": expected})
        self.assertIs(model.catalog(items=[book]), model)
        with self.assertRaises(TypeError):
            model.catalog(book, items=[book])
        with self.assertRaisesRegex(TypeError, "already set on model: catalog"):
            model.config(catalog=[])
        self.assertEqual(model.catalog(), expected)
        model.catalog([])
        self.assertEqual(model.catalog(), [])

    def test_generated_api_factories_match_direct_root_construction(self):
        generator = import_generator("json_to_tree_generated_api")
        root = generator.build_tree([
            {
                "pointer": "/",
                "type": "object",
                "required": ["geometry", "materials"],
                "optional": ["time"],
            },
            {
                "pointer": "/geometry",
                "type": "list",
            },
            {
                "pointer": "/geometry/*",
                "type": "object",
                "type_name": "Mesh",
                "required": ["type", "mesh"],
                "optional": ["volume_selection"],
            },
            {
                "pointer": "/geometry/*/type",
                "type": "string",
                "options": ["mesh"],
            },
            {
                "pointer": "/geometry/*/mesh",
                "type": "string",
            },
            {
                "pointer": "/geometry/*/volume_selection",
                "type": "int",
            },
            {
                "pointer": "/materials",
                "type": "list",
            },
            {
                "pointer": "/materials/*",
                "type": "object",
                "type_name": "NeoHookean",
                "required": ["type", "E", "nu"],
                "optional": ["id"],
            },
            {
                "pointer": "/materials/*/type",
                "type": "string",
                "options": ["NeoHookean"],
            },
            {
                "pointer": "/materials/*/E",
                "type": "include",
                "spec_file": "value-no.json",
            },
            {
                "pointer": "/materials/*/nu",
                "type": "float",
            },
            {
                "pointer": "/materials/*/id",
                "type": "int",
            },
            {
                "pointer": "/time",
                "type": "object",
                "type_name": "TendDt",
                "required": ["tend", "dt"],
            },
            {
                "pointer": "/time/tend",
                "type": "float",
            },
            {
                "pointer": "/time/dt",
                "type": "float",
            },
        ], spec_dir=FIXTURE_SPEC_DIR, record_helpers=UNIT_RECORD)
        generated_module = module_from_generated_text(generator.generated_class_text(root))
        api_module = module_from_generated_api_text(
            generator.generated_api_text(root),
            generated_module.Root,
        )

        direct = generated_module.Root(
            geometry=generated_module.Root.Geometry(
                items=[
                    generated_module.Root.Geometry.Mesh(
                        mesh="beam.msh",
                        volume_selection=1,
                    )
                ]
            ),
            materials=generated_module.Root.Materials(
                items=[
                    generated_module.Root.Materials.NeoHookean(
                        id=1,
                        E=generated_module.Root.Materials.NeoHookean.E.Object3(
                            value=20.0,
                            unit="MPa",
                        ),
                        nu=0.45,
                    )
                ]
            ),
            time=generated_module.Root.Time(
                generated_module.Root.Time.TendDt(tend=0.02, dt=0.01)
            ),
        )

        via_api = api_module.config(
            geometry=[
                api_module.mesh(mesh="beam.msh", volume_selection=1),
            ],
            materials=[
                api_module.neo_hookean(
                    id=1,
                    E=api_module.unit(20.0, "MPa"),
                    nu=0.45,
                ),
            ],
            time=api_module.tend_dt(tend=0.02, dt=0.01),
        )

        self.assertEqual(direct.as_dict(), via_api.as_dict())
        self.assertEqual(
            direct.as_dict()["time"],
            api_module.time(tend=0.02, dt=0.01).as_dict(),
        )
        model = api_module.model()
        self.assertIs(model.time(tend=0.02, dt=0.01), model)
        built = model.config(geometry=via_api.geometry, materials=via_api.materials)
        self.assertEqual(direct.as_dict(), built.as_dict())
        with self.assertRaises(TypeError):
            model.config(time=api_module.time(tend=0.03, dt=0.01))
        with self.assertRaises(TypeError):
            api_module.time(dt=0.01)


    def test_generated_api_prefers_short_name_for_shallow_collision(self):
        generator = import_generator("json_to_tree_generated_api_names")
        names = generator.generated_api_name_map([
            (["Root"], None),
            (["Root", "Materials", "NeoHookean"], None),
            (["Root", "Materials", "MaterialSum", "Models", "NeoHookean"], None),
        ])

        self.assertEqual(
            "neo_hookean",
            names[("Root", "Materials", "NeoHookean")],
        )
        self.assertEqual(
            "models_neo_hookean",
            names[("Root", "Materials", "MaterialSum", "Models", "NeoHookean")],
        )

    def test_generated_api_custom_name_and_skip_generated_name(self):
        generator = import_generator("json_to_tree_api_overrides")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["materials"]},
            {"pointer": "/materials", "type": "object", "optional": ["MooneyRivlin", "materialSum"]},
            {"pointer": "/materials/MooneyRivlin", "type": "object", "optional": ["c1"]},
            {"pointer": "/materials/MooneyRivlin/c1", "type": "float"},
            {"pointer": "/materials/materialSum", "type": "object", "optional": ["models"]},
            {"pointer": "/materials/materialSum/models", "type": "object", "optional": ["MooneyRivlin"]},
            {"pointer": "/materials/materialSum/models/MooneyRivlin", "type": "object", "optional": ["c1"]},
            {"pointer": "/materials/materialSum/models/MooneyRivlin/c1", "type": "float"},
        ])
        overrides = {
            "version": 1,
            "custom_api_names": [
                {
                    "class_path": "Root.Materials.MaterialSum.Models.MooneyRivlin",
                    "api_custom_name": "material_sum_mooney_rivlin",
                }
            ],
            "skip_auto_generated_api_names": [
                {
                    "class_path": "Root.Materials.MaterialSum.Models.MooneyRivlin",
                    "api_generated_name": "models_mooney_rivlin",
                }
            ],
        }
        generated_module = module_from_generated_text(generator.generated_class_text(root))
        api_module = module_from_generated_api_text(
            generator.generated_api_text(root, generator_overrides=overrides),
            generated_module.Root,
        )

        self.assertTrue(hasattr(api_module, "material_sum_mooney_rivlin"))
        self.assertIn("material_sum_mooney_rivlin", api_module.__all__)
        self.assertNotIn("models_mooney_rivlin", api_module.__all__)
        self.assertFalse(hasattr(api_module, "models_mooney_rivlin"))
        self.assertEqual(
            generated_module.Root.Materials.MaterialSum.Models.MooneyRivlin(c1=2.0).as_dict(),
            api_module.material_sum_mooney_rivlin(c1=2.0).as_dict(),
        )

    def test_generated_api_aliases_export_main_name_and_hide_generated_alias(self):
        generator = import_generator("json_to_tree_api_aliases")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["materials"]},
            {"pointer": "/materials", "type": "object", "optional": ["MooneyRivlin", "materialSum"]},
            {"pointer": "/materials/MooneyRivlin", "type": "object", "optional": ["c1"]},
            {"pointer": "/materials/MooneyRivlin/c1", "type": "float"},
            {"pointer": "/materials/materialSum", "type": "object", "optional": ["models"]},
            {"pointer": "/materials/materialSum/models", "type": "object", "optional": ["MooneyRivlin"]},
            {"pointer": "/materials/materialSum/models/MooneyRivlin", "type": "object", "optional": ["c1"]},
            {"pointer": "/materials/materialSum/models/MooneyRivlin/c1", "type": "float"},
        ])
        overrides = {
            "version": 1,
            "api_aliases": [
                {
                    "main_api_name": "material_models",
                    "main_class_path": "Root.Materials.MaterialSum.Models",
                    "api_generated_name": "models",
                    "aliases": [
                        {
                            "alias_name": "models",
                            "alias_class_path": "Root.Materials.MaterialSum.Models",
                            "hide": True,
                        }
                    ],
                },
                {
                    "main_api_name": "mooney_rivlin",
                    "main_class_path": "Root.Materials.MooneyRivlin",
                    "aliases": [
                        {
                            "alias_name": "models_mooney_rivlin",
                            "alias_class_path": "Root.Materials.MaterialSum.Models.MooneyRivlin",
                            "hide": True,
                        }
                    ],
                },
            ],
        }
        generated_module = module_from_generated_text(generator.generated_class_text(root))
        api_module = module_from_generated_api_text(
            generator.generated_api_text(root, generator_overrides=overrides),
            generated_module.Root,
        )

        self.assertTrue(hasattr(api_module, "material_models"))
        self.assertTrue(hasattr(api_module, "mooney_rivlin"))
        self.assertFalse(hasattr(api_module, "models"))
        self.assertFalse(hasattr(api_module, "models_mooney_rivlin"))
        nested_model = generated_module.Root.Materials.MaterialSum.Models.MooneyRivlin(c1=2.0)
        self.assertEqual(
            generated_module.Root.Materials.MaterialSum.Models(MooneyRivlin=nested_model).as_dict(),
            api_module.material_models(MooneyRivlin=nested_model).as_dict(),
        )
        self.assertEqual(
            generated_module.Root.Materials.MooneyRivlin(c1=3.0).as_dict(),
            api_module.mooney_rivlin(c1=3.0).as_dict(),
        )

    def test_generated_api_manifest_records_api_alias_entries(self):
        generator = import_generator("json_to_tree_api_alias_manifest")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["materials"]},
            {"pointer": "/materials", "type": "object", "optional": ["materialSum"]},
            {"pointer": "/materials/materialSum", "type": "object", "optional": ["models"]},
            {"pointer": "/materials/materialSum/models", "type": "object", "optional": []},
        ])
        overrides = {
            "version": 1,
            "api_aliases": [
                {
                    "main_api_name": "material_models",
                    "main_class_path": "Root.Materials.MaterialSum.Models",
                    "api_generated_name": "models",
                    "aliases": [
                        {
                            "alias_name": "models",
                            "alias_class_path": "Root.Materials.MaterialSum.Models",
                            "hide": True,
                        }
                    ],
                }
            ],
        }

        manifest = generator.generated_api_manifest(root, generator_overrides=overrides)
        target_entries = [
            entry for entry in manifest
            if entry["class_path"] == "Root.Materials.MaterialSum.Models"
        ]

        self.assertIn(
            {
                "class_path": "Root.Materials.MaterialSum.Models",
                "api_generated_name": "models",
                "api_custom_name": None,
                "kind": "auto",
                "source": "generator",
                "exported": False,
                "params": [],
            },
            target_entries,
        )
        self.assertIn(
            {
                "class_path": "Root.Materials.MaterialSum.Models",
                "api_generated_name": "models",
                "api_custom_name": "material_models",
                "kind": "api_alias",
                "source": "api_aliases",
                "exported": True,
                "params": [],
            },
            target_entries,
        )

    def test_generated_api_manifest_records_custom_and_skipped_names(self):
        generator = import_generator("json_to_tree_api_manifest")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["materials"]},
            {"pointer": "/materials", "type": "object", "optional": ["MooneyRivlin", "materialSum"]},
            {"pointer": "/materials/MooneyRivlin", "type": "object", "optional": ["c1"]},
            {"pointer": "/materials/MooneyRivlin/c1", "type": "float"},
            {"pointer": "/materials/materialSum", "type": "object", "optional": ["models"]},
            {"pointer": "/materials/materialSum/models", "type": "object", "optional": ["MooneyRivlin"]},
            {"pointer": "/materials/materialSum/models/MooneyRivlin", "type": "object", "optional": ["c1"]},
            {"pointer": "/materials/materialSum/models/MooneyRivlin/c1", "type": "float"},
        ])
        overrides = {
            "version": 1,
            "custom_api_names": [
                {
                    "class_path": "Root.Materials.MaterialSum.Models.MooneyRivlin",
                    "api_custom_name": "material_sum_mooney_rivlin",
                }
            ],
            "skip_auto_generated_api_names": [
                {
                    "class_path": "Root.Materials.MaterialSum.Models.MooneyRivlin",
                    "api_generated_name": "models_mooney_rivlin",
                }
            ],
        }

        manifest = generator.generated_api_manifest(root, generator_overrides=overrides)
        target_entries = [
            entry for entry in manifest
            if entry["class_path"] == "Root.Materials.MaterialSum.Models.MooneyRivlin"
        ]

        self.assertIn(
            {
                "class_path": "Root.Materials.MaterialSum.Models.MooneyRivlin",
                "api_generated_name": "models_mooney_rivlin",
                "api_custom_name": None,
                "kind": "auto",
                "source": "generator",
                "exported": False,
                "params": ["c1"],
            },
            target_entries,
        )
        self.assertIn(
            {
                "class_path": "Root.Materials.MaterialSum.Models.MooneyRivlin",
                "api_generated_name": "models_mooney_rivlin",
                "api_custom_name": "material_sum_mooney_rivlin",
                "kind": "custom_api_name",
                "source": "api_config",
                "exported": True,
                "params": ["c1"],
            },
            target_entries,
        )

    def test_generated_api_skip_unknown_generated_name_fails(self):
        generator = import_generator("json_to_tree_api_skip_validation")
        root = generator.build_tree([
            {"pointer": "/", "type": "object", "optional": ["materials"]},
            {"pointer": "/materials", "type": "object", "optional": ["MooneyRivlin"]},
            {"pointer": "/materials/MooneyRivlin", "type": "object", "optional": ["c1"]},
            {"pointer": "/materials/MooneyRivlin/c1", "type": "float"},
        ])

        with self.assertRaisesRegex(ValueError, "api_generated_name"):
            generator.generated_api_manifest(
                root,
                generator_overrides={
                    "version": 1,
                    "skip_auto_generated_api_names": [
                        {
                            "class_path": "Root.Materials.MooneyRivlin",
                            "api_generated_name": "not_the_generated_name",
                        }
                    ],
                },
            )

    def test_generated_api_config_uses_builtin_list_when_factory_is_named_list(self):
        generator = import_generator("json_to_tree_generated_api_builtin_list")
        root = generator.build_tree([
            {
                "pointer": "/",
                "type": "object",
                "optional": ["geometry"],
            },
            {
                "pointer": "/geometry",
                "type": "list",
            },
            {
                "pointer": "/geometry/*",
                "type": "object",
                "type_name": "List",
                "required": ["type"],
            },
            {
                "pointer": "/geometry/*/type",
                "type": "string",
                "options": ["list"],
            },
        ])
        generated_module = module_from_generated_text(generator.generated_class_text(root))
        api_module = module_from_generated_api_text(
            generator.generated_api_text(root),
            generated_module.Root,
        )

        cfg = api_module.config(geometry=[api_module.list()])

        self.assertEqual({"geometry": [{"type": "List"}]}, cfg.as_dict())

    def test_generated_api_keeps_primitive_string_list_items(self):
        generator = import_generator("json_to_tree_generated_api_string_list_items")
        root = generator.build_tree([
            {
                "pointer": "/",
                "type": "object",
                "optional": ["boundary_conditions"],
            },
            {
                "pointer": "/boundary_conditions",
                "type": "object",
                "optional": ["obstacle_displacements"],
            },
            {
                "pointer": "/boundary_conditions/obstacle_displacements",
                "type": "list",
            },
            {
                "pointer": "/boundary_conditions/obstacle_displacements/*",
                "type": "object",
                "required": ["id", "value"],
            },
            {
                "pointer": "/boundary_conditions/obstacle_displacements/*/id",
                "type": "int",
            },
            {
                "pointer": "/boundary_conditions/obstacle_displacements/*/value",
                "type": "list",
            },
            {
                "pointer": "/boundary_conditions/obstacle_displacements/*/value/*",
                "type": "include",
                "spec_file": "value-no.json",
            },
        ], spec_dir=FIXTURE_SPEC_DIR, record_helpers=UNIT_RECORD)
        generated_module = module_from_generated_text(generator.generated_class_text(root))
        api_module = module_from_generated_api_text(
            generator.generated_api_text(root),
            generated_module.Root,
        )

        cfg = api_module.config(
            boundary_conditions={
                "obstacle_displacements": [
                    {"id": 1, "value": ["x + t", 0]},
                ],
            },
        )

        self.assertEqual(
            {
                "boundary_conditions": {
                    "obstacle_displacements": [
                        {"id": 1, "value": ["x + t", 0.0]},
                    ],
                },
            },
            cfg.as_dict(),
        )


if __name__ == "__main__":
    unittest.main()
