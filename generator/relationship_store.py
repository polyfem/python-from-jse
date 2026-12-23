"""Runtime support published with python-from-jse generated APIs."""

from contextlib import contextmanager
from copy import deepcopy
from functools import lru_cache, partialmethod
from hashlib import sha256
import json
from math import gcd
from pathlib import Path
from threading import Lock
import uuid
from dataclasses import dataclass
from typing import Any, Optional


MISSING = object()


def _collect_config_sections(saved, overrides, *, merge_bound_sections=None, skip=()):
    """Combine stored settings, declared bindings and one-time config arguments."""
    duplicates = saved.keys() & overrides.keys()
    if duplicates:
        raise TypeError("Configuration already set on model: %s" % ", ".join(sorted(duplicates)))
    values = saved.copy()
    if merge_bound_sections is not None:
        merge_bound_sections(values, overrides=overrides, skip=skip)
    values.update(overrides)
    return values


@dataclass(frozen=True)
class SelectionRef:
    uuid: str
    namespace: str
    backend_id: int
    name: Optional[str] = None
    mesh_uuid: Optional[str] = None


@dataclass
class _Binding:
    source: object
    id_field: str
    label: int

    def as_dict(self):
        return {**_payload_dict(self.source), self.id_field: self.label}


class _Record:
    """Combine the user's live record with model-owned labels and selections."""

    def __init__(self, source, factory=None):
        self.source = source
        self.factory = factory
        self.fields = {}
        self.appended = {}
        self.id_fields = ()
        self.source_ids = None

    def _source_dict(self):
        source = self.source
        if self.factory is not None:
            source = self.factory(**_payload_dict(source))
        return _payload_dict(source)

    def track_ids(self, fields):
        self.id_fields = fields
        self.source_ids = set(existing_ids(self._source_dict(), fields))

    def as_dict(self):
        result = self._source_dict()
        if self.source_ids is not None and set(existing_ids(result, self.id_fields)) != self.source_ids:
            raise ValueError("Selection IDs on a registered record cannot be changed")
        result.update((key, _as_dict_if_available(value)) for key, value in self.fields.items())
        for field, additions in self.appended.items():
            current = _as_dict_if_available(result.get(field))
            if current is not None and not isinstance(current, list):
                raise ValueError(f"cannot append {field} to existing non-list value")
            items: list = list(current or ())
            for addition in additions:
                item = _as_dict_if_available(addition)
                if item not in items:
                    items.append(item)
            result[field] = items
        return result


class BindingHandle:
    _model: Any

    def _apply_binding(self, api, args, kwargs):
        payload = _bind_payload_from_call(api, args, kwargs)
        target: Any = self._binding_target(api)
        self._model.bind(api, target.selection_ref, payload)
        self._binding_applied(api, target)
        return target

    def _binding_target(self, api):
        return self

    def _binding_applied(self, api, target):
        """Projects can update the owner after a successful binding."""


class SelectionHandle(BindingHandle):
    def __init__(self, model, selection_ref):
        self._model = model
        self.selection_ref = selection_ref


class SelectionOwner(BindingHandle):
    """A record on which generated selection methods operate."""

    def __init__(self, model, owner_id):
        self._model = model
        self.owner_id = owner_id

    def _selection_owner(self):
        return self.owner_id

    def _select(self, method, fields, *, append):
        return self._model.add_selection_with_helper(self._selection_owner(), method, fields, append=append)


class WholeSelectionOwner(SelectionOwner):
    """Bind directly to a record's whole selection in namespaces that declare one."""

    def _binding_target(self, api):
        model = self._model
        namespace = model._relationship_for(api)["namespace"]
        field = model._whole_selection_field(namespace)
        if field is None:
            return self
        owner_id = self._selection_owner()
        record = model._records[owner_id]
        current = _payload_dict(record).get(field)
        if current is not None and not isinstance(current, int):
            raise ValueError(f"{field} already has a partial or file-based selection. Bind to that selection directly.")
        label = current if current is not None and current > 0 else None
        return model._label_record(record, field, namespace, label=label, owner_id=owner_id)


def _bind_payload_from_call(builder_api, args, kwargs):
    if len(args) > 1:
        raise TypeError("%s accepts at most one payload object" % builder_api)
    if args and kwargs:
        raise TypeError(
            "%s accepts either a payload object or keyword fields, not both"
            % builder_api
        )
    if args:
        return args[0]
    if kwargs:
        return kwargs
    raise TypeError("%s requires a payload object or keyword fields" % builder_api)


