"""Minimal JSON Schema (draft 2020-12 subset) validator for policy packs.

The core keeps its dependency set small; policy-pack documents are validated
against the shared ``contracts/policy-pack.schema.json`` using the keywords
that schema actually uses (type, const, enum, pattern, lengths, numeric bounds,
required, properties, items, propertyNames, additionalProperties).
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Mapping


def load_policy_pack_schema() -> dict[str, Any]:
    """Load the packaged policy-pack schema (single shared contract copy)."""

    candidate = (
        Path(__file__).resolve().parent.parent
        / "contracts"
        / "policy-pack.schema.json"
    )
    if not candidate.is_file():
        candidate = (
            Path(__file__).resolve().parent.parent.parent.parent
            / "contracts"
            / "policy-pack.schema.json"
        )
    import json

    schema = json.loads(candidate.read_text(encoding="utf-8"))
    if not isinstance(schema, dict):
        raise ValueError("policy pack schema must be an object")
    return schema


def _type_matches(value: object, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "array":
        return isinstance(value, (list, tuple))
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False


def validate_json_schema(
    instance: object,
    schema: Mapping[str, Any],
    *,
    path: str = "$",
    root_schema: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return a list of ``path: message`` validation errors (empty = valid)."""

    root = root_schema or schema
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        target: Any = root
        for part in ref[2:].split("/"):
            target = target[part]
        if isinstance(target, Mapping):
            return validate_json_schema(instance, target, path=path, root_schema=root)
    errors: list[str] = []
    if "anyOf" in schema:
        options = schema.get("anyOf")
        if isinstance(options, list) and options:
            option_errors = [
                validate_json_schema(instance, option, path=path, root_schema=root)
                for option in options
                if isinstance(option, Mapping)
            ]
            if all(option_errors):
                errors.append(f"{path}: does not match any allowed shape")
            return errors
    expected_type = schema.get("type")
    if expected_type is not None:
        types = expected_type if isinstance(expected_type, list) else [expected_type]
        if not any(_type_matches(instance, item) for item in types):
            return [f"{path}: expected type {expected_type}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: must be one of {schema['enum']!r}")
    if isinstance(instance, str):
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.search(pattern, instance) is None:
            errors.append(f"{path}: does not match pattern")
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(instance) < min_length:
            errors.append(f"{path}: shorter than minLength")
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and len(instance) > max_length:
            errors.append(f"{path}: longer than maxLength")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            errors.append(f"{path}: below minimum")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and instance > maximum:
            errors.append(f"{path}: above maximum")
    if isinstance(instance, Mapping):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if key not in instance:
                    errors.append(f"{path}.{key}: missing required field")
        properties = schema.get("properties")
        props = properties if isinstance(properties, Mapping) else {}
        additional = schema.get("additionalProperties", True)
        property_names = schema.get("propertyNames")
        for key, value in instance.items():
            key_path = f"{path}.{key}"
            if isinstance(property_names, Mapping):
                errors.extend(
                    validate_json_schema(str(key), property_names, path=key_path, root_schema=root)
                )
            if key in props and isinstance(props[key], Mapping):
                errors.extend(
                    validate_json_schema(value, props[key], path=key_path, root_schema=root)
                )
            elif additional is False:
                errors.append(f"{key_path}: additional property not allowed")
            elif isinstance(additional, Mapping):
                errors.extend(
                    validate_json_schema(value, additional, path=key_path, root_schema=root)
                )
        min_props = schema.get("minProperties")
        if isinstance(min_props, int) and len(instance) < min_props:
            errors.append(f"{path}: too few properties")
        max_props = schema.get("maxProperties")
        if isinstance(max_props, int) and len(instance) > max_props:
            errors.append(f"{path}: too many properties")
    if isinstance(instance, (list, tuple)):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, item in enumerate(instance):
                errors.extend(
                    validate_json_schema(
                        item, items, path=f"{path}[{index}]", root_schema=root
                    )
                )
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(instance) < min_items:
            errors.append(f"{path}: fewer than minItems")
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(instance) > max_items:
            errors.append(f"{path}: more than maxItems")
    return errors


__all__ = ["load_policy_pack_schema", "validate_json_schema"]
