"""任务、账号覆盖和配置编辑器共享的配置类型与转换规则。"""

import math
from collections.abc import Callable, Mapping, Sequence
from typing import TypedDict, overload

type TaskConfigValue = bool | int | float | str | list[str] | tuple[str, ...] | None


class ConfigTypeSpec(TypedDict, total=False):
    """ok-script 配置控件及项目扩展支持的元数据。"""

    type: str
    options: list[str]
    sub_configs: Mapping[bool, list[str]] | Mapping[str, list[str]] | Mapping[bool | str, list[str]]
    option_groups: Mapping[str, list[str]]
    option_labels: Mapping[str, str]
    options_provider: Callable[[], dict[str, str]]
    repeat_key: str
    collapsible: bool
    min: int | float
    max: int | float
    step: int | float


def config_bool(value: object, default: bool) -> bool:
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().casefold()
        if token in {"true", "1", "yes", "on", "是", "开启"}:
            return True
        if token in {"false", "0", "no", "off", "否", "关闭"}:
            return False
    return default


def config_int(value: object, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    if isinstance(value, float) and not value.is_integer():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def config_float(value: object, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def config_string_list(value: object, default: Sequence[str]) -> list[str]:
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return list(value)
    return list(default)


@overload
def coerce_override_value(base_value: TaskConfigValue, override_value: TaskConfigValue) -> TaskConfigValue: ...


@overload
def coerce_override_value(base_value: object, override_value: object) -> object: ...


def coerce_override_value(base_value: object, override_value: object) -> object:
    """沿用旧账号覆盖的空值、文本和非字符串列表语义。"""
    if base_value is None or override_value is None:
        return override_value
    if isinstance(base_value, bool):
        return config_bool(override_value, base_value)
    if isinstance(base_value, int):
        return config_int(override_value, base_value)
    if isinstance(base_value, float):
        return config_float(override_value, base_value)
    if isinstance(base_value, str):
        return str(override_value)
    if isinstance(base_value, list) and all(isinstance(item, str) for item in base_value):
        return config_string_list(override_value, base_value)
    return override_value if isinstance(override_value, type(base_value)) else base_value
