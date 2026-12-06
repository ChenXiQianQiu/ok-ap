"""Shared typed helpers for the test suite."""

from __future__ import annotations

from ok.feature.FeatureSet import FeatureSet

from src.config import TemplateMatchingConfig
from src.config import config as app_config


def load_split_features(
    matching: TemplateMatchingConfig | None = None,
    *,
    debug: bool = False,
) -> FeatureSet:
    """Load split templates with ``coco_json=None``.

    Upstream ``ok-script==3.0.14`` annotates ``FeatureSet.__init__(coco_json: str)``
    even though ``ok/__init__.py`` passes ``None`` and ``get_path_relative_to_exe(None)``
    returns ``None`` to enable split-template mode.
    """
    settings = app_config["template_matching"] if matching is None else matching
    return FeatureSet(debug=debug, coco_json=None, **settings)  # ty: ignore[invalid-argument-type]
