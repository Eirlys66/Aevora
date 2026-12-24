"""Saved OpenAI-compatible API connection presets (URL + key reuse without exposing secrets)."""
from __future__ import annotations

from app import model_profiles


def test_save_profile_remembers_presets_and_reuses_key_across_switches(client, settings):
    # 1. Save Provider A on assistant_primary
    r_a = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={
            "provider": "openai_compatible",
            "base_url": "https://provider-a.example/v1",
            "model": "model-a1",
            "api_key": "sk-secret-provider-alpha-1234",
        },
    )
    assert r_a.status_code == 200, r_a.text

    # 2. Switch assistant_primary to Provider B
    r_b = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={
            "provider": "openai_compatible",
            "base_url": "https://provider-b.example/v1",
            "model": "model-b1",
            "api_key": "sk-secret-provider-beta-9876",
        },
    )
    assert r_b.status_code == 200, r_b.text

    # 3. GET /model-profiles returns both presets with masked key_hint and NEVER raw api_key
    listed = client.get("/api/daily/model-profiles")
    assert listed.status_code == 200
    body = listed.json()
    presets = body["presets"]
    assert len(presets) == 2
    assert "sk-secret-provider-alpha-1234" not in listed.text
    assert "sk-secret-provider-beta-9876" not in listed.text
    preset_a = next(p for p in presets if p["base_url"] == "https://provider-a.example/v1")
    assert preset_a["key_hint"].startswith("sk-se") and preset_a["key_hint"].endswith("1234")

    # 4. Switch back to Provider A using ONLY preset_id (empty api_key) and verify server restores Provider A's real key
    r_back = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={
            "provider": "openai_compatible",
            "base_url": preset_a["base_url"],
            "model": "model-a2",
            "api_key": "",
            "preset_id": preset_a["id"],
        },
    )
    assert r_back.status_code == 200, r_back.text
    stored = model_profiles.get_chat_profile(settings, "assistant_primary")
    assert stored["base_url"] == "https://provider-a.example/v1"
    assert stored["model"] == "model-a2"
    assert stored["api_key"] == "sk-secret-provider-alpha-1234"

    # 5. Delete preset A and verify unknown preset_id is rejected
    r_del = client.delete(f"/api/daily/model-api-presets/{preset_a['id']}")
    assert r_del.status_code == 200
    assert len(r_del.json()["presets"]) == 1

    r_missing = client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={
            "provider": "openai_compatible",
            "base_url": preset_a["base_url"],
            "model": "model-a2",
            "api_key": "",
            "preset_id": preset_a["id"],
        },
    )
    assert r_missing.status_code == 422