def _stable_bytes(value):
    """Serialize JSON values without process-specific hashes or object addresses."""
    def encode(item):
        if isinstance(item, Path):
            return str(item)
        if hasattr(item, "as_dict"):
            return item.as_dict()
        if hasattr(item, "tolist"):
            return item.tolist()
        raise TypeError(f"Cannot derive a stable ID from {type(item).__name__}")

    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=encode).encode()


class _HashIds:
    """Model-local identities and occupied labels, separate from live selection matching."""

    def __init__(self, groups, limit):
        if type(limit) is not int or limit < 1:
            raise ValueError("hash_id_max must be a positive integer")
        self.limit = limit
        self.owners = {}
        self.counts = {}
        self.used = {group: set() for group in groups}
        self.automatic = {group: set() for group in groups}

    def owner_key(self, owner, record, key):
        if key is not None:
            if not isinstance(key, str) or not key.strip():
                raise ValueError("key must be a non-empty string")
            identity = ("key", owner, key)
        else:
            # Exclude producer fields so hand-written labels cannot change the owner.
            values = _payload_dict(record)
            for _, field, _ in record.id_fields:
                values.pop(field, None)
            identity = ("record", owner, sha256(_stable_bytes(values)).hexdigest())
        count = self.counts.get(identity, 0)
        if key is not None and count:
            raise ValueError(f"Duplicate key {key!r} for {owner}")
        return identity, count

    def candidate(self, group, namespace, owner, values, pending):
        seed = _stable_bytes(["selection-v1", self.owners.get(owner), namespace, values])
        used = self.used[group]

        def number(index):
            digest = sha256(seed + index.to_bytes(4, "big")).digest()
            return 1 + int.from_bytes(digest[:8], "big") % self.limit

        label = number(0)
        if label not in used and label not in pending:
            return label
        # A stride coprime to the range visits every label before repeating.
        stride = number(1)
        while gcd(stride, self.limit) != 1:
            stride += 1
        for _ in range(self.limit - 1):
            label = 1 + (label - 1 + stride) % self.limit
            if label not in used and label not in pending:
                return label
        raise ValueError(f"No available hash ID for {namespace}")


class SelectionPool:
    def __init__(self, groups, *, hash_id_max=None):
        self._groups = dict(groups)
        self._next_backend_id = dict.fromkeys(self._groups.values(), 1)
        self._pending = {group: [] for group in self._next_backend_id}
        self._hash_ids = _HashIds(self._groups.values(), hash_id_max) if hash_id_max is not None else None
        self._lock = Lock()

    def _check_explicit(self, namespace, label):
        if self._hash_ids is None:
            return
        group = self._groups[namespace]
        with self._lock:
            if label in self._hash_ids.automatic[group] or label in self._pending[group]:
                raise ValueError(f"{namespace} ID {label} is already assigned automatically")
            if label > self._hash_ids.limit:
                raise ValueError(f"{namespace} ID {label} exceeds {self._hash_ids.limit}")

    def reserve(self, namespace, backend_id):
        """Reserve a known label without creating a selection reference."""
        group = self._groups[namespace]
        with self._lock:
            if self._hash_ids is not None:
                self._hash_ids.used[group].add(backend_id)
            else:
                self._next_backend_id[group] = max(self._next_backend_id[group], backend_id + 1)

    def allocate(self, namespace, *, name=None, backend_id=None, mesh_uuid=None):
        with self._assign(namespace, name=name, backend_id=backend_id, mesh_uuid=mesh_uuid) as ref:
            return ref

    @contextmanager
    def _assign(self, namespace, *, name=None, backend_id=None, mesh_uuid=None, values=None):
        """Hold an ID while its selection is written. Commit it only on success."""
        if namespace not in self._groups:
            raise ValueError("unsupported selection namespace: %r" % namespace)
        group = self._groups[namespace]
        pending = self._pending[group]
        automatic = backend_id is None
        with self._lock:
            if automatic and self._hash_ids is not None:
                backend_id = self._hash_ids.candidate(group, namespace, mesh_uuid, values, pending)
            elif automatic:
                backend_id = max(self._next_backend_id[group], max(pending, default=0) + 1)
            elif not isinstance(backend_id, int):
                raise TypeError("selection backend_id must be an int")
            elif backend_id < 1:
                raise ValueError("selection backend_id must be positive")
            pending.append(backend_id)
        try:
            yield SelectionRef(uuid=str(uuid.uuid4()), namespace=namespace, backend_id=backend_id,
                               name=name, mesh_uuid=mesh_uuid)
            if self._hash_ids is None:
                self.reserve(namespace, backend_id)
            else:
                with self._lock:
                    self._hash_ids.used[group].add(backend_id)
                    if automatic:
                        self._hash_ids.automatic[group].add(backend_id)
        finally:
            with self._lock:
                pending.remove(backend_id)


