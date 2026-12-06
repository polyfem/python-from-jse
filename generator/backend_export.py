"""Generate a backend JSON writer from schema paths and project export rules."""

from inspect import getsource
from pprint import pformat


def _backend_fields(value, path):
    """Yield the parent and key of each existing field matched by a path."""
    key, *rest = path
    if key == "*":
        if isinstance(value, list):
            for item in value:
                yield from _backend_fields(item, rest)
    elif isinstance(value, dict) and key in value:
        if rest:
            yield from _backend_fields(value[key], rest)
        else:
            yield value, key


def _apply_export_rules(payload, rules):
    for path, rule in rules:
        for parent, key in _backend_fields(payload, path):
            value = parent[key]
            if "singleton" in rule and isinstance(value, list) and len(value) == 1:
                item = value[0]
                guard = rule["singleton"]
                if guard is None or (isinstance(item, dict) and guard not in item):
                    parent[key] = item
                    value = item
            if ("default" in rule and value == rule["default"]) or (
                rule.get("omit_empty") and isinstance(value, dict) and not value
            ):
                del parent[key]


def backend_export_text(schema, rules):
    if not isinstance(rules, dict):
        raise ValueError("Backend export rules must be a JSON object")
    entries = {}
    for entry in schema:
        entries.setdefault(entry["pointer"], []).append(entry)
    fields = {}

    def field_path(pointer, expected_type=None):
        matches = entries.get(pointer, ())
        if not matches or not pointer.startswith("/") or pointer.endswith(("/", "/*")):
            raise ValueError(f"Unknown backend export field: {pointer!r}")
        if expected_type and not any(entry.get("type") == expected_type for entry in matches):
            raise ValueError(f"Expected {expected_type} at backend export field {pointer!r}")
        return tuple(pointer[1:].split("/"))

    unknown = rules.keys() - {"unwrap_singletons", "unwrap_singletons_without", "omit_defaults", "omit_empty_objects"}
    if unknown:
        raise ValueError(f"Unknown backend export rules: {sorted(unknown)}")
    for pointer in rules.get("unwrap_singletons", []):
        fields[field_path(pointer, "list")] = {"singleton": None}
    for pointer, guard_key in rules.get("unwrap_singletons_without", {}).items():
        field_path(f"{pointer}/*/{guard_key}")
        path = field_path(pointer, "list")
        if path in fields:
            raise ValueError(f"Conflicting singleton rules at {pointer!r}")
        fields[path] = {"singleton": guard_key}

    for section, names in rules.get("omit_defaults", {}).items():
        for field in names:
            pointer = f"{section.rstrip('/')}/{field}"
            path = field_path(pointer)
            values = [e["default"] for e in entries[pointer] if "default" in e]
            if not values or any(v != values[0] for v in values):
                raise ValueError(f"Expected one schema default at backend export field {pointer!r}")
            fields.setdefault(path, {})["default"] = values[0]

    for pointer in rules.get("omit_empty_objects", []):
        fields.setdefault(field_path(pointer, "object"), {})["omit_empty"] = True

    # Rewrite children while their parent still has its original list/object shape.
    ordered = sorted(fields.items(), key=lambda pair: len(pair[0]), reverse=True)
    return (
        "\n\n" + getsource(_backend_fields) + "\n\n" + getsource(_apply_export_rules)
        + f"\n\n_BACKEND_EXPORT_RULES = {pformat(ordered, sort_dicts=False)}\n"
        + "\n\ndef apply_backend_export(payload):\n"
        + '    """Apply the configured backend rules to a private JSON snapshot in place."""\n'
        + "    _apply_export_rules(payload, _BACKEND_EXPORT_RULES)\n"
    )
