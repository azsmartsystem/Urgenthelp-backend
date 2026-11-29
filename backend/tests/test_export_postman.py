"""Unit tests for the FastAPI -> Postman Collection v2.1 exporter."""

import json
from pathlib import Path

import pytest
from scripts.export_postman import build_postman_collection


def _get_folder(collection: dict[str, object], name: str) -> dict[str, object]:
    items = collection["item"]
    assert isinstance(items, list)
    for folder in items:
        assert isinstance(folder, dict)
        if folder["name"] == name:
            return folder
    raise AssertionError(f"Folder '{name}' not found in collection")


def _find_request(
    folder: dict[str, object],
    *,
    method: str,
    path_suffix: str,
) -> dict[str, object]:
    items = folder["item"]
    assert isinstance(items, list)
    for item in items:
        assert isinstance(item, dict)
        req = item["request"]
        assert isinstance(req, dict)
        url = req["url"]
        assert isinstance(url, dict)
        raw = str(url["raw"])
        if req["method"] == method and raw.endswith(path_suffix):
            return item
    raise AssertionError(f"{method} ...{path_suffix} not found in folder '{folder['name']}'")


def test_build_postman_collection_groups_and_wires_auth() -> None:
    collection = build_postman_collection()

    info = collection["info"]
    assert isinstance(info, dict)
    assert info["name"] == "UrgentHelp"
    assert "v2.1.0" in str(info["schema"])

    auth = collection["auth"]
    assert isinstance(auth, dict)
    assert auth["type"] == "bearer"

    collection_items = collection["item"]
    assert isinstance(collection_items, list)
    folder_names = {str(folder["name"]) for folder in collection_items if isinstance(folder, dict)}
    assert {
        "Auth",
        "Users",
        "Helpers",
        "Bookings",
        "Categories",
        "Admin",
        "Notifications",
    }.issubset(folder_names)

    # Protected endpoints inherit collection Bearer auth (no `auth` key on request or folder)
    users_folder = _get_folder(collection, "Users")
    assert "auth" not in users_folder
    get_me = _find_request(users_folder, method="GET", path_suffix="/api/v1/users/me")
    get_me_req = get_me["request"]
    assert isinstance(get_me_req, dict)
    assert "auth" not in get_me_req

    admin_folder = _get_folder(collection, "Admin")
    admin_users = _find_request(admin_folder, method="GET", path_suffix="/api/v1/admin/users")
    admin_users_req = admin_users["request"]
    assert isinstance(admin_users_req, dict)
    assert "auth" not in admin_users_req

    # Public endpoints explicitly set noauth
    auth_folder = _get_folder(collection, "Auth")
    login_item = _find_request(auth_folder, method="POST", path_suffix="/api/v1/auth/login")
    login_req = login_item["request"]
    assert isinstance(login_req, dict)
    assert login_req["auth"] == {"type": "noauth"}

    # Token-saving Post-response script attached to login and refresh
    assert "event" in login_item
    refresh_item = _find_request(auth_folder, method="POST", path_suffix="/api/v1/auth/refresh")
    assert "event" in refresh_item
    refresh_req = refresh_item["request"]
    assert isinstance(refresh_req, dict)
    refresh_body = refresh_req["body"]
    assert isinstance(refresh_body, dict)
    assert json.loads(str(refresh_body["raw"])) == {"refresh_token": "{{refresh_token}}"}

    # Multipart upload handled for verify-identity
    verify_id = _find_request(
        users_folder, method="POST", path_suffix="/api/v1/users/verify-identity"
    )
    verify_req = verify_id["request"]
    assert isinstance(verify_req, dict)
    verify_body = verify_req["body"]
    assert isinstance(verify_body, dict)
    assert verify_body["mode"] == "formdata"
    formdata = verify_body["formdata"]
    assert isinstance(formdata, list)
    form_keys = {entry["key"]: entry["type"] for entry in formdata if isinstance(entry, dict)}
    assert form_keys["file"] == "file"
    assert form_keys["document_type"] == "text"


def test_export_postman_cli_writes_json_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from scripts.export_postman import main

    output_file = tmp_path / "UrgentHelp.postman_collection.json"
    monkeypatch.setattr(sys, "argv", ["export_postman", "--output", str(output_file)])
    assert main() == 0
    assert output_file.exists()
    parsed = json.loads(output_file.read_text(encoding="utf-8"))
    assert parsed["info"]["name"] == "UrgentHelp"
