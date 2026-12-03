"""Read menu labels without executing a recording. Load code only for the active operation."""

import ast
import sys
from contextlib import contextmanager
from inspect import isabstract
from types import ModuleType
from uuid import uuid4

from src.route.base_scheduler import BaseScheduler
from src.route.store import Route


def _literal_fields(node):
    if not isinstance(node, ast.Dict):
        return {}
    return {key.value: value for key, value in zip(node.keys, node.values)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)}


def _label(fields, fallback):
    name = fields.get("name")
    if isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value:
        return name.value
    return fallback


def route_labels(route: Route) -> dict[str, str]:
    """Best-effort labels for literal META entries. Dynamic definitions resolve at execution."""
    tree = ast.parse(route.meta_file.read_bytes(), filename=str(route.meta_file))
    entries = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "META":
                entries = _literal_fields(statement.value)
            elif (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                  and target.value.id == "META" and isinstance(target.slice, ast.Constant)
                  and isinstance(target.slice.value, str)):
                entries[target.slice.value] = statement.value
    if "scheduler" in entries:
        return {route.type_id: _label(entries, route.type_id)}
    labels = {key: _label(_literal_fields(value), key) for key, value in entries.items()}
    return labels or {route.type_id: route.type_id}


@contextmanager
def route_scheduler(route: Route):
    """Keep relative imports available for the whole operation, even in a renamed UUID folder."""
    path = route.meta_file.resolve()
    package = f"_route_{uuid4().hex}"
    module = ModuleType(package)
    module.__file__ = str(path)
    module.__package__ = package
    module.__path__ = [str(path.parent)]
    sys.modules[package] = module
    try:
        exec(compile(path.read_bytes(), str(path), "exec"), vars(module))
        meta = getattr(module, "META", None)
        if not isinstance(meta, dict):
            raise ValueError("META must be a dictionary")
        # A single scheduler is enough for a private route. The keyed format also
        # supports switching between multiple behaviors in the editor.
        spec = meta if "scheduler" in meta else meta.get(route.type_id)
        if not isinstance(spec, dict):
            raise ValueError(f"Missing route type {route.type_id!r} in META")
        factory = spec.get("scheduler")
        invalid_class = isinstance(factory, type) and (not issubclass(factory, BaseScheduler) or isabstract(factory))
        if not callable(factory) or invalid_class:
            raise ValueError("Expected a concrete route scheduler or factory")
        yield factory
    finally:
        for name in tuple(sys.modules):
            if name == package or name.startswith(package + "."):
                sys.modules.pop(name, None)
