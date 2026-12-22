"""Generate a backend JSON writer from schema paths and project export rules."""

from inspect import getsource
from pprint import pformat


def _backend_fields(value, path):
    """Yield the parent and key of each existing field matched by a path."""
    key, *rest = path
    if key is None:
        # A selection item may be supplied on its own or in a (possibly nested) list.
        if isinstance(value, list):
            for item in value:
                yield from _backend_fields(item, path)
        else:
            yield from _backend_fields(value, rest)
    elif key == "*":
        if isinstance(value, list):
            for index, item in enumerate(value):
                if rest:
                    yield from _backend_fields(item, rest)
                else:
                    yield value, index
    elif isinstance(value, dict) and key in value:
        if rest:
            yield from _backend_fields(value[key], rest)
        else:
            yield value, key


def _apply_renames(payload, renames):
    """Move legacy fields to their current names, preserving explicit current values."""
    for path, new_key in renames:
        for parent, old_key in _backend_fields(payload, path):
            assert isinstance(parent, dict)  # A rename always ends in a field name.
            parent.setdefault(new_key, parent.pop(old_key))


def _required_fields_hint(payload, rules):
    """Explain the first named object that lacks every declared alternative."""
    for section, discriminator, variants in rules:
        items = payload.get(section) if isinstance(payload, dict) else None
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            name = item.get(discriminator)
            if not isinstance(name, str) or name not in variants:
                continue
            groups = variants[name]
            if any(all(key in item for key in group) for group in groups):
                continue
            choices = []
            for group in groups:
                if len(group) == 1:
                    choices.append(group[0])
                elif len(group) == 2:
                    choices.append(f"both {group[0]} and {group[1]}")
                else:
                    choices.append(f"{', '.join(group[:-1])} and {group[-1]}")
            return f"{section}[{index}] ({name}) requires {', or '.join(choices)}."
    return None


def _apply_export_rules(payload, rules, *, keep_defaults_when=None):
    keep_defaults = keep_defaults_when and payload.get(keep_defaults_when)
    for path, rule in rules:
        for parent, key in _backend_fields(payload, path):
            value = parent[key]
            if "singleton" in rule and isinstance(value, list) and len(value) == 1:
                item = value[0]
                guard = rule["singleton"]
                if guard is None or (isinstance(item, dict) and guard not in item):
                    parent[key] = item
                    value = item
            # Explicit defaults and empty objects can override inherited settings.
            if keep_defaults:
                continue
            if ("default" in rule and value == rule["default"]) or (
                rule.get("omit_empty") and isinstance(value, dict) and not value
            ):
                del parent[key]


def _resolve_backend_files(payload, root_path, rules, profile):
    from os.path import normpath
    from pathlib import Path

    root = Path(root_path).resolve()
    directory = root if root.is_dir() else root.parent
    for path, only_profile, fallback in rules:
        if only_profile is not None and only_profile != profile:
            continue
        for parent, key in _backend_fields(payload, path):
            value = parent[key]
            if not isinstance(value, str) or not value.strip():
                continue
            file = Path(value)
            if file.is_absolute():
                continue
            direct = directory / file
            if direct.exists():
                parent[key] = str(direct)
            elif fallback and value == file.name:
                alternative = Path(directory, fallback, file)
                if alternative.is_file():
                    # Normalize ".." without following symlinks in the matching filename.
                    parent[key] = normpath(alternative)


def _without_nulls(value):
    if isinstance(value, dict):
        return {key: _without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_nulls(item) for item in value if item is not None]
    return value


_SETTINGS_WRITER = '''
def export_backend_settings(payload: dict, *, profile="generated", root_path=None) -> dict:
    """Return a private backend snapshot using the selected input profile."""
    from copy import deepcopy

    if profile not in _SETTINGS_PROFILES:
        raise ValueError(f"Unknown backend settings profile: {profile!r}")
    options = _SETTINGS_PROFILES[profile]
    omitted = options.get("omit_fields", ())
    settings = deepcopy({key: value for key, value in payload.items() if key not in omitted})
    if options.get("resolve_files") and not settings.get(_FILE_DEFER_WHEN):
        root = root_path or settings.get(_FILE_ROOT_FIELD)
        if root:
            resolve_backend_files(settings, str(root), profile=profile)
    if options.get("apply_export_rules"):
        apply_backend_export(settings)
    else:
        apply_backend_renames(settings)
    if options.get("omit_nulls") and not settings.get(options.get("keep_nulls_when")):
        return _without_nulls(settings)
    return settings
'''


