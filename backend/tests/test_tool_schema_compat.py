"""Constraints used by real MCP catalogs must be checked before execution."""
import pytest

from app.services.daily_tool_schema import (
    SchemaUnsupported, SchemaViolation, check_supported, validate,
)


@pytest.mark.parametrize('values', [
    ['a', 'a'], [{'x': 1, 'y': 2}, {'y': 2, 'x': 1}], [1, 1.0],
    [[1, {'a': True}], [1.0, {'a': True}]],
])
def test_unique_items_rejects_json_equal_values(values):
    schema = {'type': 'object', 'properties': {
        'tags': {'type': 'array', 'uniqueItems': True},
    }}
    check_supported(schema)
    with pytest.raises(SchemaViolation, match='重复'):
        validate(schema, {'tags': values})


@pytest.mark.parametrize('values', [[True, 1], [False, 0], ['1', 1], [None, 'null']])
def test_unique_items_distinguishes_json_types(values):
    schema = {'type': 'array', 'uniqueItems': True}
    check_supported(schema)
    validate(schema, values)


def test_dependent_required_enforces_presence_in_both_directions():
    schema = {'type': 'object', 'properties': {
        'game_id': {'type': 'string'}, 'at': {'type': 'string'},
    }, 'dependentRequired': {'game_id': ['at'], 'at': ['game_id']}}
    check_supported(schema)
    validate(schema, {})
    validate(schema, {'game_id': 'table-1', 'at': 'tomorrow'})
    for partial in [{'game_id': 'table-1'}, {'at': 'tomorrow'}]:
        with pytest.raises(SchemaViolation, match='依赖'):
            validate(schema, partial)


@pytest.mark.parametrize('bad', [
    {'uniqueItems': 'yes'}, {'dependentRequired': []},
    {'dependentRequired': {'a': 'b'}}, {'dependentRequired': {'a': [1]}},
    {'dependentRequired': {'a': ['b', 'b']}},
])
def test_malformed_constraints_are_rejected_at_loading(bad):
    with pytest.raises(SchemaUnsupported):
        check_supported({'type': 'object', **bad})


def test_remote_refs_remain_unsupported():
    with pytest.raises(SchemaUnsupported, match='ref'):
        check_supported({'$ref': 'https://example.invalid/schema'})
