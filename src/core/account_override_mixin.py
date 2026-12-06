from types import MethodType

from src.core.task_config import coerce_override_value
from src.tasks.account.account_scope_store import get_account_task_overrides


class AccountOverrideMixin:
    """Per-account configuration override via config.get() monkey-patch."""

    def _bind_account_aware_config_get(self):
        cfg = getattr(self, "config", None)
        if cfg is None or getattr(cfg, "_account_get_patched", False):
            return

        raw_get = cfg.get

        def _patched_get(config_obj, key, default=None):
            return self._config_get_with_account_override(key, default, raw_get)

        cfg._raw_get = raw_get
        cfg.get = MethodType(_patched_get, cfg)
        cfg._account_get_patched = True

    def _raw_cfg_get(self, key, default=None):
        cfg = getattr(self, "config", None)
        if cfg is None:
            return default

        raw_get = getattr(cfg, "_raw_get", None)
        if callable(raw_get):
            return raw_get(key, default)

        return dict.get(cfg, key, default)

    def _is_account_override_enabled(self):
        cfg = getattr(self, "config", None)
        if cfg is None:
            return False

        if "多账户独立配置" in cfg:
            return bool(self._raw_cfg_get("多账户独立配置", False))
        return True

    def _account_override_for(self, config_name: str) -> dict:
        if not getattr(self, "running", False):
            return {}
        if not self._is_account_override_enabled():
            return {}

        account_id = (getattr(self, "current_account_id", "") or "").strip()
        account_name = (getattr(self, "current_user", "") or "").strip()
        if not account_id and not account_name:
            return {}

        return get_account_task_overrides(account_id or account_name, config_name, account_name=account_name)

    _coerce_override_value = staticmethod(coerce_override_value)

    def _config_get_with_account_override(self, key, default, raw_get):
        base_value = raw_get(key, default)

        if not getattr(self, "running", False):
            return base_value

        if not self._is_account_override_enabled():
            return base_value

        account_id = (getattr(self, "current_account_id", "") or "").strip()
        account_name = (getattr(self, "current_user", "") or "").strip()
        if not account_id and not account_name:
            return base_value

        task_name = self.__class__.__name__
        account_overrides = get_account_task_overrides(account_id or account_name, task_name, account_name=account_name)
        if key not in account_overrides:
            return base_value

        return self._coerce_override_value(base_value, account_overrides.get(key))

    def cfg_get(self, key, default=None):
        return self._config_get_with_account_override(key, default, self._raw_cfg_get)
