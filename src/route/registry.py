"""Read menu labels without executing a recording. Load code only for the active operation."""

from contextlib import contextmanager
from inspect import isabstract

from src.core.local_meta import literal_fields, local_meta, meta_fields, meta_label
from src.route.base_scheduler import BaseScheduler
from src.route.store import Route


def route_labels(route: Route) -> dict[str, str]:
    """Best-effort labels for literal META entries. Dynamic definitions resolve at execution."""
    entries = meta_fields(route.meta_file)
    if "scheduler" in entries:
        return {route.type_id: meta_label(entries, route.type_id)}
    labels = {key: meta_label(literal_fields(value), key) for key, value in entries.items()}
    return labels or {route.type_id: route.type_id}


@contextmanager
def route_scheduler(route: Route):
    with local_meta(route.meta_file) as meta:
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
