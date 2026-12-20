"""Small model-facing tool shapes; authority and validation use the full catalog.

This is a lossy display projection, never a validator or authorization digest.
Detailed descriptions and constraints remain available through schema lookup.
"""
from __future__ import annotations

import json
import re
from copy import deepcopy


def purpose(description: str, limit: int = 200) -> str:
    text = description.strip()
    if len(text) <= limit:
        return text
    sentence = re.split(r'(?<=[.!?。！？])(?:\s+|$)', text, maxsplit=1)[0]
    if len(sentence) <= limit:
        return sentence
    return text[:limit].rstrip() + '…'


def parameters(schema: dict) -> dict:
    """Keep names, types, required fields and small choices; omit bulky rules."""
    compact = {}
    if 'type' in schema:
        compact['type'] = deepcopy(schema['type'])
    for key in ('enum', 'const'):
        if key in schema and len(json.dumps(schema[key], ensure_ascii=False)) <= 240:
            compact[key] = deepcopy(schema[key])
    if 'properties' in schema:
        compact['properties'] = {name:parameters(child) for name, child in schema['properties'].items()}
    if 'required' in schema:
        compact['required'] = list(schema['required'])
    if 'items' in schema:
        items = schema['items']
        compact['items'] = [parameters(item) for item in items] if isinstance(items, list) else parameters(items)
    if 'additionalProperties' in schema:
        additional = schema['additionalProperties']
        compact['additionalProperties'] = parameters(additional) if isinstance(additional, dict) else additional
    # Removing constraints can make disjoint oneOf branches overlap. Advertise
    # their union, so the projection cannot falsely demand exactly one match.
    choices = schema.get('anyOf') or schema.get('oneOf')
    if choices:
        unique = {json.dumps(parameters(branch), ensure_ascii=False, sort_keys=True):parameters(branch)
                  for branch in choices}
        compact['anyOf'] = list(unique.values())
    if 'allOf' in schema:
        compact['allOf'] = [parameters(branch) for branch in schema['allOf']]
    return compact