def producer_fields(sources, owner):
    """Select distinct producer fields directly inside this schema object."""
    fields = {}
    for source in sources:
        parent, _, field = source["producer"].rpartition(".")
        if parent == owner:
            leaf = source.get("consumer", "id").rsplit(".", 1)[-1]
            fields[(source["namespace"], field.removesuffix("[*]"))] = source.get("id_field", leaf)
    return tuple((namespace, field, key) for (namespace, field), key in fields.items())


def existing_ids(record, fields):
    """Read positive labels from scalar, object or list producer fields."""
    for namespace, field, key in fields:
        value = record.get(field)
        for item in value if isinstance(value, list) else (value,):
            label = item.get(key) if isinstance(item, dict) else item
            if type(label) is int and label > 0:
                yield namespace, label


class RelationshipStore:
    """Model-local IDs and bindings described by the relationship manifest."""

    def __init__(self, groups, relationships, selection_pool=None):
        self._selection_pool = selection_pool or SelectionPool(groups)
        self._hash_ids = getattr(self._selection_pool, "_hash_ids", None)
        self._selection_refs = {}
        self._relationships_by_api = {}
        for item in relationships:
            name = item["builder_api"]
            if name in self._relationships_by_api:
                raise ValueError(f"duplicate id relationship builder_api: {name!r}")
            self._relationships_by_api[name] = item
        self._config_consumer_sections = list(dict.fromkeys(
            item["consumer"].split(".", 1)[0].removesuffix("[*]") for item in self._relationships_by_api.values()
        ))
        self._consumer_lists = {}
        self._selection_definitions = {}

    def _allocate_selection(self, namespace, **kwargs):
        ref = self._selection_pool.allocate(namespace, **kwargs)
        self._selection_refs[ref.uuid] = ref
        return ref

    @contextmanager
    def _selection_for(self, owner, namespace, field, values, backend_id):
        definitions = self._selection_definitions.get((owner, namespace, field), ())
        if backend_id is None:
            backend_id = next((label for fields, label in definitions
                               if _snapshot(fields) == _snapshot(values)), None)
        options = {"values": values} if self._hash_ids is not None and values else {}
        with self._selection_pool._assign(namespace, backend_id=backend_id, mesh_uuid=owner, **options) as ref:
            yield ref
        self._selection_refs[ref.uuid] = ref
        self._selection_definitions.setdefault((owner, namespace, field), []).append((values, ref.backend_id))

    def _validate_binding(self, consumer_path, id_field, payload):
        """Projects may reject a binding before it is recorded."""

    def bind(self, builder_api, selection_ref, value):
        if self._selection_refs.get(selection_ref.uuid) != selection_ref:
            raise ValueError("selection must belong to this model")
        relationship = self._relationship_for(builder_api)
        if relationship["namespace"] != selection_ref.namespace:
            raise ValueError(
                "%s expects %s selection, got %s"
                % (builder_api, relationship["namespace"], selection_ref.namespace)
            )

        consumer_path, id_field = _parse_list_item_consumer(relationship["consumer"])
        binding = _Binding(value, id_field, selection_ref.backend_id)
        payload = _snapshot(binding)
        self._validate_binding(consumer_path, id_field, payload)
        items = self._consumer_lists.setdefault(consumer_path, [])
        if not any(item.source is value and item.label == binding.label for item in items):
            items.append(binding)
        return payload

    def merge_section(self, name, explicit=MISSING):
        """Append bound records at their declared paths without changing the input."""
        result = _snapshot(explicit) if explicit is not MISSING else {}
        for path, bindings in self._consumer_lists.items():
            if path[0] != name:
                continue
            records = []
            for binding in bindings:
                record = _snapshot(binding)
                if record not in records:
                    records.append(record)
            if len(path) == 1:
                if explicit is MISSING:
                    return records
                if not isinstance(result, list):
                    raise ValueError(f"{name} conflicts with bound list settings")
                return result + records
            parent = result
            for index, key in enumerate(path[1:], 1):
                if not isinstance(parent, dict):
                    raise ValueError(f"{'.'.join(path[:index])} conflicts with bound settings")
                if index == len(path) - 1:
                    previous = parent.get(key)
                    if previous is not None and not isinstance(previous, list):
                        raise ValueError(f"{'.'.join(path)} already has a non-list value")
                    parent[key] = (previous or []) + records
                else:
                    parent = parent.setdefault(key, {})
        return result

    def merge_bound_sections(self, values, *, overrides, skip):
        for name in self._config_consumer_sections:
            if name in skip or name in overrides:
                continue
            merged = self.merge_section(name, values.get(name, MISSING))
            if merged or name in values:
                values[name] = merged

    def _referenced_ids(self, config, *, namespace, exclude=()):
        """Collect integer IDs used at the namespace's declared consumer paths."""
        ids = set()
        for api, relation in self._relationships_by_api.items():
            if relation["namespace"] == namespace and api not in exclude:
                ids.update(_ids_at_path(config, relation["consumer"].split(".")))
        return ids

    def _relationship_for(self, builder_api):
        relationship = self._relationships_by_api.get(builder_api)
        if relationship is None:
            raise ValueError("missing ID relationship for builder API %r" % builder_api)
        return relationship


