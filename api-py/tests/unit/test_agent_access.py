"""Agent keys and audit redaction: pure functions, no database."""
import os

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:1/x")
os.environ.setdefault("REDIS_URL", "redis://localhost:1")

import pytest

from app.core.agent_access import ALL_SCOPES, generate_key, hash_key, parse_prefix, redact_metadata


def test_generated_keys_parse_and_hash_consistently():
    plaintext, prefix, digest = generate_key()
    assert plaintext.startswith(f"npk_{prefix}_") and len(prefix) == 12
    assert parse_prefix(plaintext) == prefix
    assert digest == hash_key(plaintext) and len(digest) == 64 and plaintext not in digest


def test_keys_are_unique():
    keys = {generate_key()[0] for _ in range(200)}
    prefixes = {parse_prefix(k) for k in keys}
    assert len(keys) == len(prefixes) == 200


@pytest.mark.parametrize("bad", [
    "", "npk_", "npk_abc", "sk_live_123", "npk_0123456789ab", "npk_0123456789ab_",
    "npk_0123456789AB_secret",          # prefix is lowercase hex only
    "npk_0123456789a_secret",           # 11 chars
    "Bearer npk_0123456789ab_secret",
])
def test_malformed_keys_have_no_prefix(bad):
    assert parse_prefix(bad) is None


def test_metadata_values_never_reach_the_audit_log():
    args = {"amount": 500, "method": "UPI", "metadata": {"email": "a@b.c", "phone": "+91 99999"}}
    out = redact_metadata(args)
    assert out == {"amount": 500, "method": "UPI", "metadata": {"_redacted_keys": ["email", "phone"]}}
    assert args["metadata"]["email"] == "a@b.c"            # caller's dict untouched
    assert redact_metadata({"metadata": ["a@b.c"]})["metadata"] == {"_redacted": "list"}
    assert redact_metadata(None) is None and redact_metadata({"amount": 1}) == {"amount": 1}


def test_scope_names_are_stable():
    # MCP tool registration and stored keys depend on these exact strings.
    assert ALL_SCOPES == ("payments:write", "payments:read", "refunds:request", "ledger:read",
                          "routing:read", "routing:propose", "fraud:flag")
