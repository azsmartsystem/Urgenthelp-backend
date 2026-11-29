"""Generate a Postman Collection v2.1.0 JSON directly from FastAPI's OpenAPI schema.

Usage:
    cd backend && uv run python -m scripts.export_postman
"""

import argparse
import json
import sys
from pathlib import Path

from app.main import app

_POSTMAN_SCHEMA_V21 = "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"
_HTTP_METHODS: tuple[str, ...] = ("get", "post", "put", "patch", "delete", "options", "head")
_TOKEN_SAVE_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/auth/login",
        "/api/v1/auth/otp/verify",
        "/api/v1/auth/email/verify",
        "/api/v1/auth/refresh",
    }
)
_POST_RESPONSE_TOKEN_SCRIPT: list[str] = [
    "if (pm.response.code === 200 || pm.response.code === 201) {",
    "    const data = pm.response.json();",
    "    if (data.access_token) {",
    '        pm.collectionVariables.set("access_token", data.access_token);',
    "    }",
    "    if (data.refresh_token) {",
    '        pm.collectionVariables.set("refresh_token", data.refresh_token);',
    "    }",
    "}",
]


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        return list(value)
    return []


def _resolve_ref(ref: str, components: dict[str, object]) -> dict[str, object]:
    if not ref.startswith("#/components/schemas/"):
        return {}
    schema_name = ref.removeprefix("#/components/schemas/")
    schemas = _as_dict(components.get("schemas"))
    return _as_dict(schemas.get(schema_name))


def _sample_from_schema(
    schema_obj: object,
    components: dict[str, object],
    *,
    seen_refs: frozenset[str] = frozenset(),
) -> object:
    schema = _as_dict(schema_obj)
    if not schema:
        return {}

    ref = schema.get("$ref")
    if isinstance(ref, str):
        if ref in seen_refs:
            return {}
        resolved = _resolve_ref(ref, components)
        return _sample_from_schema(
            resolved,
            components,
            seen_refs=seen_refs | {ref},
        )

    examples = _as_list(schema.get("examples"))
    if examples:
        return examples[0]
    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]

    enum_vals = _as_list(schema.get("enum"))
    if enum_vals:
        return enum_vals[0]

    for union_key in ("anyOf", "oneOf"):
        variants = _as_list(schema.get(union_key))
        if variants:
            non_null = [v for v in variants if _as_dict(v).get("type") != "null"]
            chosen = non_null[0] if non_null else variants[0]
            return _sample_from_schema(chosen, components, seen_refs=seen_refs)

    all_of = _as_list(schema.get("allOf"))
    if all_of:
        merged: dict[str, object] = {}
        for part in all_of:
            sample = _sample_from_schema(part, components, seen_refs=seen_refs)
            if isinstance(sample, dict):
                merged.update(sample)
        return merged

    schema_type = schema.get("type")
    schema_format = schema.get("format")

    if schema_type == "object" or "properties" in schema:
        props = _as_dict(schema.get("properties"))
        return {
            prop_name: _sample_from_schema(prop_schema, components, seen_refs=seen_refs)
            for prop_name, prop_schema in props.items()
        }

    if schema_type == "array":
        items = schema.get("items")
        if items is not None:
            return [_sample_from_schema(items, components, seen_refs=seen_refs)]
        return []

    if schema_type == "boolean":
        return True
    if schema_type == "integer":
        return 1
    if schema_type == "number":
        return 1.0
    if schema_type == "null":
        return None

    if schema_format == "uuid":
        return "00000000-0000-0000-0000-000000000000"
    if schema_format == "email":
        return "user@example.com"
    if schema_format == "date-time":
        return "2026-12-01T10:00:00Z"
    if schema_format == "binary":
        return ""
    return "string"


def _build_url(
    path: str,
    parameters: list[object],
    components: dict[str, object],
) -> dict[str, object]:
    raw_segments = [seg for seg in path.strip("/").split("/") if seg]
    postman_segments: list[str] = []
    for seg in raw_segments:
        if seg.startswith("{") and seg.endswith("}"):
            postman_segments.append(f":{seg[1:-1]}")
        else:
            postman_segments.append(seg)

    postman_path = "/" + "/".join(postman_segments) if postman_segments else ""
    path_vars: list[dict[str, object]] = []
    query_params: list[dict[str, object]] = []

    for param_obj in parameters:
        param = _as_dict(param_obj)
        param_in = param.get("in")
        param_name = str(param.get("name", ""))
        if not param_name:
            continue
        param_schema = _as_dict(param.get("schema"))
        sample = _sample_from_schema(param_schema, components)
        value_str = "" if sample is None else str(sample)

        if param_in == "path":
            path_vars.append(
                {
                    "key": param_name,
                    "value": value_str,
                    "description": str(param.get("description", "")),
                }
            )
        elif param_in == "query":
            required = bool(param.get("required", False))
            query_params.append(
                {
                    "key": param_name,
                    "value": value_str,
                    "disabled": not required,
                    "description": str(param.get("description", "")),
                }
            )

    url: dict[str, object] = {
        "raw": f"{{{{base_url}}}}{postman_path}",
        "host": ["{{base_url}}"],
        "path": postman_segments,
    }
    if path_vars:
        url["variable"] = path_vars
    if query_params:
        url["query"] = query_params
    return url


