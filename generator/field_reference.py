"""Shared support embedded in generated classes so standalone packages remain self-contained."""

from collections import defaultdict, deque
from copy import deepcopy
from functools import wraps
from typing import SupportsIndex


class _TypedField:
    """Class access returns the schema type. Instance access uses its field property."""

    def __init__(self, nested_type, field):
        self.nested_type = nested_type
        self.field = field

    def __get__(self, instance, owner):
        if instance is None:
            return self.nested_type
        return self.field.__get__(instance, owner)

    def __set__(self, instance, value):
        self.field.__set__(instance, value)


def _contents_revision(container) -> tuple:
    if isinstance(container, dict):
        return tuple((key, _input_revision(item)) for key, item in container.items())
    return tuple(_input_revision(item) for item in container)


def _input_revision(value):
    """Track edits to plain input containers; typed children already keep their identity."""
    if isinstance(value, (dict, list, tuple)):
        return id(value), _contents_revision(value)
    if isinstance(value, (str, int, float, bool, type(None))):
        return (type(value), value)
    return id(value)


class _InputReference:
    """Keep a mutable input alongside the validated field it produced."""

    def __init__(self, cls, field, source, current, construct):
        self.cls = cls
        self.field = field
        self.source = source
        self.current = current
        self.construct = construct
        self.revision = _contents_revision(source)
        self._item_view = None

    def item_view(self):
        if self._item_view is None:
            self._item_view = _ItemList(self)
        return self._item_view

    def __getstate__(self):
        return {**vars(self), "_item_view": None}

    def read(self):
        revision = _contents_revision(self.source)
        if revision != self.revision:
            kw = {self.field: self.source}
            node = self.cls(**kw) if self.construct is None else self.construct(self.cls, **kw)
            current = getattr(node, "_" + self.field)
            if self.field == "items" and isinstance(self.source, list) and isinstance(current, list):
                # Inserting or moving another row must preserve outstanding
                # references to the typed objects for unchanged source rows.
                previous = defaultdict(deque)
                for key, item in zip(self.revision, self.current):
                    if isinstance(item, _GeneratedNode):
                        previous[key].append(item)
                current = [previous[key].popleft() if previous.get(key) else item
                           for key, item in zip(revision, current)]
            self.current = current
            self.revision = revision
        return self.current


def _refresh_before(method):
    @wraps(method)
    def read(self, *args, **kwargs):
        self._refresh()
        if args and isinstance(args[0], _ItemList) and args[0] is not self:
            args[0]._refresh()
        return method(self, *args, **kwargs)
    return read


class _ItemList(list):
    """A list of typed items whose structural edits go to the original input list."""

    def __init__(self, reference):
        self.reference = reference
        self._rendered = None
        self._refresh()

    def _refresh(self):
        items = self.reference.read()
        if self._rendered is not items:
            list.__setitem__(self, slice(None), items)
            self._rendered = items

    # Keep ordinary list reads, including reads through a retained view, in
    # sync with edits made directly to the input list.
    __getitem__ = _refresh_before(list.__getitem__)
    __iter__ = _refresh_before(list.__iter__)
    __len__ = _refresh_before(list.__len__)
    __contains__ = _refresh_before(list.__contains__)
    __repr__ = _refresh_before(list.__repr__)
    __reversed__ = _refresh_before(list.__reversed__)
    __eq__ = _refresh_before(list.__eq__)
    __ne__ = _refresh_before(list.__ne__)
    __lt__ = _refresh_before(list.__lt__)
    __le__ = _refresh_before(list.__le__)
    __gt__ = _refresh_before(list.__gt__)
    __ge__ = _refresh_before(list.__ge__)
    __add__ = _refresh_before(list.__add__)
    __mul__ = __rmul__ = _refresh_before(list.__mul__)
    count = _refresh_before(list.count)
    index = _refresh_before(list.index)
    copy = _refresh_before(list.copy)
    __copy__ = copy

    def __radd__(self, other):
        if not isinstance(other, list):
            return NotImplemented
        return other + self.copy()

    def __setitem__(self, index, value):
        self.reference.source[index] = value

    def __delitem__(self, index):
        del self.reference.source[index]

    def insert(self, index, value):
        self.reference.source.insert(index, value)

    def append(self, value):
        self.reference.source.append(value)

    def extend(self, values):
        self.reference.source.extend(list(values))

    def clear(self):
        self.reference.source.clear()

    def reverse(self):
        self.reference.source.reverse()

    def pop(self, index: SupportsIndex = -1, /):
        item = self[index]
        del self[index]
        return item

    def remove(self, value):
        del self[self.index(value)]

    def sort(self, *, key=None, reverse=False):
        items = self.reference.read()
        order = sorted(range(len(items)), key=(items.__getitem__ if key is None else lambda i: key(items[i])),
                       reverse=reverse)
        source = self.reference.source
        source[:] = [source[i] for i in order]

    def __imul__(self, count):
        self.reference.source *= count
        return self

    def __iadd__(self, values):
        self.extend(values)
        return self

    def __deepcopy__(self, memo):
        return deepcopy(self.reference.read(), memo)

    def __reduce_ex__(self, protocol):
        return list, (self.copy(),)


class _GeneratedNode:
    def _editable_list(self, name, *, typed_items=False):
        field = vars(self)[name]
        if isinstance(field, _InputReference) and isinstance(field.source, list):
            return field.item_view() if typed_items else field.source
        return getattr(self, name)

    def _watch_inputs(self, inputs, construct=None):
        for name, source in inputs.items():
            key = "_" + name
            if isinstance(source, (dict, list)) and key in vars(self):
                current = getattr(self, key)
                if isinstance(current, _GeneratedNode):
                    items = vars(current).get("_items")
                    if isinstance(items, _InputReference) and items.source is source:
                        continue
                if current is not source:
                    vars(self)[key] = _InputReference(type(self), name, source, current, construct)

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        return value.read() if isinstance(value, _InputReference) else value

    def __setattr__(self, name, value):
        if isinstance(value, _ItemList) and vars(self).get("_" + name) is value.reference:
            # In-place operators already wrote through to the original list.
            return
        object.__setattr__(self, name, value)
        if not name.startswith("_") and isinstance(value, (list, dict)):
            self._watch_inputs({name: value})

    def __deepcopy__(self, memo):
        """Detach a configuration from every source while preserving generated types."""
        result = object.__new__(type(self))
        memo[id(self)] = result
        for name in vars(self):
            object.__setattr__(result, name, deepcopy(getattr(self, name), memo))
        return result
