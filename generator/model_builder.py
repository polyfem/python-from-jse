"""Generate metadata for explicitly configured builder relationships."""

import json
from pathlib import Path

from generator.id_relationships import (
    consumer_root_sections,
    load_relationship_config,
    namespace_groups,
    relationships_by_builder_api,
)

DEFAULT_MODEL_ENTRY = "generated_api.model"


def write_builder_api_manifest(
    relationships_path,
    class_tree_manifest_path,
    output_path,
    model_entry=DEFAULT_MODEL_ENTRY,
    rules=None,
):
    relationships, rules = load_relationship_config(relationships_path, statuses={"required"}, rules=rules)
    with Path(class_tree_manifest_path).open(encoding="utf-8") as f:
        class_tree_manifest = json.load(f)

    manifest = builder_api_manifest_from_inputs(
        relationships,
        class_tree_manifest,
        model_entry=model_entry,
        rules=rules,
    )
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    return manifest


def builder_api_manifest_from_inputs(
    relationships,
    class_tree_manifest,
    model_entry=DEFAULT_MODEL_ENTRY,
    rules=None,
):
    rules = rules or {}
    relationships = list(relationships)
    relationships_by_builder_api(relationships)

    methods_by_scope = {}
    relationship_entries = []
    for relationship in relationships:
        builder_api = relationship["builder_api"]
        scope, method = _split_builder_api(builder_api)
        methods_by_scope.setdefault(scope, []).append(method)
        relationship_entries.append(
            {
                "builder_api": builder_api,
                "namespace": relationship["namespace"],
                "producer": relationship["producer"],
                "consumer": relationship["consumer"],
            }
        )

    scopes = rules.get("helpers", [])
    helper_rules = selection_helper_rules_from_manifest(class_tree_manifest, relationships)
    extras = {}
    if scopes:
        for scope in scopes:
            extras[scope + "_methods"] = sorted(methods_by_scope.get(scope, []))
        extras["selection_methods"] = _sorted_values({
            scope: methods for scope, methods in methods_by_scope.items() if scope not in scopes
        })
        selection_helpers = {}
        for name, rule in helper_rules.items():
            selection_helpers.setdefault(rule["namespace"], []).append(name)
        extras["selection_helpers"] = _sorted_values(selection_helpers)
    if helper_rules:
        extras["selection_rules"] = helper_rules
    groups = namespace_groups(relationships, rules)
    if groups:
        extras["namespaces"] = groups

    return {
        "version": 1,
        "model_entry": model_entry,
        "methods_by_scope": _sorted_values(methods_by_scope),
        **extras,
        "config_auto_sections": sorted(consumer_root_sections(relationships)),
        "relationships": sorted(
            relationship_entries,
            key=lambda item: item["builder_api"],
        ),
    }


def selection_helper_rules_from_manifest(manifest, relationships):
    """Match a named producer variant to the ID field referenced by its consumer."""
    variants = {}
    for entry in manifest:
        if "variant" in entry:
            variants.setdefault(entry["schema_path"], []).append(entry)

    sources = set()
    for relationship in relationships:
        scope, _ = _split_builder_api(relationship["builder_api"])
        if scope == relationship["namespace"]:
            id_field = relationship["consumer"].rsplit(".", 1)[-1]
            sources.add((scope, relationship["producer"], id_field))

    result = {}
    for scope, producer, id_field in sorted(sources):
        field = producer.rsplit(".", 1)[-1].removesuffix("[*]")
        candidates = [*variants.get(producer, ()), *variants.get(producer + "[*]", ())]
        for entry in sorted(candidates, key=lambda item: item["class_path"]):
            if id_field not in entry["params"]:
                continue
            name = scope + "_" + entry["variant"]
            rule = {
                "namespace": scope,
                "field": field,
                "allowed_fields": entry["params"],
                "class_path": entry["class_path"],
            }
            # Several owner types can include the same variant from the same spec.
            previous = result.setdefault(name, rule)
            if previous["field"] != field or set(previous["allowed_fields"]) != set(entry["params"]):
                raise ValueError(f"Conflicting definitions for {name}: {previous['class_path']} and {entry['class_path']}")
    return result


def _split_builder_api(builder_api):
    parts = builder_api.split(".", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError("unsupported builder API name: %r" % builder_api)
    return parts[0], parts[1]


def _sorted_values(mapping):
    return {
        key: sorted(values)
        for key, values in sorted(mapping.items())
    }
