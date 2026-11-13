"""本地 JSON Schema 校验：调用前把参数结构和授权版本对齐，不联网。

为什么不用现成库：`jsonschema` 会为远程 ``$ref`` 发起网络请求，而这里处理的是
**远端 MCP 提供的、不可信的** Schema。让它去解析远程引用等于把"某个字段写错"
变成"向任意地址发请求"。所以只实现一个自足子集，遇到不支持的结构在加载阶段
就明确拒绝，而不是运行时悄悄跳过校验。

支持范围（覆盖 MCP 工具实际会用的部分）：

* ``type``（含 type 数组）、``enum``、``const``
* ``object``：``properties`` / ``required`` / ``additionalProperties``（bool）
* ``array``：``items`` / ``minItems`` / ``maxItems``
* ``string``：``minLength`` / ``maxLength`` / ``pattern``（只接受可编译的）
* ``number`` / ``integer``：``minimum`` / ``maximum`` / ``exclusiveMinimum``
  / ``exclusiveMaximum`` / ``multipleOf``
* ``anyOf`` / ``oneOf`` / ``allOf``（递归，但不含远程引用）

明确不支持并拒绝：``$ref``（任何形式）、``if/then/else``、``dependentSchemas``、
``patternProperties``、``unevaluatedProperties``。拒绝发生在**加载**时，
被拒的工具不会出现在 ``tools`` 数组里，理由写进 ``SkippedPackage``。
"""

from __future__ import annotations

import re
from typing import Any

#: 允许出现的 Schema 关键字。出现白名单外的键就拒绝——静默忽略未知约束，
#: 会让"校验通过"比"没校验"更危险。
_ALLOWED_KEYS = frozenset({
    "type", "enum", "const", "properties", "required", "additionalProperties",
    "items", "minItems", "maxItems", "minLength", "maxLength", "pattern",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "anyOf", "oneOf", "allOf", "title", "description", "default", "examples",
    "format", "deprecated", "readOnly", "writeOnly",
})

#: 这些键即使出现在白名单里也只当注释，不参与校验（避免据 format 猜出
#: 一个远端根本没承诺的约束）。
_IGNORED_KEYS = frozenset({
    "title", "description", "default", "examples", "format", "deprecated",
    "readOnly", "writeOnly",
})

_MAX_DEPTH = 16


class SchemaUnsupported(ValueError):
    """Schema 用了本校验器不支持的结构：加载阶段就该拒绝这个工具。"""


class SchemaViolation(ValueError):
    """参数不符合 Schema。"""

    def __init__(self, message: str, *, path: str = "") -> None:
        self.path = path
        super().__init__(message)


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unknown"


def _matches_type(value: Any, expected: str) -> bool:
    actual = _type_of(value)
    if expected == "number":
        return actual in ("number", "integer")  # 整数是合法的 number
    if expected == "integer":
        return actual == "integer" or (actual == "number" and float(value).is_integer())
    return actual == expected


def check_supported(schema: Any, *, depth: int = 0) -> None:
    """加载时调用：不支持就抛 `SchemaUnsupported`，绝不降级为"跳过校验"。"""
    if depth > _MAX_DEPTH:
        raise SchemaUnsupported("Schema 嵌套过深")
    if not isinstance(schema, dict):
        raise SchemaUnsupported("Schema 必须是 JSON 对象")
    # $ref 优先判定：它是最常见的"悄悄联网"入口，报错要直接点明原因，
    # 不能被"未知关键字"这句泛化信息盖住。
    if "$ref" in schema or "$dynamicRef" in schema:
        raise SchemaUnsupported("不支持 $ref（不允许联网解析远程引用）")
    unknown = sorted(set(schema) - _ALLOWED_KEYS)
    if unknown:
        raise SchemaUnsupported(f"不支持的 Schema 关键字：{'、'.join(unknown[:5])}")
    for key in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(key)
        if branches is None:
            continue
        if not isinstance(branches, list) or not branches:
            raise SchemaUnsupported(f"{key} 必须是非空数组")
        for branch in branches:
            check_supported(branch, depth=depth + 1)
    properties = schema.get("properties")
    if properties is not None:
        if not isinstance(properties, dict):
            raise SchemaUnsupported("properties 必须是对象")
        for subschema in properties.values():
            check_supported(subschema, depth=depth + 1)
    items = schema.get("items")
    if items is not None:
        if isinstance(items, list):
            # 元组式 items 在 MCP 里几乎不出现，逐个递归反而容易误判。
            for subschema in items:
                check_supported(subschema, depth=depth + 1)
        else:
            check_supported(items, depth=depth + 1)
    additional = schema.get("additionalProperties")
    if additional is not None and not isinstance(additional, bool):
        check_supported(additional, depth=depth + 1)
    pattern = schema.get("pattern")
    if pattern is not None:
        if not isinstance(pattern, str):
            raise SchemaUnsupported("pattern 必须是字符串")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise SchemaUnsupported(f"pattern 无法编译：{exc}") from None


