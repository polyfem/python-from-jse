import json
from pathlib import Path


REQUIRED_RELATIONSHIP_FIELDS = (
    "namespace",
    "producer",
    "consumer",
    "builder_api",
    "status",
)
ALLOWED_STATUSES = {"required", "supported_later"}


def _expand_shared_methods(relationships):
    for row in relationships:
        if not isinstance(row, dict) or "producers" not in row:
            yield row
            continue

        producers = row["producers"]
        methods = row.get("methods")
        if not isinstance(producers, dict) or not producers or not isinstance(methods, dict) or not methods:
            raise ValueError("Shared relationships require non-empty producers and methods mappings")
        if {"namespace", "producer", "consumer", "builder_api"}.intersection(row):
            raise ValueError("Shared relationships cannot also declare a single relationship")
        if any(not isinstance(name, str) or not name.isidentifier() for name in methods):
            raise ValueError("Shared method names must be valid identifiers")

        common = {key: value for key, value in row.items() if key not in ("producers", "methods")}
        for namespace, producer in producers.items():
            for method, consumer in methods.items():
                yield {
                    **common,
                    "namespace": namespace,
                    "producer": producer,
                    "consumer": consumer,
                    "builder_api": f"{namespace}.{method}",
                }


def validate_id_relationships(relationships):
    if not isinstance(relationships, list):
        raise ValueError("id relationships must be a list")

    validated = []
    for index, relationship in enumerate(_expand_shared_methods(relationships)):
        if not isinstance(relationship, dict):
            raise ValueError(f"id relationship {index} must be an object")

        missing = [
            field
            for field in REQUIRED_RELATIONSHIP_FIELDS
            if field not in relationship
        ]
        if missing:
            raise ValueError(
                "id relationship %d missing required field(s): %s"
                % (index, ", ".join(missing))
            )

        item = dict(relationship)
        for field in REQUIRED_RELATIONSHIP_FIELDS:
            value = item[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    "id relationship %d field %s must be a non-empty string"
                    % (index, field)
                )
            item[field] = value.strip()

        if item["status"] not in ALLOWED_STATUSES:
            raise ValueError(
                "id relationship %d has unsupported status: %r"
                % (index, item["status"])
            )

        validated.append(item)

    return validated


def parse_relationship_config(config, rules=None):
    """Accept the original list or a file that also declares ID groups."""
    rules = dict(rules or {})
    if isinstance(config, dict):
        if "id_groups" in config:
            groups = config["id_groups"]
            if not isinstance(groups, dict):
                raise ValueError("id_groups must be an object")
            if rules.get("id_groups") and rules["id_groups"] != groups:
                raise ValueError("Conflicting id_groups in --overrides and --relationships")
            rules["id_groups"] = groups
        if "whole_selections" in config:
            namespaces = config["whole_selections"]
            if not isinstance(namespaces, list) or not all(isinstance(ns, str) for ns in namespaces):
                raise ValueError("whole_selections must be a list of namespaces")
            rules["whole_selections"] = namespaces
        config = config.get("relationships")
    return validate_id_relationships(config), rules


def load_relationship_config(path=None, *, statuses=None, rules=None):
    config = [] if path is None else json.loads(Path(path).read_text(encoding="utf-8"))
    relationships, rules = parse_relationship_config(config, rules)
    if statuses is not None:
        allowed = set(statuses)
        relationships = [item for item in relationships if item["status"] in allowed]
    return relationships, rules


def load_id_relationships(path=None, *, statuses=None):
    relationships, _ = load_relationship_config(path, statuses=statuses)
    return relationships


def relationships_by_builder_api(relationships):
    result = {}
    for relationship in validate_id_relationships(relationships):
        builder_api = relationship["builder_api"]
        if builder_api in result:
            raise ValueError(
                "duplicate id relationship builder_api: %r" % builder_api
            )
        result[builder_api] = relationship
    return result


def consumer_root_sections(relationships):
    result = []
    seen = set()
    for relationship in validate_id_relationships(relationships):
        section = _path_root(relationship["consumer"])
        if section not in seen:
            seen.add(section)
            result.append(section)
    return result


def _path_root(path):
    root = path.split(".", 1)[0]
    if root.endswith("[*]"):
        root = root[:-3]
    if not root:
        raise ValueError("unsupported empty relationship path root: %r" % path)
    return root

def namespace_groups(relationships, rules):
    """Each relationship namespace owns its IDs unless the project shares a group."""
    result = {item["namespace"]: item["namespace"] for item in relationships}
    result.update(rules.get("namespaces", {}))
    declared = set()
    for group, options in rules.get("id_groups", {}).items():
        members = options.get("members", [group])
        if not members or declared.intersection(members) or len(members) != len(set(members)):
            raise ValueError(f"Empty or repeated namespace in ID group {group!r}: {members!r}")
        declared.update(members)
        result.update(dict.fromkeys(members, group))
    return result


def paired_namespaces(rules):
    pairs = list(rules.get("paired_namespaces", []))
    for group, options in rules.get("id_groups", {}).items():
        if options.get("same_methods"):
            first, *others = options.get("members", [group])
            pairs.extend((first, other) for other in others)
    return pairs
