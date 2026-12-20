import asyncio
import json

import pytest

from vca.mcp_servers import auth

CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"
RO, RW = "a" * 64, "b" * 64
EXPECTED = "3fb1c96c5eb6114445b0228c9a6d9a35a525704a70a5c4a4f56c1259c354bd74"
ENTRIES = [
    {"client_id": "verifier", "server": "fabric-ro", "scopes": ["fabric:read"], "token": RO},
    {"client_id": "change-agent", "server": "fabric-rw", "scopes": ["fabric:write"], "token": RW},
]


def verify(verifier, token):
    return asyncio.run(verifier.verify_token(token))


@pytest.fixture
def verifier(tmp_path):
    path = tmp_path / "mcp_tokens.json"
    path.write_text(json.dumps({"tokens": ENTRIES}))
    return auth.StaticTokenVerifier(auth.load_tokens(path))


def test_a_known_token_carries_its_client_scopes_and_its_own_servers_url(verifier):
    found = verify(verifier, RO)
    assert (found.client_id, found.scopes, found.resource) == (
        "verifier", ["fabric:read"], "http://127.0.0.1:8202/mcp",
    )  # fmt: skip
    assert verify(verifier, RW).resource == "http://127.0.0.1:8201/mcp"


def test_ports_can_move_for_tests_and_the_resource_moves_with_them(tmp_path):
    entries = [auth.TokenEntry(**ENTRIES[0])]
    moved = auth.StaticTokenVerifier(entries, ports={"fabric-ro": 18202})
    assert verify(moved, RO).resource == "http://127.0.0.1:18202/mcp"


@pytest.mark.parametrize("token", ["", "a" * 63, "c" * 64, "a" * 64 + "a", "ä" * 64])
def test_an_unknown_or_empty_token_is_refused(verifier, token):
    assert verify(verifier, token) is None


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "run make secrets first"),
        ("not json", "is not valid JSON"),
        (json.dumps({"tokens": [ENTRIES[0] | {"server": "fabric-xx"}]}), "tokens.0.server"),
        (json.dumps({"tokens": [ENTRIES[0] | {"token": "short-secret-value"}]}), "tokens.0.token"),
        (json.dumps({"tokens": [ENTRIES[0], ENTRIES[0]]}), "the same token twice"),
    ],
)
def test_a_bad_token_file_is_an_error_naming_the_file_and_never_a_token(tmp_path, content, message):
    path = tmp_path / "mcp_tokens.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(auth.AuthError, match=message) as e:
        auth.load_tokens(path)
    assert str(path) in str(e.value)
    assert RO not in str(e.value) and "short-secret-value" not in str(e.value)


def test_auth_settings_bind_the_token_to_this_servers_url_and_scope():
    settings = auth.auth_settings("fabric-rw")
    assert str(settings.issuer_url).rstrip("/") == "http://127.0.0.1:8201"
    assert str(settings.resource_server_url) == "http://127.0.0.1:8201/mcp"
    assert settings.required_scopes == ["fabric:write"]
    assert settings.validate_token_resource is True
    assert str(auth.auth_settings("probe", port=18203).resource_server_url) == (
        "http://127.0.0.1:18203/mcp"
    )


def test_the_approval_token_is_hmac_sha256_of_change_id_and_plan_hash():
    # openssl dgst -sha256 -hmac k3y over "01a29095-...-0447bb1fac41|9f2c"
    assert auth.sign("k3y", CHANGE, "9f2c") == EXPECTED


@pytest.mark.parametrize(
    ("change_id", "plan_hash", "token"),
    [
        (CHANGE, "9f2c", None),
        (CHANGE, "9f2c", ""),
        (CHANGE, "9f2d", EXPECTED),
        ("01a29095-8caf-72c0-8f67-0447bb1fac42", "9f2c", EXPECTED),
        (CHANGE, "9f2c", EXPECTED.upper()),
        (CHANGE, "9f2c", "é"),
    ],
)
def test_a_missing_or_changed_approval_is_refused(change_id, plan_hash, token):
    assert auth.verify("k3y", change_id, plan_hash, token) is False


def test_the_right_approval_passes():
    assert auth.verify("k3y", CHANGE, "9f2c", EXPECTED) is True
