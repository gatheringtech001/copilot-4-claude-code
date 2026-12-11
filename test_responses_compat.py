import importlib
import json
import sqlite3
import sys

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def cp4cc(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["cp4cc.py", "--fast"])
    if "cp4cc" in sys.modules:
        del sys.modules["cp4cc"]
    return importlib.import_module("cp4cc")


def test_responses_to_openai_chat_converts_string_input(cp4cc):
    body = {
        "model": "gpt-5.5",
        "input": "Say OK only",
        "max_output_tokens": 20,
        "stream": False,
    }

    result = cp4cc.responses_to_openai_chat(body, "gpt-5.5")

    assert result == {
        "model": "gpt-5.5",
        "messages": [{"role": "user", "content": "Say OK only"}],
        "max_completion_tokens": 20,
        "stream": False,
    }


def test_openai_chat_to_responses_extracts_output_text(cp4cc):
    response = {
        "id": "chatcmpl_123",
        "model": "gpt-5.5",
        "choices": [
            {"message": {"content": "OK"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }

    result = cp4cc.openai_chat_to_responses(response, "resp_123")

    assert result["id"] == "resp_123"
    assert result["object"] == "response"
    assert result["model"] == "gpt-5.5"
    assert result["status"] == "completed"
    assert result["output_text"] == "OK"
    assert result["output"][0]["content"][0]["text"] == "OK"
    assert result["usage"] == {
        "input_tokens": 3,
        "output_tokens": 1,
        "total_tokens": 4,
    }


def test_forward_body_strips_internal_source_before_upstream(cp4cc):
    body = {
        "model": "claude-sonnet-4.6",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "_source": {"client": "test", "ip": "1.1.1.1"},
    }

    result = cp4cc.upstream_body(body, "claude-sonnet-4.6")

    assert "_source" not in result
    assert result == {
        "model": "claude-sonnet-4.6",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }


def test_forward_body_keeps_original_body_source_for_audit(cp4cc):
    body = {"model": "gpt-5.5", "input": "hi", "_source": {"client": "test"}}

    result = cp4cc.upstream_body(body, "gpt-5.5")

    assert body["_source"] == {"client": "test"}
    assert "_source" not in result


@pytest.mark.parametrize("service_tier", ["fast", "priority"])
def test_forward_body_maps_codex_fast_tier_to_copilot_fast_model(cp4cc, service_tier):
    body = {
        "model": "gpt-5.6-sol",
        "input": "hi",
        "service_tier": service_tier,
    }

    result = cp4cc.upstream_body(body, "gpt-5.6-sol")

    assert result["model"] == "gpt-5.6-sol-fast"
    assert "service_tier" not in result
    assert body["model"] == "gpt-5.6-sol"
    assert body["service_tier"] == service_tier


def test_forward_body_keeps_non_fast_service_tier_for_upstream_validation(cp4cc):
    body = {"model": "gpt-5.6-sol", "input": "hi", "service_tier": "default"}

    result = cp4cc.upstream_body(body, "gpt-5.6-sol")

    assert result["model"] == "gpt-5.6-sol"
    assert result["service_tier"] == "default"


@pytest.mark.parametrize("normalize", ["normalize_chat_completion_request", "upstream_body"])
@pytest.mark.parametrize(("mapped_model", "effort", "expected"), [
    ("gemini-3.8-flash", "minimal", "low"),
    ("gemini-3.8-flash", "low", "low"),
    ("gemini-3.8-flash", "medium", "medium"),
    ("gemini-3.8-flash", "high", "high"),
    ("gpt-5.5", "minimal", "minimal"),
    ("gemini-4-neon", "minimal", "minimal"),
])
@pytest.mark.parametrize("effort_field", ["reasoning_effort", "reasoning"])
def test_forward_normalizes_reasoning_effort_for_mapped_model(
    cp4cc, normalize, mapped_model, effort, expected, effort_field,
):
    value = effort if effort_field == "reasoning_effort" else {"effort": effort, "summary": "auto"}
    body = {"model": "client-alias", effort_field: value}

    result = getattr(cp4cc, normalize)(body, mapped_model)

    assert result["model"] == mapped_model
    if effort_field == "reasoning_effort":
        assert result[effort_field] == expected
        assert body[effort_field] == effort
    else:
        assert result[effort_field] == {"effort": expected, "summary": "auto"}
        assert body[effort_field] == {"effort": effort, "summary": "auto"}


def test_update_usage_from_sse_line_extracts_responses_usage(cp4cc):
    usage = {}
    line = 'data: {"type":"response.completed","response":{"usage":{"input_tokens":12,"output_tokens":3,"total_tokens":15}}}'

    cp4cc.update_usage_from_sse_line(line, usage)

    assert usage == {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}


def test_update_usage_from_sse_line_ignores_invalid_json_without_raising(cp4cc):
    usage = {"input_tokens": 1}

    cp4cc.update_usage_from_sse_line("data: {not-json", usage)

    assert usage == {"input_tokens": 1}


def test_app_exposes_openai_chat_completions_endpoint(cp4cc):
    routes = {
        (route.path, tuple(sorted(route.methods)))
        for route in cp4cc.app.routes
        if hasattr(route, "methods")
    }

    assert ("/v1/chat/completions", ("POST",)) in routes


def test_normalize_chat_completion_request_maps_model_and_strips_internal_fields(cp4cc):
    body = {
        "model": "gpt-5.5",
        "messages": [{"role": "user", "content": "Say OK only"}],
        "max_tokens": 20,
        "stream": False,
        "_source": {"client": "test"},
    }

    result = cp4cc.normalize_chat_completion_request(body, "gpt-5.5")

    assert result == {
        "model": "gpt-5.5",
        "messages": [{"role": "user", "content": "Say OK only"}],
        "max_completion_tokens": 20,
        "stream": False,
    }
    assert body["_source"] == {"client": "test"}


def test_map_model_name_normalizes_current_opus_model_ids(cp4cc, monkeypatch):
    monkeypatch.delenv("CP4CC_DEFAULT_CLAUDE_OPUS_MODEL", raising=False)

    assert cp4cc.map_model_name("claude-opus-4-8") == "claude-opus-4.8"
    assert cp4cc.map_model_name("claude-opus-4-8-20260528") == "claude-opus-4.8"
    # Env not set → 1m/200k tier fall through to CP4CC_DEFAULT_CLAUDE_OPUS_MODEL default (claude-opus-5)
    assert cp4cc.map_model_name("claude-opus-4-8[1m]") == "claude-opus-5"
    assert cp4cc.map_model_name("claude-opus-4.7") == "claude-opus-4.7"
    # New opus-5 / sonnet-5 stay as-is (no hyphen-dot rewrite; no date suffix)
    assert cp4cc.map_model_name("claude-opus-5") == "claude-opus-5"
    assert cp4cc.map_model_name("claude-sonnet-5") == "claude-sonnet-5"
    assert cp4cc.map_model_name("claude-opus-5-20260528") == "claude-opus-5"
    # opus alias with no override → defaults to claude-opus-5
    assert cp4cc.map_model_name("opus") == "claude-opus-5"
    assert cp4cc.map_model_name("claude-opus-latest") == "claude-opus-5"


def test_map_model_name_routes_opus_alias_to_configured_default(cp4cc, monkeypatch):
    monkeypatch.setenv("CP4CC_DEFAULT_CLAUDE_OPUS_MODEL", "claude-opus-4-7")

    assert cp4cc.map_model_name("opus") == "claude-opus-4.7"
    assert cp4cc.map_model_name("claude-opus-latest") == "claude-opus-4.7"


def test_map_model_name_keeps_opus_context_tiers_separate(cp4cc, monkeypatch):
    monkeypatch.setenv("CP4CC_DEFAULT_CLAUDE_OPUS_200K_MODEL", "claude-opus-4-8")
    monkeypatch.setenv("CP4CC_DEFAULT_CLAUDE_OPUS_1M_MODEL", "claude-opus-4-8-1m-internal")

    assert cp4cc.map_model_name("opus-200k") == "claude-opus-4.8"
    assert cp4cc.map_model_name("claude-opus-4-8[200k]") == "claude-opus-4.8"
    assert cp4cc.map_model_name("opus-1m") == "claude-opus-4.8-1m-internal"
    assert cp4cc.map_model_name("claude-opus-4-8[1m]") == "claude-opus-4.8-1m-internal"


def test_unknown_claude_variant_still_uses_messages_api(cp4cc):
    assert cp4cc.use_messages_api_for_model("claude-opus-4.8-1m-internal", None)
    assert not cp4cc.use_messages_api_for_model("gpt-5.5-preview", None)


def test_sanitize_responses_payload_omits_oversized_data_image(cp4cc):
    small_image = "data:image/png;base64," + ("A" * 1024)
    big_image = "data:image/png;base64," + ("A" * (cp4cc.IMAGE_SINGLE_CHAR_LIMIT + 128))
    body = {
        "model": "gpt-5.5",
        "stream": True,
        "input": [
            {
                "type": "function_call_output",
                "call_id": "call_small",
                "output": [{"type": "input_image", "image_url": small_image}],
            },
            {
                "type": "function_call_output",
                "call_id": "call_big",
                "output": [{"type": "input_image", "image_url": big_image}],
            },
        ],
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    assert report["images"] == 2
    assert report["kept"] == 1
    assert report["omitted"] == 1
    assert sanitized["input"][0]["output"][0]["image_url"] == small_image
    replacement = sanitized["input"][1]["output"][0]
    assert replacement["type"] == "input_text"
    assert "cp4cc image attachment omitted" in replacement["text"]
    assert "CP4CC_IMAGE_SINGLE_CHAR_LIMIT" in replacement["text"]
    assert "explicitly inspect" not in replacement["text"]
    assert "Do NOT call view_image" in replacement["text"]


def test_sanitize_responses_payload_dedupes_identical_sha256_and_keeps_latest_copy(cp4cc, monkeypatch):
    monkeypatch.setattr(cp4cc, "IMAGE_MAX_FORWARDED", 2)
    img_a = "data:image/png;base64," + ("A" * 512)
    img_b = "data:image/png;base64," + ("B" * 512)
    body = {
        "model": "gpt-6.2-sol",
        "stream": True,
        "input": [
            {
                "type": "function_call_output",
                "call_id": "call_a_old",
                "output": [{"type": "input_image", "image_url": img_a}],
            },
            {
                "type": "function_call_output",
                "call_id": "call_b",
                "output": [{"type": "input_image", "image_url": img_b}],
            },
            {
                "type": "function_call_output",
                "call_id": "call_a_new",
                "output": [{"type": "input_image", "image_url": img_a}],
            },
        ],
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    # Without sha256 dedupe under max_forwarded=2, duplicate img_a would consume both slots or evict img_b
    # if repeated again; with dedupe, newest img_a + img_b are both kept and older img_a is marked duplicate.
    assert report["images"] == 3
    assert report["kept"] == 2
    assert report["omitted"] == 1
    assert report["deduped"] == 1
    assert sanitized["input"][1]["output"][0]["image_url"] == img_b
    assert sanitized["input"][2]["output"][0]["image_url"] == img_a
    dup_placeholder = sanitized["input"][0]["output"][0]
    assert dup_placeholder["type"] == "input_text"
    assert "duplicate image sha256=" in dup_placeholder["text"]
    assert "Do NOT call view_image" in dup_placeholder["text"]
    assert "explicitly inspect" not in dup_placeholder["text"]
    assert "saved=" not in dup_placeholder["text"]


def test_sanitize_responses_payload_window_and_budget_omissions_forbid_re_reading(cp4cc, monkeypatch):
    monkeypatch.setattr(cp4cc, "IMAGE_MAX_FORWARDED", 2)
    monkeypatch.setattr(cp4cc, "IMAGE_TOTAL_CHAR_LIMIT", 1800)
    imgs = [f"data:image/png;base64,{chr(65 + i) * 700}" for i in range(4)]
    body = {
        "model": "gpt-6.2-sol",
        "stream": True,
        "input": [
            {
                "type": "function_call_output",
                "call_id": f"call_{i}",
                "output": [{"type": "input_image", "image_url": img}],
            }
            for i, img in enumerate(imgs)
        ],
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    # Each image is ~722 chars; budget 1800 fits 2 images (~1444 chars), older 2 are omitted.
    assert report["images"] == 4
    assert report["kept"] == 2
    assert report["omitted"] == 2
    for idx in (0, 1):
        omitted_item = sanitized["input"][idx]["output"][0]
        assert omitted_item["type"] == "input_text"
        assert "cp4cc image attachment omitted" in omitted_item["text"]
        assert "Earlier-context image attachment compacted" in omitted_item["text"]
        assert "Do NOT call view_image" in omitted_item["text"]
        assert "explicitly inspect" not in omitted_item["text"]
        assert "saved=" not in omitted_item["text"]
    assert sanitized["input"][2]["output"][0]["image_url"] == imgs[2]
    assert sanitized["input"][3]["output"][0]["image_url"] == imgs[3]


def test_sanitize_responses_payload_handles_oversized_duplicate_cleanly(cp4cc):
    big_image = "data:image/png;base64," + ("Z" * (cp4cc.IMAGE_SINGLE_CHAR_LIMIT + 64))
    body = {
        "model": "gpt-6.2-sol",
        "stream": True,
        "input": [
            {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_image", "image_url": big_image}]},
            {"type": "function_call_output", "call_id": "c2", "output": [{"type": "input_image", "image_url": big_image}]},
        ],
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    assert report["images"] == 2
    assert report["kept"] == 0
    assert report["omitted"] == 2
    assert report["deduped"] == 1
    # Latest occurrence reports single-image oversize; older copy reports duplicate
    assert "CP4CC_IMAGE_SINGLE_CHAR_LIMIT" in sanitized["input"][1]["output"][0]["text"]
    assert "duplicate image sha256=" in sanitized["input"][0]["output"][0]["text"]


def test_sanitize_responses_payload_deprioritizes_reread_images_against_ping_pong_eviction(cp4cc, monkeypatch):
    monkeypatch.setattr(cp4cc, "IMAGE_MAX_FORWARDED", 2)
    img_1 = "data:image/png;base64," + ("1" * 400)
    img_2 = "data:image/png;base64," + ("2" * 400)
    img_3 = "data:image/png;base64," + ("3" * 400)
    # Turn 1 had img_1, img_2, img_3 (so img_1 was omitted outside window=2);
    # Turn 2 model mistakenly re-reads img_1: fresh images (img_2, img_3) keep priority
    # over repeated img_1 so re-reading img_1 CANNOT evict img_2 or img_3 into a ping-pong loop.
    body = {
        "model": "gpt-6.2-sol",
        "stream": True,
        "input": [
            {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_image", "image_url": img_1}]},
            {"type": "function_call_output", "call_id": "c2", "output": [{"type": "input_image", "image_url": img_2}]},
            {"type": "function_call_output", "call_id": "c3", "output": [{"type": "input_image", "image_url": img_3}]},
            {"type": "function_call_output", "call_id": "c1_retry", "output": [{"type": "input_image", "image_url": img_1}]},
        ],
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    assert report["images"] == 4
    assert report["kept"] == 2
    assert report["omitted"] == 2
    assert report["deduped"] == 1
    assert sanitized["input"][1]["output"][0]["image_url"] == img_2
    assert sanitized["input"][2]["output"][0]["image_url"] == img_3
    retry_placeholder = sanitized["input"][3]["output"][0]["text"]
    assert "ALREADY submitted earlier" in retry_placeholder
    assert "Do NOT call view_image" in retry_placeholder


def test_synthetic_responses_error_events_fail_the_stream(cp4cc):
    events = cp4cc.synthetic_responses_error_events(
        413,
        '{"error":{"message":"failed to parse request"}}',
        "resp_test",
        "gpt-5.5",
        "12345678-1234-1234-1234-123456789abc",
    )

    assert any("event: response.failed" in event for event in events)
    joined = "".join(events)
    assert "response.completed" not in joined
    assert "cp4cc error 413" in joined
    assert "failed to parse request" in joined


def test_is_expired_ide_token_error_matches_only_upstream_token_expiry(cp4cc):
    assert cp4cc.is_expired_ide_token_error(
        401,
        "IDE token expired: unauthorized: token expired",
    )
    assert cp4cc.is_expired_ide_token_error(401, "unauthorized: token expired")
    assert not cp4cc.is_expired_ide_token_error(401, "unauthorized")
    assert not cp4cc.is_expired_ide_token_error(413, "IDE token expired: unauthorized: token expired")


def test_invalidate_api_key_cache_removes_cached_key(cp4cc, monkeypatch, tmp_path):
    api_key_file = tmp_path / "api-key.json"
    api_key_file.write_text('{"token":"old"}')
    monkeypatch.setattr(cp4cc, "API_KEY_FILE", str(api_key_file))

    cp4cc.invalidate_api_key_cache("test")

    assert not api_key_file.exists()
    cp4cc.invalidate_api_key_cache("already gone")


def test_is_upstream_high_demand_error_matches_copilot_capacity_503(cp4cc):
    msg = "Sorry, the upstream model provider is currently experiencing high demand. Please try another model."

    assert cp4cc.is_upstream_high_demand_error(503, msg)
    assert not cp4cc.is_upstream_high_demand_error(503, "Service unavailable")
    assert not cp4cc.is_upstream_high_demand_error(429, msg)


def test_is_retryable_upstream_error_matches_transient_upstream_failures(cp4cc):
    body = """<!DOCTYPE html>
<html>
  <head><title>Unicorn! &middot; GitHub</title></head>
</html>"""

    assert not cp4cc.is_retryable_upstream_error(
        408,
        '{"error":{"message":"Timed out reading request body.","code":"user_request_timeout"}}',
    )
    assert cp4cc.is_retryable_upstream_error(408, '{"error":{"code":"other_timeout"}}')
    assert cp4cc.is_retryable_upstream_error(408, "Request Timeout")
    assert cp4cc.is_retryable_upstream_error(499, "")
    assert cp4cc.is_retryable_upstream_error(502, body)
    assert cp4cc.is_retryable_upstream_error(500, "Internal Server Error")


@pytest.mark.parametrize("stream", [False, True])
def test_responses_does_not_resend_body_after_upstream_read_timeout(cp4cc, monkeypatch, stream):
    error = '{"error":{"code":"user_request_timeout","message":"Timed out reading request body."}}'
    calls = []

    async def upstream(request):
        calls.append(request)
        return httpx.Response(408, text=error)

    monkeypatch.setattr(cp4cc, "select_api_key_info_for_responses_body", lambda _: {"token": "test"})
    monkeypatch.setattr(cp4cc, "get_api_base", lambda _: "https://example.invalid")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(cp4cc.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(upstream), **kw))
    monkeypatch.setattr(cp4cc, "audit_log", lambda *_args, **_kwargs: None)

    with TestClient(cp4cc.app) as client:
        response = client.post("/v1/responses", json={"model": "gpt-6-sol", "input": "hello", "stream": stream})

    assert len(calls) == 1
    assert "user_request_timeout" in response.text


def test_upstream_busy_retry_delay_uses_bounded_exponential_backoff(cp4cc, monkeypatch):
    monkeypatch.setattr(cp4cc, "UPSTREAM_BUSY_BACKOFF_SECONDS", 3.0)

    assert cp4cc.upstream_busy_retry_delay(1) == 3.0
    assert cp4cc.upstream_busy_retry_delay(2) == 6.0
    assert cp4cc.upstream_busy_retry_delay(10) == 30.0



def test_collect_encrypted_content_hashes_recurses(cp4cc):
    body = {
        "input": [
            {"type": "reasoning", "encrypted_content": "cipher-one"},
            {"nested": {"encrypted_content": "cipher-two"}},
        ]
    }

    hashes = cp4cc.collect_encrypted_content_hashes(body)

    assert cp4cc.encrypted_content_hash("cipher-one") in hashes
    assert cp4cc.encrypted_content_hash("cipher-two") in hashes


def test_bound_responses_encrypted_content_reuses_original_api_key(cp4cc, monkeypatch, tmp_path):
    binding_file = tmp_path / "bindings.json"
    monkeypatch.setattr(cp4cc, "RESPONSES_BINDINGS_FILE", str(binding_file))
    old_info = {
        "token": "old-token",
        "expires_at": 9999999999,
        "endpoints": {"api": "https://old.example"},
        "tracking_id": "old-tracking",
    }
    new_info = {
        "token": "new-token",
        "expires_at": 9999999999,
        "endpoints": {"api": "https://new.example"},
        "tracking_id": "new-tracking",
    }
    cipher_hash = cp4cc.encrypted_content_hash("cipher-from-old-account")
    cp4cc.bind_encrypted_content_hashes({cipher_hash}, old_info)
    monkeypatch.setattr(cp4cc, "get_api_key_info", lambda: new_info)

    selected = cp4cc.select_api_key_info_for_responses_body({
        "input": [{"type": "reasoning", "encrypted_content": "cipher-from-old-account"}]
    })

    assert selected["token"] == "old-token"
    assert cp4cc.get_api_base(selected) == "https://old.example"


def test_expired_encrypted_content_binding_falls_back_to_current_key(cp4cc, monkeypatch, tmp_path):
    binding_file = tmp_path / "bindings.json"
    monkeypatch.setattr(cp4cc, "RESPONSES_BINDINGS_FILE", str(binding_file))
    expired_info = {"token": "expired", "expires_at": 1, "endpoints": {"api": "https://old.example"}}
    current_info = {"token": "current", "expires_at": 9999999999, "endpoints": {"api": "https://current.example"}}
    cp4cc.bind_encrypted_content_hashes({cp4cc.encrypted_content_hash("cipher")}, expired_info)
    monkeypatch.setattr(cp4cc, "get_api_key_info", lambda: current_info)

    selected = cp4cc.select_api_key_info_for_responses_body({
        "input": [{"type": "reasoning", "encrypted_content": "cipher"}]
    })

    assert selected["token"] == "current"


def test_legacy_json_bindings_migrate_only_active_entries(cp4cc, monkeypatch, tmp_path):
    binding_file = tmp_path / "bindings.json"
    monkeypatch.setattr(cp4cc, "RESPONSES_BINDINGS_FILE", str(binding_file))
    active_info = {
        "token": "active",
        "expires_at": 9999999999,
        "endpoints": {"api": "https://active.example"},
    }
    expired_info = {
        "token": "expired",
        "expires_at": 1,
        "endpoints": {"api": "https://expired.example"},
    }
    active_hash = cp4cc.encrypted_content_hash("active-cipher")
    expired_hash = cp4cc.encrypted_content_hash("expired-cipher")
    binding_file.write_text(json.dumps({
        active_hash: {"api_key_info": active_info, "updated_at": "2026-01-01T00:00:00+00:00"},
        expired_hash: {"api_key_info": expired_info, "updated_at": "2026-01-01T00:00:00+00:00"},
    }))
    current_info = {
        "token": "current",
        "expires_at": 9999999999,
        "endpoints": {"api": "https://current.example"},
    }
    monkeypatch.setattr(cp4cc, "get_api_key_info", lambda: current_info)

    selected = cp4cc.select_api_key_info_for_responses_body({
        "input": [{"type": "reasoning", "encrypted_content": "active-cipher"}]
    })

    assert selected["token"] == "active"
    with sqlite3.connect(cp4cc._responses_bindings_db_file()) as conn:
        rows = conn.execute(
            "SELECT digest FROM responses_bindings ORDER BY digest"
        ).fetchall()
    assert rows == [(active_hash,)]


def test_update_encrypted_hashes_from_sse_line_extracts_nested_response_output(cp4cc):
    hashes = set()
    line = 'data: {"type":"response.completed","response":{"output":[{"type":"reasoning","encrypted_content":"cipher-out"}]}}'

    cp4cc.update_encrypted_hashes_from_sse_line(line, hashes)

    assert cp4cc.encrypted_content_hash("cipher-out") in hashes


def test_strip_encrypted_content_removes_only_cipher_fields(cp4cc):
    body = {
        "input": [
            {"type": "reasoning", "encrypted_content": "bad-cipher", "summary": [{"text": "keep"}]},
            {"type": "message", "content": "keep message"},
        ],
        "include": ["reasoning.encrypted_content"],
    }

    stripped = cp4cc.strip_encrypted_content_fields(body)

    assert "encrypted_content" not in str(stripped)
    assert stripped["input"][0]["summary"] == [{"text": "keep"}]
    assert stripped["input"][1]["content"] == "keep message"


def test_invalid_encrypted_content_error_detection(cp4cc):
    body = '{"error":{"message":"The encrypted content abc could not be verified. Reason: Encrypted content could not be decrypted or parsed.","code":"invalid_request_body"}}'

    assert cp4cc.is_invalid_encrypted_content_error(400, body)
    assert not cp4cc.is_invalid_encrypted_content_error(401, body)



def test_sanitize_responses_payload_removes_unsupported_image_generation_tool(cp4cc):
    body = {
        "model": "gpt-5.5",
        "input": "draw a cat",
        "tools": [
            {"type": "image_generation", "quality": "high"},
            {"type": "function", "name": "lookup", "parameters": {"type": "object"}},
        ],
        "tool_choice": {"type": "image_generation"},
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    assert sanitized["tools"] == [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    assert "tool_choice" not in sanitized
    assert report["unsupported_tools_removed"] == 1
    assert report["unsupported_tool_types"] == ["image_generation"]
    assert body["tools"][0]["type"] == "image_generation"


def test_sanitize_responses_payload_normalizes_function_tool_schema_root(cp4cc):
    view_schema = {
        "type": "object",
        "properties": {"mode": {"type": "string", "const": "view"}},
        "required": ["mode"],
        "additionalProperties": False,
    }
    create_schema = {
        "type": "object",
        "properties": {"mode": {"type": "string", "const": "create"}},
        "required": ["mode"],
        "additionalProperties": False,
    }
    update_schema = {
        "type": "object",
        "properties": {"mode": {"type": "string", "const": "update"}},
        "required": ["mode"],
        "additionalProperties": False,
    }
    automation_schema = {
        "oneOf": [
            view_schema,
            {"oneOf": [create_schema, update_schema]},
        ],
        "$defs": {"id": {"type": "string", "minLength": 1}},
    }
    body = {
        "model": "gpt-5.5",
        "input": "check automations",
        "tools": [
            {
                "type": "function",
                "name": "automation_update",
                "parameters": automation_schema,
            }
        ],
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    params = sanitized["tools"][0]["parameters"]
    assert params["type"] == "object"
    assert params["oneOf"] == automation_schema["oneOf"]
    assert params["$defs"] == automation_schema["$defs"]
    assert report["tool_schemas_normalized"] == 1
    assert "type" not in body["tools"][0]["parameters"]


def test_sanitize_responses_payload_normalizes_string_none_function_tool_schema_root(cp4cc):
    view_schema = {
        "type": "object",
        "properties": {"mode": {"type": "string", "const": "view"}},
        "required": ["mode"],
        "additionalProperties": False,
    }
    update_schema = {
        "type": "object",
        "properties": {"mode": {"type": "string", "const": "update"}},
        "required": ["mode"],
        "additionalProperties": False,
    }
    automation_schema = {
        "type": "None",
        "oneOf": [view_schema, update_schema],
        "$defs": {"id": {"type": "string", "minLength": 1}},
    }
    body = {
        "model": "gpt-5.5",
        "input": "check automations",
        "tools": [
            {
                "type": "function",
                "name": "automation_update",
                "parameters": automation_schema,
            }
        ],
    }

    sanitized, report = cp4cc.sanitize_responses_payload(body)

    params = sanitized["tools"][0]["parameters"]
    assert params["type"] == "object"
    assert params["oneOf"] == automation_schema["oneOf"]
    assert params["$defs"] == automation_schema["$defs"]
    assert report["tool_schemas_normalized"] == 1
    assert body["tools"][0]["parameters"]["type"] == "None"


def test_model_catalog_merges_profiles_and_keeps_good_snapshot_on_partial_failure(cp4cc, monkeypatch):
    monkeypatch.setattr(cp4cc, "get_api_key", lambda: "test")
    monkeypatch.setattr(cp4cc, "get_api_base", lambda: "https://example.test")
    profiles = []
    secondary_fails = False

    def upstream(url, *, headers, timeout):
        assert url == "https://example.test/models"
        secondary = headers["user-agent"] == "cp4cc"
        profiles.append(secondary)
        if secondary and secondary_fails:
            return httpx.Response(503, request=httpx.Request("GET", url))
        rows = (
            [{"id": "gpt-6.2-sol", "name": "Duplicate"},
             {"id": "gemini-4-argon", "supported_endpoints": ["/chat/completions"]}]
            if secondary else
            [{"id": "gpt-6.2-sol", "name": "Sol", "supported_endpoints": ["/responses"]},
             {"id": "gpt-6.2-astra", "supported_endpoints": ["/responses"]}]
        )
        return httpx.Response(200, json={"data": rows}, request=httpx.Request("GET", url))

    monkeypatch.setattr(cp4cc.httpx, "get", upstream)
    client = TestClient(cp4cc.app)
    models = client.get("/v1/models").json()["data"]
    assert [row["id"] for row in models] == ["gpt-6.2-sol", "gpt-6.2-astra", "gemini-4-argon"]
    assert models[0]["display_name"] == "Sol"
    assert cp4cc.get_model_info("gpt-6.2-sol")["supported_endpoints"] == ["/responses"]
    assert profiles == [False, True]
    secondary_fails = True
    assert client.get("/v1/models/refresh").json()["models"] == [row["id"] for row in models]
    assert profiles == [False, True, False, True]


@pytest.mark.parametrize(("model", "expected_ua"), [
    ("gemini-4-argon", "cp4cc"), ("gpt-6.2-sol", "vscode_codex"),
])
@pytest.mark.parametrize("stream", [False, True])
def test_chat_uses_model_profile_on_initial_request_and_token_refresh(cp4cc, monkeypatch, model, expected_ua, stream):
    monkeypatch.setattr(cp4cc, "get_api_key", lambda: "test")
    monkeypatch.setattr(cp4cc, "get_api_base", lambda: "https://example.test")
    monkeypatch.setattr(cp4cc, "invalidate_api_key_cache", lambda _: None)
    monkeypatch.setattr(cp4cc, "audit_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(cp4cc, "get_model_info", lambda model_id: (
        {"id": model_id, "_cp4cc_chat_profile": "standard"} if model_id.startswith("gemini-") else None
    ))
    monkeypatch.setattr(cp4cc, "is_expired_ide_token_error", lambda status, _: status == 401)
    original_client = httpx.AsyncClient
    requests = []

    def upstream(req):
        assert req.url.path == "/chat/completions"
        assert json.loads(req.content)["model"] == model
        requests.append(req.headers["user-agent"])
        if len(requests) == 1:
            return httpx.Response(401, json={"error": "expired"})
        if stream:
            return httpx.Response(200, text='data: [DONE]\n\n')
        return httpx.Response(200, json={"model": model, "choices": []})

    monkeypatch.setattr(cp4cc.httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(upstream), **kwargs,
    ))
    response = TestClient(cp4cc.app).post("/v1/chat/completions", json={
        "model": model, "messages": [{"role": "user", "content": "test"}], "stream": stream,
    })
    assert response.status_code == 200
    assert len(requests) == 2 and all(ua.startswith(expected_ua) for ua in requests)
    if stream:
        assert "data: [DONE]" in response.text
