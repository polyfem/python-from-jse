"""Compile a flag and optional integer field into factory signatures and a return selector."""

import keyword


def _identifier(name):
    if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
        raise ValueError(f"Invalid factory return rule identifier: {name!r}")
    return name


def _handle_type(name):
    return "None" if name is None else "_project_handles." + _identifier(name)


def _union(types):
    return " | ".join(dict.fromkeys(types))


def _handle_constructor(section, constructors, kinds):
    if not isinstance(constructors, dict) or set(constructors) != kinds:
        raise ValueError(f"{section}.constructors must define exactly {sorted(kinds)}")
    lines = [
        f"def make_{section}_handle(model, factory_name, fields, owner_id, record):",
        f"    kind = {section}_return_kind(factory_name, fields)",
        "    if kind is None:",
        "        return None",
    ]
    for kind, constructor in constructors.items():
        method = _identifier(constructor["factory"])
        args = constructor["args"]
        if not isinstance(args, list) or any(arg not in ("model", "fields", "owner_id", "record") for arg in args):
            raise ValueError(f"Invalid constructor arguments for {section}.{kind}: {args!r}")
        lines.extend([f"    if kind == {kind!r}:", f"        return model.{method}({', '.join(args)})"])
    lines.append(f'    raise ValueError(f"Unsupported {section} handle: {{kind}}")')
    return lines


def compile_item_returns(section, rule):
    """Return protocol source, per-factory cast types and runtime selector source."""
    section = _identifier(section)
    flag = _identifier(rule["flag"])
    protocol = f"_{section.title()}Factory"
    parameters = {}
    declarations = []
    overloads = []
    outcomes = []
    kinds = set()
    selector = [f"def {section}_return_kind(factory_name, fields):"]

    for key, enabled in (("false", False), ("true", True)):
        branch = rule[key]
        field = _identifier(branch["field"])
        if field == flag or {"self", "kwargs"}.intersection((flag, field)):
            raise ValueError(f"Conflicting factory parameters in {section}: {flag}, {field}")
        missing = branch["missing"]
        if isinstance(missing, dict):
            if "default" not in missing:
                raise ValueError(f"{section}.{key}.missing needs a default return type")
            missing_type = f"_{section.title()}{enabled}Missing"
            parameters[missing_type] = missing
            declarations.append(f'{missing_type} = _typing.TypeVar("{missing_type}", covariant=True)')
            by_factory = {_identifier(k): v for k, v in missing.items() if k != "default"}
            missing_expr = f"{by_factory!r}.get(factory_name, {missing['default']!r})"
        else:
            missing_type = _handle_type(missing)
            missing_expr = repr(missing)
        positive, other = branch["positive_int"], branch["other"]
        positive_type, other_type = _handle_type(positive), _handle_type(other)
        outcomes.extend((missing_type, positive_type, other_type))
        kinds.update(missing.values() if isinstance(missing, dict) else (missing,))
        kinds.update((positive, other))

        selector.extend([
            f"    if not fields.get({flag!r}):" if not enabled else "    else:",
            f"        value = fields.get({field!r})",
            "        if value is None:",
            f"            return {missing_expr}",
            "        if isinstance(value, int) and value > 0:",
            f"            return {positive!r}",
            f"        return {other!r}",
        ])

        flag_arg = f"{flag}: _typing.Literal[{enabled}]" + ("" if enabled else " = False")
        # int cannot express a sign. Common nonpositive literals can be narrowed exactly.
        nonpositive = "_typing.Literal[0, -1] | builtins.list | builtins.dict | builtins.str"
        for annotation, result in (
            ("None = None", missing_type),
            (nonpositive, other_type),
            ("builtins.int", _union((positive_type, other_type))),
        ):
            overloads.extend([
                "    @_typing.overload",
                f"    def __call__(self, *, {flag_arg}, {field}: {annotation}, **kwargs) -> '{result}': ...",
            ])

    overloads.extend(["    @_typing.overload", f"    def __call__(self, **kwargs) -> '{_union(outcomes)}': ..."])
    base = "_typing.Protocol" + (f"[{', '.join(parameters)}]" if parameters else "")
    declarations.extend(["", f"class {protocol}({base}):", *overloads])
    factories = {key for choices in parameters.values() for key in choices if key != "default"}
    signatures = {}
    for factory in [None, *sorted(factories)]:
        args = [_handle_type(choices.get(factory, choices["default"])) for choices in parameters.values()]
        signatures[factory] = f"{protocol}[{', '.join(args)}]" if args else protocol
    if "constructors" in rule:
        selector.extend(["", "", *_handle_constructor(section, rule["constructors"], kinds - {None})])
    return "\n".join(declarations), signatures, "\n".join(selector)