class RelationshipBuilder(RelationshipStore):
    """Build records and their ID bindings from a generated relationship manifest."""

    def __init__(self, api_module, *, methods, handle_bases=(), manifest_path=None, relationships=None,
                 selection_pool=None, namespaces=None, selection_helper_rules=None, id_strategy="counter"):
        self._api = api_module
        manifest = read_builder_manifest(api_module, manifest_path)
        if namespaces is None:
            namespaces = manifest.get("namespaces", {})
        if relationships is None:
            relationships = manifest.get("relationships", ())
        if id_strategy == "hash":
            if selection_pool is not None:
                raise ValueError("Specify either selection_pool or id_strategy='hash'")
            selection_pool = SelectionPool(namespaces, hash_id_max=manifest.get("hash_id_max", 2**31 - 1))
        elif id_strategy != "counter":
            raise ValueError("id_strategy must be 'counter' or 'hash'")
        super().__init__(namespaces, relationships, selection_pool)
        if selection_helper_rules is None:
            selection_helper_rules = manifest.get("selection_rules", {})
        # Overriding the named variants still leaves the owner's whole-selection method available.
        self._selection_helper_rules = {**selection_helper_rules, **methods.WHOLE_SELECTION_RULES}
        self._shareable_namespaces = methods.SHAREABLE_NAMESPACES
        layout = tuple((base, tuple(methods.HANDLE_SCOPES[base.__name__])) for base in handle_bases)
        self._handle_types, self._selection_types = assemble_handles(
            methods, self._relationships_by_api, self._selection_helper_rules, layout=layout,
        )
        sources = [*manifest.get("id_sources", ()), *self._relationships_by_api.values()]
        # Partial APIs can omit bindings and rely on the generated package's ID sources.
        self._id_sources = manifest.get("id_sources")
        if self._id_sources is None:
            self._id_sources = read_builder_manifest(methods).get("id_sources", ())
        self._record_fields = {}
        self._owner_types = {}
        for owner in {source["producer"].rpartition(".")[0] for source in sources}:
            fields = producer_fields(sources, owner)
            self._record_fields[owner] = fields
            if not layout:
                producer_names = {(ns, field) for ns, field, _ in fields}
                helpers = {name: rule for name, rule in self._selection_helper_rules.items()
                           if (rule["namespace"], rule["field"]) in producer_names}
                handles, _ = assemble_handles(methods, self._relationships_by_api, helpers,
                                              layout=((SelectionOwner, (None,)),))
                self._owner_types[owner] = handles[0]
        self._records = {}
        self._config_sections = {}
        self._owner_sections = {}

    def _producer_field(self, owner, namespace) -> str:
        """Find the producer used by active bindings, or its declared source if unbound."""
        fields = []
        for sources in (self._relationships_by_api.values(), self._id_sources):
            fields = [field for ns, field, _ in producer_fields(sources, owner) if ns == namespace]
            if fields:
                break
        if len(fields) != 1:
            raise ValueError(f"Expected one producer field for {owner} in namespace {namespace!r}, got {fields}")
        return fields[0]

    def _reserve_record_ids(self, owner, record, validate_id=None, shared_namespace=None):
        ids = list(existing_ids(_payload_dict(record), self._record_fields.get(owner, ())))
        if validate_id is not None:
            for namespace, label in ids:
                validate_id(namespace, label)
        if self._hash_ids is not None:
            for namespace, label in ids:
                if namespace != shared_namespace:
                    self._selection_pool._check_explicit(namespace, label)
        for namespace, label in ids:
            self._selection_pool.reserve(namespace, label)

    def _register_record(self, owner, record, *, validate_id=None, key=None, shared_namespace=None):
        if not isinstance(record, _Record):
            record = _Record(record)
        record.track_ids(self._record_fields.get(owner, ()))
        if self._hash_ids is not None:
            identity, count = self._hash_ids.owner_key(owner, record, key)
        elif key is not None:
            raise ValueError("key requires id_strategy='hash'")
        self._reserve_record_ids(owner, record, validate_id, shared_namespace)
        owner_id = str(uuid.uuid4())
        if self._hash_ids is not None:
            self._hash_ids.owners[owner_id] = (identity, count)
            self._hash_ids.counts[identity] = count + 1
            record.owner_id = owner_id
        self._records[owner_id] = record
        return owner_id

    def _add_owner(self, section, factory, fields):
        owner = section + "[*]"
        record = _Record(getattr(self._api, factory)(**fields))
        owner_id = self._register_record(owner, record)
        self._owner_sections.setdefault(section, []).append(record)
        return self._owner_types[owner](self, owner_id)

    def _selection_handle(self, ref):
        return self._selection_types.get(ref.namespace, SelectionHandle)(self, ref)

    def _whole_selection_field(self, namespace):
        rule = self._selection_helper_rules.get(f"{namespace}_all")
        return rule["field"] if rule and rule.get("whole") else None

    def _select_existing_tag(self, owner_id, namespace, field, tags, *, tag, factory, fields):
        """Reference a tag supplied by an external selection and reserve its other tags."""
        tags = set(tags)
        if any(not isinstance(label, int) for label in tags):
            raise TypeError("Selection tags must be integers")
        if tag is None:
            if len(tags) != 1:
                raise ValueError("Specify a tag when the selection does not contain exactly one tag")
            tag = next(iter(tags))
        if tag not in tags or tag <= 0:
            raise ValueError("Expected a positive tag from the selection")

        if self._hash_ids is not None:
            for label in tags:
                self._selection_pool._check_explicit(namespace, label)
        with self._selection_pool._assign(namespace, backend_id=tag, mesh_uuid=owner_id) as ref:
            if _payload_dict(self._records[owner_id]).get(field) != fields:
                self._write_selection_field(owner_id, field, factory(**fields), append=False)
            for label in tags:
                if label > 0 and label != tag:
                    self._selection_pool.reserve(namespace, label)
        self._selection_refs[ref.uuid] = ref
        return self._selection_handle(ref)

    def _label_record(self, record, field, namespace, *, label=None, owner_id=None):
        if self._hash_ids is not None and owner_id is None:
            owner_id = record.owner_id
        ref = self._allocate_selection(namespace, backend_id=label, mesh_uuid=owner_id)
        set_payload_field(record, field, ref.backend_id)
        return self._selection_handle(ref)

    def _shared_selection_id(self, namespace, label, same_as):
        if same_as is None:
            return label
        if (namespace not in self._shareable_namespaces or label is not None
                or not isinstance(same_as, SelectionHandle) or same_as._model is not self
                or same_as.selection_ref.namespace != namespace):
            raise ValueError(f"same_as requires a {namespace} selection from this model")
        return same_as.selection_ref.backend_id

    def add_selection_with_helper(self, owner_id, method, fields, *, append=True):
        rule = self._selection_helper_rules[method]
        fields = dict(fields)
        key = rule.get("id_field", "id")
        if self._hash_ids is not None and type(fields.get(key)) is int:
            self._selection_pool._check_explicit(rule["namespace"], fields[key])
        if "same_as" in fields and "same_as" not in rule["allowed_fields"]:
            if rule["namespace"] not in self._shareable_namespaces:
                raise ValueError(f"same_as is not enabled for {rule['namespace']} selections")
            shared = self._shared_selection_id(rule["namespace"], fields.get(key), fields.pop("same_as"))
            if shared is not None:
                fields[key] = shared
        validate_helper_fields(method, fields, rule["allowed_fields"])
        return self._add_selection(owner_id, rule["namespace"], rule["field"], fields, append=append,
                                   id_field=key, class_path=None if append else rule.get("class_path"))

    def _add_selection(self, owner_id, namespace, field, fields, *, append, id_field="id", class_path=None):
        values = dict(fields)
        label = values.pop(id_field, None)
        if label is None and not append and not values:
            current = _payload_dict(self._records[owner_id]).get(field)
            if isinstance(current, int) and current > 0:
                label = current
        with self._selection_for(owner_id, namespace, field, values, label) as ref:
            payload = ref.backend_id
            if append or values:
                payload = {id_field: ref.backend_id, **values}
                if class_path:
                    payload = construct_api_class(self._api, class_path, payload) or payload
            self._write_selection_field(owner_id, field, payload, append=append)
        return self._selection_handle(ref)

    def _write_selection_field(self, owner_id, field, payload, *, append):
        write_selection_field(self._records[owner_id], field, payload, append=append)

    def _set_config_section(self, name, value):
        owner = name + "[*]"
        if owner in self._owner_types:
            items = _as_dict_if_available(value)
            if not isinstance(items, list):
                raise TypeError(f"{name} must contain a list of records")
            for item in items:
                self._reserve_record_ids(owner, item)
        self._config_sections[name] = value
        return self

    def _set_consumer_section(self, name, value):
        payload = _as_dict_if_available(value)
        self._model_section(name, payload)
        return self._set_config_section(name, value)

    def _model_section(self, name, explicit=MISSING):
        if explicit is MISSING:
            explicit = self._stored_section(name)
        self._validate_section(name, _as_dict_if_available(explicit))
        return self.merge_section(name, explicit)

    def _validate_section(self, name, explicit):
        """Projects may reject a combination of saved settings and bound records."""

    def _stored_section(self, name):
        if name in self._owner_sections:
            explicit = _as_dict_if_available(self._config_sections.get(name, []))
            return [*explicit, *(_snapshot(record) for record in self._owner_sections[name])]
        return self._config_sections.get(name, MISSING)

    def _config_values(self, overrides, *, skip=()):
        saved = self._config_sections.copy()
        saved.update((name, self._stored_section(name)) for name in self._owner_sections)
        return _collect_config_sections(saved, overrides, merge_bound_sections=self.merge_bound_sections, skip=skip)

    def _assemble_config(self, overrides, *, defaults=None, object_sections=None, finalize=None):
        """Fill missing sections, merge object fields and bindings, then construct the config."""
        defaults = defaults or {}
        object_sections = object_sections or {}
        values = self._config_values(overrides, skip=object_sections)
        defaulted = defaults.keys() - values.keys()
        for name, make_default in defaults.items():
            if name in defaulted:
                values[name] = make_default()

        for name, prepare_fields in object_sections.items():
            explicit = values.pop(name, MISSING)
            fields = {} if explicit is MISSING or explicit is None else _payload_dict(explicit)
            prepare_fields(values, fields)
            merged = self._model_section(name, fields)
            if merged or explicit is not MISSING:
                values[name] = merged

        if finalize is not None:
            finalize(values, defaulted)
        return self._api.config(**values)

    def config(self, **kwargs):
        return self._assemble_config(kwargs)