def _build_request_body(
    path: str,
    operation: dict[str, object],
    components: dict[str, object],
) -> tuple[dict[str, object] | None, list[dict[str, str]]]:
    req_body = _as_dict(operation.get("requestBody"))
    if not req_body:
        return None, []
    content = _as_dict(req_body.get("content"))

    if "application/json" in content:
        json_media = _as_dict(content["application/json"])
        if path == "/api/v1/auth/refresh":
            sample: object = {"refresh_token": "{{refresh_token}}"}
        else:
            sample = _sample_from_schema(json_media.get("schema"), components)
        return (
            {
                "mode": "raw",
                "raw": json.dumps(sample, indent=2),
                "options": {"raw": {"language": "json"}},
            },
            [{"key": "Content-Type", "value": "application/json"}],
        )

    if "multipart/form-data" in content:
        form_media = _as_dict(content["multipart/form-data"])
        schema_dict = _as_dict(form_media.get("schema"))
        ref = schema_dict.get("$ref")
        if isinstance(ref, str):
            schema_dict = _resolve_ref(ref, components)
        props = _as_dict(schema_dict.get("properties"))

        formdata: list[dict[str, object]] = []
        for field_name, field_schema_obj in props.items():
            field_schema = _as_dict(field_schema_obj)
            is_file = field_schema.get("format") == "binary" or field_schema.get("contentMediaType")
            if is_file:
                formdata.append({"key": field_name, "type": "file", "src": []})
            else:
                sample_val = _sample_from_schema(field_schema, components)
                formdata.append(
                    {
                        "key": field_name,
                        "value": "" if sample_val is None else str(sample_val),
                        "type": "text",
                    }
                )
        return {"mode": "formdata", "formdata": formdata}, []

    return None, []


def build_postman_collection(
    openapi_spec: dict[str, object] | None = None,
    *,
    base_url: str = "http://localhost:8000",
    include_placeholders: bool = False,
) -> dict[str, object]:
    """Convert an OpenAPI 3.x specification dict into a Postman Collection v2.1.0 dict."""
    spec = openapi_spec if openapi_spec is not None else app.openapi()
    info = _as_dict(spec.get("info"))
    components = _as_dict(spec.get("components"))
    paths = _as_dict(spec.get("paths"))

    folders: dict[str, list[dict[str, object]]] = {}

    for path, path_item_obj in paths.items():
        path_item = _as_dict(path_item_obj)
        shared_params = _as_list(path_item.get("parameters"))

        for method in _HTTP_METHODS:
            if method not in path_item:
                continue
            operation = _as_dict(path_item[method])
            operation_id = str(operation.get("operationId", ""))
            if not include_placeholders and operation_id.startswith("placeholder_"):
                continue

            tags = _as_list(operation.get("tags"))
            folder_name = str(tags[0]) if tags else "General"
            op_params = shared_params + _as_list(operation.get("parameters"))

            request_obj: dict[str, object] = {
                "method": method.upper(),
                "header": [],
                "url": _build_url(path, op_params, components),
                "description": str(operation.get("description", "")),
            }

            # Protected routes omit `auth` so Postman inherits collection Bearer auth.
            # Public routes explicitly disable auth.
            if not operation.get("security"):
                request_obj["auth"] = {"type": "noauth"}

            body, extra_headers = _build_request_body(path, operation, components)
            if extra_headers:
                request_obj["header"] = extra_headers
            if body is not None:
                request_obj["body"] = body

            item: dict[str, object] = {
                "name": str(operation.get("summary") or f"{method.upper()} {path}"),
                "request": request_obj,
                "response": [],
            }
            if path in _TOKEN_SAVE_PATHS:
                item["event"] = [
                    {
                        "listen": "test",
                        "script": {
                            "type": "text/javascript",
                            "exec": list(_POST_RESPONSE_TOKEN_SCRIPT),
                        },
                    }
                ]

            folders.setdefault(folder_name, []).append(item)

    folder_items: list[dict[str, object]] = [
        {"name": folder_name, "item": items} for folder_name, items in folders.items()
    ]

    return {
        "info": {
            "name": "UrgentHelp",
            "description": str(info.get("description", "UrgentHelp Backend API")),
            "schema": _POSTMAN_SCHEMA_V21,
        },
        "auth": {
            "type": "bearer",
            "bearer": [{"key": "token", "value": "{{access_token}}", "type": "string"}],
        },
        "variable": [
            {"key": "base_url", "value": base_url, "type": "string"},
            {"key": "access_token", "value": "", "type": "string"},
            {"key": "refresh_token", "value": "", "type": "string"},
        ],
        "item": folder_items,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export FastAPI OpenAPI routes to a Postman Collection v2.1 JSON file."
    )
    parser.add_argument(
        "--output",
        default="UrgentHelp.postman_collection.json",
        help="Output JSON file path (default: UrgentHelp.postman_collection.json)",
    )
    parser.add_argument(
        "--base-url",
        default="http://localhost:8000",
        help="Default {{base_url}} collection variable value",
    )
    parser.add_argument(
        "--include-placeholders",
        action="store_true",
        help="Include unimplemented placeholder routes from stub modules",
    )
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    collection = build_postman_collection(
        base_url=str(args.base_url),
        include_placeholders=bool(args.include_placeholders),
    )
    out_path = Path(str(args.output))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(collection, indent=2) + "\n", encoding="utf-8")

    folder_list = _as_list(collection.get("item"))
    total_requests = sum(len(_as_list(_as_dict(f).get("item"))) for f in folder_list)
    sys.stdout.write(
        f"Exported {total_requests} requests across {len(folder_list)} folders to {out_path}.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
