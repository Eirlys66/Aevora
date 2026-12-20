"""本地 JSON Schema 子集检查，不解析引用或发起网络请求。

外部工具遇到未知约束时，按用户决定保留工具、明确警告并将整个参数Schema
交给远端校验；原始Schema仍用于授权摘要。内部工具继续使用既有严格校验。
已知结构损坏或过深不属于未知约束兼容范围。

支持范围（覆盖 MCP 工具实际会用的部分）：

* ``type``（含 type 数组）、``enum``、``const``
* ``object``：``properties`` / ``required`` / ``additionalProperties`` / ``dependentRequired``
* ``array``：``items`` / ``minItems`` / ``maxItems`` / ``uniqueItems``
* ``string``：``minLength`` / ``maxLength`` / ``pattern``（只接受可编译的）
* ``number`` / ``integer``：``minimum`` / ``maximum`` / ``exclusiveMinimum``
  / ``exclusiveMaximum`` / ``multipleOf``
* ``anyOf`` / ``oneOf`` / ``allOf``（递归，但不含远程引用）

``$ref``、``if/then/else``、``dependentSchemas``等未知形式不在本地求值；
严格能力检查仍会报不支持，外部兼容入口返回未知关键字并跳过本地参数校验。
"""

from __future__ import annotations

import re
from typing import Any

#: 本地能检查的关键字；不在此表中的外部约束必须明确标注为远端校验。
_ALLOWED_KEYS = frozenset({
    "type", "enum", "const", "properties", "required", "additionalProperties",
    "items", "minItems", "maxItems", "minLength", "maxLength", "pattern",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "anyOf", "oneOf", "allOf", "title", "description", "default", "examples",
    "format", "deprecated", "readOnly", "writeOnly",
    "uniqueItems", "dependentRequired",
})

#: 这些键即使出现在白名单里也只当注释，不参与校验（避免据 format 猜出
#: 一个远端根本没承诺的约束）。
_IGNORED_KEYS = frozenset({
    "title", "description", "default", "examples", "format", "deprecated",
    "readOnly", "writeOnly",
})

_MAX_DEPTH = 16


class SchemaUnsupported(ValueError):
    """严格检查不支持，或Schema已知结构损坏／嵌套过深。"""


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


def check_supported(schema: Any, *, depth: int = 0,
                    unknown_constraints: list[str] | None = None) -> None:
    """Strict by default; an explicit collector permits unknown keywords only."""
    if depth > _MAX_DEPTH:
        raise SchemaUnsupported("Schema 嵌套过深")
    if not isinstance(schema, dict):
        raise SchemaUnsupported("Schema 必须是 JSON 对象")
    # Strict capability checks explain references explicitly. Compatibility
    # collection records their keyword only; it never resolves their value.
    if unknown_constraints is None and ("$ref" in schema or "$dynamicRef" in schema):
        raise SchemaUnsupported("不支持 $ref（不允许联网解析远程引用）")
    unknown = sorted(set(schema) - _ALLOWED_KEYS)
    if unknown:
        if unknown_constraints is None:
            raise SchemaUnsupported(f"不支持的 Schema 关键字：{'、'.join(unknown[:5])}")
        unknown_constraints.extend(unknown)
    if 'uniqueItems' in schema and type(schema['uniqueItems']) is not bool:
        raise SchemaUnsupported('uniqueItems 必须是布尔值')
    if 'dependentRequired' in schema:
        dependencies = schema['dependentRequired']
        if not isinstance(dependencies, dict) or any(
            not isinstance(name, str) or not isinstance(required, list)
            or any(not isinstance(field, str) for field in required)
            or len(set(required)) != len(required)
            for name, required in dependencies.items()
        ):
            raise SchemaUnsupported('dependentRequired 必须映射到不重复的字段名数组')
    for key in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(key)
        if branches is None:
            continue
        if not isinstance(branches, list) or not branches:
            raise SchemaUnsupported(f"{key} 必须是非空数组")
        for branch in branches:
            check_supported(branch, depth=depth + 1, unknown_constraints=unknown_constraints)
    properties = schema.get("properties")
    if properties is not None:
        if not isinstance(properties, dict):
            raise SchemaUnsupported("properties 必须是对象")
        for subschema in properties.values():
            check_supported(subschema, depth=depth + 1, unknown_constraints=unknown_constraints)
    items = schema.get("items")
    if items is not None:
        if isinstance(items, list):
            # 元组式 items 在 MCP 里几乎不出现，逐个递归反而容易误判。
            for subschema in items:
                check_supported(subschema, depth=depth + 1, unknown_constraints=unknown_constraints)
        else:
            check_supported(items, depth=depth + 1, unknown_constraints=unknown_constraints)
    additional = schema.get("additionalProperties")
    if additional is not None and not isinstance(additional, bool):
        check_supported(additional, depth=depth + 1, unknown_constraints=unknown_constraints)
    pattern = schema.get("pattern")
    if pattern is not None:
        if not isinstance(pattern, str):
            raise SchemaUnsupported("pattern 必须是字符串")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise SchemaUnsupported(f"pattern 无法编译：{exc}") from None


def unrecognized_constraints(schema: Any) -> tuple[str, ...]:
    """Inspect known structure without interpreting unknown values or refs."""
    unknown: list[str] = []
    check_supported(schema, unknown_constraints=unknown)
    return tuple(sorted(set(unknown)))


def validate_external(schema: Any, arguments: Any) -> tuple[str, ...]:
    """Return deferred keywords, or fully validate a locally supported schema."""
    unknown = unrecognized_constraints(schema)
    if not unknown:
        validate(schema, arguments)
    return unknown


def _fail(message: str, path: str) -> None:
    raise SchemaViolation(f"{path or '参数'}：{message}", path=path)


def _json_equality_key(value: Any):
    """JSON equality: booleans differ from numbers; object order is irrelevant."""
    if value is None:
        return ('null',)
    if isinstance(value, bool):
        return ('boolean', value)
    if isinstance(value, (int, float)):
        return ('number', value)
    if isinstance(value, str):
        return ('string', value)
    if isinstance(value, list):
        return ('array', tuple(_json_equality_key(item) for item in value))
    if isinstance(value, dict):
        return ('object', frozenset((name, _json_equality_key(item)) for name, item in value.items()))
    raise SchemaViolation('参数必须是有效 JSON 值')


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
        if schema.get('uniqueItems') is True:
            seen = set()
            for index, item in enumerate(value):
                key = _json_equality_key(item)
                if key in seen:
                    _fail('数组元素不得重复', f'{path}[{index}]')
                seen.add(key)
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
        for trigger, required_fields in schema.get('dependentRequired', {}).items():
            if trigger in value:
                missing = [name for name in required_fields if name not in value]
                if missing:
                    _fail(f"字段 {trigger} 依赖 {'、'.join(missing)}", path)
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