def _parse_list_item_consumer(consumer):
    parts = consumer.split(".")
    if len(parts) < 2 or not all(parts) or parts[-1].endswith("[*]") or any("[*]" in p for p in parts[:-2]):
        raise ValueError("unsupported ID consumer path: %r" % consumer)

    list_path = []
    for part in parts[:-1]:
        if part.endswith("[*]"):
            list_path.append(part[:-3])
        else:
            list_path.append(part)

    return tuple(list_path), parts[-1]


def _payload_dict(value):
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "as_dict"):
        payload = value.as_dict()
        if not isinstance(payload, dict):
            raise TypeError("as_dict() must return a dict")
        return dict(payload)
    raise TypeError("expected dict or generated object with as_dict()")


def _as_dict_if_available(value) -> Any:
    as_dict = getattr(value, "as_dict", None)
    return as_dict() if callable(as_dict) else value


def _snapshot(value) -> Any:
    value = _as_dict_if_available(value)
    if isinstance(value, dict):
        return {key: _snapshot(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_snapshot(item) for item in value]
    return deepcopy(value)


def _ids_at_path(value, path):
    value = _as_dict_if_available(value)
    if not path:
        labels = value if isinstance(value, (list, tuple)) else (value,)
        yield from (label for label in labels if type(label) is int)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _ids_at_path(item, path)
    elif isinstance(value, dict):
        field = path[0].removesuffix("[*]")
        if field in value:
            yield from _ids_at_path(value[field], path[1:])


def set_payload_field(record, field, value):
    if isinstance(record, _Record):
        record.fields[field] = value
        record.appended.pop(field, None)
    elif isinstance(record, dict):
        record[field] = value
    elif hasattr(record, field):
        setattr(record, field, value)
    else:
        raise TypeError("expected dict or generated object with %s field" % field)


def write_selection_field(record, field, payload, *, append):
    """Append distinct entries or set a single selection, allowing the same integer ID again."""
    current = _payload_dict(record).get(field)
    if append:
        if current is None:
            current = []
        if not isinstance(current, list):
            if isinstance(current, int):
                raise ValueError(f"cannot append {field}: a whole selection already uses ID {current}")
            raise ValueError(f"cannot append {field} to existing non-list value")
        if isinstance(record, _Record):
            record.appended.setdefault(field, []).append(payload)
            return
        if payload in current:
            return
        payload = [*current, payload]
    elif current is not None and current != []:
        if isinstance(current, int) and isinstance(payload, int) and current == payload:
            return
        raise ValueError(f"{field} already exists")

    set_payload_field(record, field, payload)


def method_group(generated, scope, names):
    """Use the generated class, or build its equivalent for per-model rule overrides."""
    names = set(names)
    group = generated.get(scope)
    if group is not None and names == {n for n in vars(group) if not n.startswith("_")}:
        return group

    def select(self, method, *, append=True, **fields):
        return self._select(method, fields, append=append)

    def bind(self, api, *args, **kwargs):
        return self._apply_binding(api, args, kwargs)

    methods = {}
    for name in names:
        if group is not None and name in vars(group):
            methods[name] = vars(group)[name]
        elif scope is None:
            methods[name] = partialmethod(select, name)
        else:
            methods[name] = partialmethod(bind, f"{scope}.{name}")
    return type("ConfiguredMethods", (), methods)

def assemble_handles(methods, relationships, helpers, *, layout):
    """Combine project handle bases with the method groups named in their layout."""
    return _handle_types(tuple(methods.METHOD_GROUPS.items()), tuple(sorted(relationships)),
                         tuple(sorted(helpers)), layout, tuple(getattr(methods, "SELECTION_TYPES", {}).items()))


@lru_cache(maxsize=128)
def _handle_types(generated_items, relationships, helpers, layout, selection_types):
    generated = dict(generated_items)
    scopes = {}
    for api in relationships:
        scope, method = api.split(".", 1)
        scopes.setdefault(scope, []).append(method)
    groups = {scope: method_group(generated, scope, names) for scope, names in scopes.items()}
    declared_types = dict(selection_types)
    selections = {scope: declared_types.get(group) or type("SelectionHandle", (SelectionHandle, group), {})
                  for scope, group in groups.items()}
    groups[None] = method_group(generated, None, helpers)
    handles = tuple(type(base.__name__, (base, *(groups[s] for s in scopes if s in groups)), {})
                    for base, scopes in layout)
    return handles, selections


def read_builder_manifest(api_module, manifest_path=None):
    module_file = getattr(api_module, "__file__", None)
    if module_file:
        path = Path(module_file).parent / (manifest_path or "builder_api_manifest.json")
        if manifest_path is not None or path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    return {}


def validate_helper_fields(method_name, payload, allowed_fields):
    allowed = set(allowed_fields)
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise TypeError(
            "%s got unsupported field(s): %s"
            % (method_name, ", ".join(unknown))
        )


def construct_api_class(api_module, class_path, payload):
    if not class_path:
        return None
    root = getattr(api_module, "Root", None)
    if root is None:
        return None

    cls = root
    parts = class_path.split(".")
    if not parts or parts[0] != "Root":
        return None
    for part in parts[1:]:
        cls = getattr(cls, part, None)
        if cls is None:
            return None
    return cls(**payload)