def _file_path_rules(entries, producers, options, field_path):
    """Only ID sources with file-typed fields participate automatically."""
    unknown = options.keys() - {"basename_fallbacks", "profiles", "root_field", "defer_when"}
    if unknown:
        raise ValueError(f"Unknown file path options: {sorted(unknown)}")
    rules = {}
    for source in sorted(producers):
        prefix = "/" + source.replace("[*]", "/*").replace(".", "/")
        for pointer, variants in entries.items():
            if pointer != prefix and not pointer.startswith(prefix + "/"):
                continue
            if not any(entry.get("type") == "file" for entry in variants):
                continue
            suffix = pointer.removeprefix(prefix).split("/")[1:]
            path = prefix[1:].split("/")
            if len(suffix) > 1 and suffix[0] == "*":
                path.append(None)
                suffix = suffix[1:]
            rules[tuple(path + suffix)] = (None, None)
    for pointer, fallback in options.get("basename_fallbacks", {}).items():
        if not isinstance(fallback, str) or not fallback:
            raise ValueError(f"Expected a fallback directory for {pointer!r}")
        rules[field_path(pointer, "file")] = (None, fallback)
    for profile, pointers in options.get("profiles", {}).items():
        for pointer in pointers:
            rules[field_path(pointer)] = (profile, None)
    return [(path, profile, fallback) for path, (profile, fallback) in rules.items()]


