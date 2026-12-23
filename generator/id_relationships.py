import json
import keyword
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


def _identifier(value):
    return isinstance(value, str) and value.isidentifier() and not keyword.iskeyword(value)


def _selection_methods(selections, name):
    """Only methods are inherited. The producer, API scope and counter stay local."""
    source = name
    seen = set()
    while "same_methods_as" in selections[source]:
        if source in seen:
            raise ValueError(f"Circular same_methods_as for {name}")
        seen.add(source)
        source = selections[source]["same_methods_as"]
    methods = selections[source].get("methods")
    if not isinstance(methods, dict) or not methods or not all(map(_identifier, methods)):
        raise ValueError(f"{source}.methods must map valid method names to consumer paths")
    return methods


def _check_shared_counters(counters, selections):
    if not isinstance(counters, list):
        raise ValueError("shared_id_counters must be a list of groups")
    assigned = set()
    for members in counters:
        if not isinstance(members, list) or len(members) < 2:
            raise ValueError("Each shared ID counter needs at least two selections")
        for member in members:
            if not isinstance(member, str) or member not in selections or member in assigned:
                raise ValueError(f"Unknown or repeated selection in shared_id_counters: {member!r}")
            assigned.add(member)


def _selection_rules(config, rules):
    """Compile each selection into the same records used by the original format."""
    selections = dict(config)
    counters = selections.pop("shared_id_counters", [])
    if not selections:
        raise ValueError("Expected at least one selection or a relationships list")
    _check_shared_counters(counters, selections)
    allowed = {"producer", "api", "methods", "same_methods_as", "whole_selection"}
    for name, spec in selections.items():
        if not _identifier(name) or not isinstance(spec, dict):
            raise ValueError(f"Invalid selection definition: {name!r}")
        unknown = spec.keys() - allowed
        if unknown:
            raise ValueError(f"Unknown options for {name}: {sorted(unknown)}")
        if not isinstance(spec.get("producer"), str) or not spec["producer"].strip():
            raise ValueError(f"{name} needs a producer path")
        if not isinstance(spec.get("whole_selection", False), bool):
            raise ValueError(f"{name}.whole_selection must be a boolean")
        if "same_methods_as" in spec:
            target = spec["same_methods_as"]
            if "methods" in spec or not isinstance(target, str) or target not in selections:
                raise ValueError(f"Invalid same_methods_as for {name}: {target!r}")

    rows = []
    groups = {}
    whole = []
    for name, spec in selections.items():
        producer = spec["producer"].strip()
        if "methods" not in spec and "same_methods_as" not in spec:
            if "api" in spec or spec.get("whole_selection"):
                raise ValueError(f"{name} needs methods for api or whole_selection")
            groups[name] = {"producer": producer}
            continue
        if spec.get("whole_selection"):
            whole.append(name)
        api = spec.get("api", name)
        scopes = api if isinstance(api, list) else [api]
        if not scopes or not all(map(_identifier, scopes)) or len(set(scopes)) != len(scopes):
            raise ValueError(f"Invalid api for {name}: expected one name or a list of distinct names")
        for method, consumer in _selection_methods(selections, name).items():
            rows.extend({
                "namespace": name,
                "producer": producer,
                "consumer": consumer,
                "builder_api": f"{scope}.{method}",
                "status": "required",
            } for scope in scopes)

    rules["shared_id_counters"] = counters
    return {"relationships": rows, "id_groups": groups, "whole_selections": whole}


def parse_relationship_config(config, rules=None):
    """Accept named selections, legacy relationship objects and bare lists."""
    rules = dict(rules or {})
    if isinstance(config, dict):
        if "relationships" not in config:
            config = _selection_rules(config, rules)
        elif "shared_id_counters" in config or any(
            isinstance(value, dict) and "producer" in value
            for key, value in config.items() if key not in {"relationships", "id_groups"}
        ):
            raise ValueError("Do not mix named selections with a legacy relationships list")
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
    for members in rules.get("shared_id_counters", ()):
        # The first selection names the counter. Producers need no methods to reserve IDs.
        result.update(dict.fromkeys(members, members[0]))
    return result


def paired_namespaces(rules):
    pairs = list(rules.get("paired_namespaces", []))
    for group, options in rules.get("id_groups", {}).items():
        if options.get("same_methods"):
            first, *others = options.get("members", [group])
            pairs.extend((first, other) for other in others)
    return pairs