def _fail(message: str, path: str) -> None:
    raise SchemaViolation(f"{path or '参数'}：{message}", path=path)


def _check_value(schema: dict[str, Any], value: Any, path: str) -> None:
    if not isinstance(schema, dict):
        return

    expected = schema.get("type")
    if expected is not None:
        options = expected if isinstance(expected, list) else [expected]
        if not any(isinstance(option, str) and _matches_type(value, option)
                   for option in options):
            _fail(f"类型应为 {'/'.join(str(o) for o in options)}，实际是 {_type_of(value)}", path)

    if "const" in schema and value != schema["const"]:
        _fail(f"必须是 {schema['const']!r}", path)
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        _fail(f"取值必须是 {'/'.join(repr(item) for item in enum[:8])} 之一", path)

    for key, mode in (("anyOf", "anyOf"), ("oneOf", "oneOf")):
        branches = schema.get(key)
        if not isinstance(branches, list):
            continue
        passed = 0
        last_error: SchemaViolation | None = None
        for branch in branches:
            try:
                _check_value(branch, value, path)
                passed += 1
            except SchemaViolation as exc:
                last_error = exc
        if mode == "anyOf" and passed == 0:
            _fail(last_error.args[0] if last_error else "不满足任何分支", path)
        if mode == "oneOf" and passed != 1:
            _fail(f"应恰好满足一个分支，实际满足 {passed} 个", path)
    branches = schema.get("allOf")
    if isinstance(branches, list):
        for branch in branches:
            _check_value(branch, value, path)

    if isinstance(value, bool):
        return  # bool 是 int 的子类，后面数值检查要跳过

    if isinstance(value, (int, float)):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and value < minimum:
            _fail(f"不得小于 {minimum}", path)
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and value > maximum:
            _fail(f"不得大于 {maximum}", path)
        exclusive_min = schema.get("exclusiveMinimum")
        if isinstance(exclusive_min, (int, float)) and value <= exclusive_min:
            _fail(f"必须大于 {exclusive_min}", path)
        exclusive_max = schema.get("exclusiveMaximum")
        if isinstance(exclusive_max, (int, float)) and value >= exclusive_max:
            _fail(f"必须小于 {exclusive_max}", path)
        multiple = schema.get("multipleOf")
        if isinstance(multiple, (int, float)) and multiple:
            quotient = value / multiple
            if abs(quotient - round(quotient)) > 1e-9:
                _fail(f"必须是 {multiple} 的整数倍", path)

    if isinstance(value, str):
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            _fail(f"长度不得小于 {min_length}", path)
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            _fail(f"长度不得大于 {max_length}", path)
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                matched = re.search(pattern, value)
            except re.error:
                matched = True  # 加载阶段已拒绝不可编译的 pattern
            if not matched:
                _fail("格式不符合 pattern", path)

    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                _check_value(items, item, f"{path}[{index}]")
        elif isinstance(items, list):
            for index, item in enumerate(value):
                if index < len(items):
                    _check_value(items[index], item, f"{path}[{index}]")
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            _fail(f"元素不得少于 {min_items} 个", path)
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            _fail(f"元素不得多于 {max_items} 个", path)

    if isinstance(value, dict):
        properties = schema.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        required = schema.get("required")
        if isinstance(required, list):
            missing = [name for name in required if name not in value]
            if missing:
                _fail(f"缺少必填字段 {'、'.join(str(m) for m in missing[:5])}", path)
        for name, item in value.items():
            subschema = properties.get(name)
            if isinstance(subschema, dict):
                _check_value(subschema, item, f"{path}.{name}")
                continue
            additional = schema.get("additionalProperties")
            if additional is False:
                _fail(f"不接受额外字段 {name!r}", path)
            elif isinstance(additional, dict):
                _check_value(additional, item, f"{path}.{name}")


def validate(schema: Any, arguments: Any) -> None:
    """校验参数；不通过抛 `SchemaViolation`（带可读路径）。"""
    if not isinstance(schema, dict):
        return
    _check_value(schema, arguments, "")