def backend_export_text(schema, rules, id_producers=(), *, named_fields=None):
    if not isinstance(rules, dict):
        raise ValueError("Backend export rules must be a JSON object")
    entries = {}
    # Direct callers may supply just the raw schema, without a compiled class tree.
    variants_by_path = {} if named_fields is None else named_fields
    for entry in schema:
        entries.setdefault(entry["pointer"], []).append(entry)
        if named_fields is None and entry.get("type") == "object" and "type_name" in entry:
            variants_by_path.setdefault(entry["pointer"], {}).setdefault(entry["type_name"], []).append(entry)
    fields = {}

    def field_path(pointer, expected_type=None):
        matches = entries.get(pointer, ())
        if not matches or not pointer.startswith("/") or pointer.endswith(("/", "/*")):
            raise ValueError(f"Unknown backend export field: {pointer!r}")
        if expected_type and not any(entry.get("type") == expected_type for entry in matches):
            raise ValueError(f"Expected {expected_type} at backend export field {pointer!r}")
        return tuple(pointer[1:].split("/"))

    def schema_default(pointer):
        values = [entry["default"] for entry in entries.get(pointer, ()) if "default" in entry]
        if not values or any(value != values[0] for value in values):
            raise ValueError(f"Expected one schema default at backend export field {pointer!r}")
        return values[0]

    unknown = rules.keys() - {
        "settings_profiles", "file_paths", "rename_fields", "required_field_hints", "runtime_defaults",
        "unwrap_singletons", "unwrap_singletons_without", "omit_defaults", "omit_empty_objects", "keep_defaults_when",
    }
    if unknown:
        raise ValueError(f"Unknown backend export rules: {sorted(unknown)}")
    keep_defaults_when = rules.get("keep_defaults_when")
    if "keep_defaults_when" in rules:
        if not isinstance(keep_defaults_when, str) or "/" in keep_defaults_when:
            raise ValueError("keep_defaults_when must name a top-level field")
        field_path("/" + keep_defaults_when)
    hints = []
    for section, discriminator in rules.get("required_field_hints", {}).items():
        if "/" in section or not isinstance(discriminator, str) or "/" in discriminator:
            raise ValueError(f"Expected a top-level section and a discriminator field: {section!r}, {discriminator!r}")
        field_path(f"/{section}", "list")
        field_path(f"/{section}/*/{discriminator}", "string")
        variants = {}
        for name, field_sets in variants_by_path.get(f"/{section}/*", {}).items():
            groups = (tuple(key for key in fields.get("required", ()) if key != discriminator)
                      for fields in field_sets)
            variants[name] = list(dict.fromkeys(groups))
        hints.append((section, discriminator, variants))
    renames = []
    for pointer, new_key in rules.get("rename_fields", {}).items():
        parent, _, old_key = pointer.rpartition("/")
        if not pointer.startswith("/") or not old_key or old_key == "*" or not isinstance(new_key, str) or "/" in new_key:
            raise ValueError(f"Invalid backend field rename: {pointer!r} to {new_key!r}")
        target = field_path(f"{parent}/{new_key}")
        renames.append(((*target[:-1], old_key), new_key))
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
            fields.setdefault(path, {})["default"] = schema_default(pointer)

    for pointer in rules.get("omit_empty_objects", []):
        fields.setdefault(field_path(pointer, "object"), {})["omit_empty"] = True

    # Rewrite children while their parent still has its original list/object shape.
    ordered = sorted(fields.items(), key=lambda pair: len(pair[0]), reverse=True)
    file_options = rules.get("file_paths", {})
    files = _file_path_rules(entries, id_producers, file_options, field_path)
    for key in ("root_field", "defer_when"):
        if key in file_options:
            field_path("/" + file_options[key])
    profiles = rules.get("settings_profiles", {"generated": {"resolve_files": True, "apply_export_rules": True}})
    for name, options in profiles.items():
        switches = {"resolve_files", "apply_export_rules", "omit_nulls"}
        unknown = options.keys() - switches - {"omit_fields", "keep_nulls_when"}
        if unknown:
            raise ValueError(f"Unknown options for backend profile {name!r}: {sorted(unknown)}")
        if any(type(options[key]) is not bool for key in switches & options.keys()):
            raise ValueError(f"Expected boolean switches for backend profile {name!r}")
        omitted = options.get("omit_fields", [])
        if not isinstance(omitted, list) or not all(isinstance(key, str) for key in omitted):
            raise ValueError(f"Expected a list of field names to omit for backend profile {name!r}")
        if "keep_nulls_when" in options:
            field_path("/" + options["keep_nulls_when"])
    runtime_defaults = {pointer: schema_default(pointer) for pointer in rules.get("runtime_defaults", [])}
    return (
        "\n\n" + getsource(_backend_fields) + f"\n\n_BACKEND_RENAMES = {renames!r}\n"
        + f"\nRUNTIME_DEFAULTS = {pformat(runtime_defaults)}\n"
        + "\n\n" + getsource(_apply_renames) + "\n\n" + getsource(_apply_export_rules)
        + "\n\n" + getsource(_resolve_backend_files)
        + f"\n\n_BACKEND_FILE_PATHS = {pformat(files)}\n"
        + "\n\ndef resolve_backend_files(payload, root_path, *, profile=None):\n"
        + "    _resolve_backend_files(payload, root_path, _BACKEND_FILE_PATHS, profile)\n"
        + f"\n\n_BACKEND_EXPORT_RULES = {pformat(ordered, sort_dicts=False)}\n"
        + "\n\ndef apply_backend_renames(payload):\n"
        + "    _apply_renames(payload, _BACKEND_RENAMES)\n"
        + "\n\ndef apply_backend_export(payload):\n"
        + '    """Apply the configured backend rules to a private JSON snapshot in place."""\n'
        + "    apply_backend_renames(payload)\n"
        + f"    _apply_export_rules(payload, _BACKEND_EXPORT_RULES, keep_defaults_when={keep_defaults_when!r})\n"
        + "\n\n" + getsource(_without_nulls)
        + f"\n_SETTINGS_PROFILES = {pformat(profiles)}\n"
        + f"_FILE_ROOT_FIELD = {file_options.get('root_field')!r}\n"
        + f"_FILE_DEFER_WHEN = {file_options.get('defer_when')!r}\n"
        + "\n" + _SETTINGS_WRITER
        + "\n\n" + getsource(_required_fields_hint)
        + f"\n\n_REQUIRED_FIELD_HINTS = {pformat(hints, sort_dicts=False)}\n"
        + "\n\ndef required_fields_hint(payload):\n"
        + "    return _required_fields_hint(payload, _REQUIRED_FIELD_HINTS)\n"
    )
