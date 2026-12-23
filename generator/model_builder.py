"""Generate metadata for explicitly configured builder relationships."""

import json
import keyword
from pathlib import Path

from generator.item_returns import compile_item_returns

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
    helper_rules = selection_helper_rules_from_manifest(
        class_tree_manifest, relationships, whole_selections=rules.get("whole_selections", ()),
    )
    extras = {key: rules[key] for key in ("handle_scopes", "shareable_namespaces") if key in rules}
    if "hash_id_max" in rules:
        limit = rules["hash_id_max"]
        if type(limit) is not int or limit < 1:
            raise ValueError("hash_id_max must be a positive integer")
        extras["hash_id_max"] = limit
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

    sources = {(item["producer"], item["namespace"]) for item in relationships}
    for group, options in rules.get("id_groups", {}).items():
        if "producer" in options:
            from validators.id_relationships import ClassTreeIndex
            path = options["producer"]
            if not ClassTreeIndex(class_tree_manifest).resolve_path(path).exists:
                raise ValueError(f"Unknown ID producer path: {path}")
            members = options.get("members", [group])
            if len(members) != 1:
                raise ValueError(f"Standalone producer {path} needs a single namespace")
            sources.add((path, members[0]))
    if sources:
        extras["id_sources"] = [
            {"producer": path, "namespace": namespace} for path, namespace in sorted(sources)
        ]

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


def selection_helper_rules_from_manifest(manifest, relationships, *, whole_selections=()):
    """Derive variant and whole-selection helpers from their ID producers."""
    variants = {}
    for entry in manifest:
        if "variant" in entry:
            variants.setdefault(entry["schema_path"], []).append(entry)

    sources = set()
    whole_targets = {namespace: set() for namespace in whole_selections}
    for relationship in relationships:
        scope, _ = _split_builder_api(relationship["builder_api"])
        namespace = relationship["namespace"]
        id_field = relationship["consumer"].rsplit(".", 1)[-1]
        if scope == namespace:
            sources.add((scope, relationship["producer"], id_field))
        if namespace in whole_targets:
            whole_targets[namespace].add((relationship["producer"], id_field))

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
                "id_field": id_field,
                "allowed_fields": entry["params"],
                "class_path": entry["class_path"],
            }
            # Several owner types can include the same variant from the same spec.
            previous = result.setdefault(name, rule)
            if previous["field"] != field or set(previous["allowed_fields"]) != set(entry["params"]):
                raise ValueError(f"Conflicting definitions for {name}: {previous['class_path']} and {entry['class_path']}")
    for namespace, targets in whole_targets.items():
        if len(targets) != 1:
            raise ValueError(f"Whole selection {namespace!r} needs one producer and ID field")
        producer, key = targets.pop()
        name = f"{namespace}_all"
        if name in result:
            raise ValueError(f"Conflicting selection helper {name!r}")
        if not key.isidentifier() or keyword.iskeyword(key) or key in ("self", "same_as"):
            raise ValueError(f"Invalid whole-selection ID parameter: {key!r}")
        result[name] = {
            "namespace": namespace,
            "field": producer.rsplit(".", 1)[-1].removesuffix("[*]"),
            "id_field": key,
            "allowed_fields": [key],
            "whole": True,
        }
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


def handle_methods_text(manifest, *, item_returns=None):
    """Emit ordinary handle methods. Projects supply the two operation handlers."""
    lines = ['"""Handle methods generated from builder rules."""', "",
             "if __package__:", "    from .relationship_store import SelectionHandle",
             "else:", "    from relationship_store import SelectionHandle", ""]
    groups = {}
    scopes = manifest.get("methods_by_scope", {})
    selection_rules = manifest.get("selection_rules", {})
    selection_types = {rule["namespace"]: "_Selection_" + rule["namespace"]
                       for rule in selection_rules.values() if rule["namespace"] in scopes}
    whole = {name: rule for name, rule in selection_rules.items() if rule.get("whole")}
    entries = [(None, sorted(selection_rules))]
    entries.extend(sorted(scopes.items()))
    for index, (scope, names) in enumerate(entries):
        cls = "SelectionHelpers" if scope is None else f"BindingMethods{index}"
        lines.extend(["", f"class {cls}:"])
        if not names:
            lines.append("    pass")
        for name in names:
            if not name.isidentifier() or name.startswith("_") or keyword.iskeyword(name):
                raise ValueError(f"Invalid handle method name: {name!r}")
            if scope is not None:
                api = f"{scope}.{name}"
                lines.extend([f"    def {name}(self, *args, **kwargs):",
                              f"        return self._apply_binding({api!r}, args, kwargs)", ""])
                continue
            result = selection_types.get(selection_rules[name]["namespace"], "SelectionHandle")
            if name in whole:
                rule = whole[name]
                params = [rule["id_field"]]
                if rule["namespace"] in manifest.get("shareable_namespaces", ()):
                    params.append("same_as")
                signature = ", ".join(f"{param}=None" for param in params)
                fields = ", ".join(f"{param!r}: {param}" for param in params)
                lines.extend([f"    def {name}(self, *, {signature}) -> '{result}':",
                              f"        return self._select({name!r}, {{{fields}}}, append=False)", ""])
            else:
                lines.extend([f"    def {name}(self, *, append=True, **fields) -> '{result}':",
                              f"        return self._select({name!r}, fields, append=append)", ""])
        groups[scope] = cls
    for scope, name in sorted(selection_types.items()):
        lines.extend(["", f"class {name}(SelectionHandle, {groups[scope]}):", "    pass", ""])
    handle_scopes = manifest.get("handle_scopes", {})
    for handle, layout in handle_scopes.items():
        if not handle.isidentifier() or keyword.iskeyword(handle):
            raise ValueError(f"Invalid handle class name: {handle!r}")
        bases = ", ".join(groups[scope] for scope in layout if scope in groups) or "object"
        lines.extend(["", f"class {handle}Methods({bases}):", "    pass", ""])
    lines.extend(["", "METHOD_GROUPS = {"])
    lines.extend(f"    {scope!r}: {cls}," for scope, cls in groups.items())
    lines.extend(["}", ""])
    lines.append("SELECTION_TYPES = {")
    lines.extend(f"    {groups[scope]}: {name}," for scope, name in sorted(selection_types.items()))
    lines.extend(["}", ""])
    lines.append(f"HANDLE_SCOPES = {handle_scopes!r}")
    lines.append(f"WHOLE_SELECTION_RULES = {whole!r}")
    lines.append(f"SHAREABLE_NAMESPACES = {tuple(manifest.get('shareable_namespaces', ()))!r}\n")
    for section, rule in (item_returns or {}).items():
        _, _, selector = compile_item_returns(section, rule)
        lines.extend(["", selector, ""])
    return "\n".join(lines)
