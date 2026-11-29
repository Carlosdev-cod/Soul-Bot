"""Tests del módulo preflight (doctor) — no requieren red ni Telegram."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import preflight  # noqa: E402

VALID_CFG = {
    "telegram": {
        "api_id": 1234567,
        "api_hash": "0123456789abcdef0123456789abcdef",
        "phone_number": "+5355555555",
        "session_name": "soul_agent",
    },
    "ai": {
        "base_url": "https://api.example.org/v1",
        "api_key": "sk-real-key-123",
        "chat_model": "gpt-4o-mini",
        "temperature": 0.7,
    },
    "soul": {"soul_md_path": "Soul.md", "initial_min_messages": 30},
    "responder": {"group_reply_mode": "mention", "prob_reply_in_always_mode": 0.35},
    "auth": {"owner_user_id": 42},
}


def _write(tmp_path: Path, cfg: dict) -> Path:
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return p


def _levels(checks):
    return [c.level for c in checks]


def test_placeholder_detection():
    for bad in (None, "", "YOUR_API_HASH_HERE", "REEMPLAZA_CON_TU_API_KEY",
                "sk-YOUR_API_KEY_HERE", "+123****7890", "«redacted:sk-…»"):
        assert preflight.is_placeholder(bad), bad
    for good in ("0123456789abcdef0123456789abcdef", "sk-live-9f8a7b6c"):
        assert not preflight.is_placeholder(good), good


def test_missing_config_is_blocking(tmp_path):
    checks = preflight.run_checks(tmp_path / "config.json", tmp_path)
    fails = [c for c in checks if c.level == preflight.FAIL]
    assert any("config.json no existe" in c.title for c in fails)


def test_invalid_json_is_blocking(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{ nope", encoding="utf-8")
    checks = preflight.run_checks(p, tmp_path)
    assert any("no es JSON válido" in c.title and c.level == preflight.FAIL
               for c in checks)


def test_example_config_fails_on_credentials(tmp_path):
    example = Path(__file__).resolve().parent.parent / "config.example.json"
    cfg = json.loads(example.read_text(encoding="utf-8"))
    checks = preflight.run_checks(_write(tmp_path, cfg), tmp_path)
    titles = " | ".join(c.title for c in checks if c.level == preflight.FAIL)
    assert "api_id" in titles
    assert "api_hash" in titles
    assert "api_key" in titles


def test_valid_config_has_no_blocking_errors(tmp_path):
    checks = preflight.run_checks(_write(tmp_path, VALID_CFG), tmp_path)
    fails = [c for c in checks if c.level == preflight.FAIL]
    assert fails == [], [c.title for c in fails]


def test_short_api_hash_flagged(tmp_path):
    cfg = json.loads(json.dumps(VALID_CFG))
    cfg["telegram"]["api_hash"] = "abc123"
    checks = preflight.run_checks(_write(tmp_path, cfg), tmp_path)
    assert any("api_hash inválido" in c.title and c.level == preflight.FAIL
               for c in checks)


def test_bad_base_url_flagged(tmp_path):
    cfg = json.loads(json.dumps(VALID_CFG))
    cfg["ai"]["base_url"] = "api.openai.com"
    checks = preflight.run_checks(_write(tmp_path, cfg), tmp_path)
    assert any("base_url inválida" in c.title and c.level == preflight.FAIL
               for c in checks)


def test_invalid_reply_mode_flagged(tmp_path):
    cfg = json.loads(json.dumps(VALID_CFG))
    cfg["responder"]["group_reply_mode"] = "sometimes"
    checks = preflight.run_checks(_write(tmp_path, cfg), tmp_path)
    assert any("group_reply_mode" in c.title and c.level == preflight.FAIL
               for c in checks)


def test_creates_runtime_dirs(tmp_path):
    preflight.run_checks(_write(tmp_path, VALID_CFG), tmp_path)
    for name in ("data", "logs", "session"):
        assert (tmp_path / name).is_dir()


def test_report_mentions_error_count(tmp_path):
    report = preflight.format_report(
        preflight.run_checks(tmp_path / "missing.json", tmp_path)
    )
    assert "error(es) bloqueante(s)" in report


def test_scope_telegram_skips_ai_checks(tmp_path):
    cfg = json.loads(json.dumps(VALID_CFG))
    cfg["ai"]["api_key"] = "REEMPLAZA_CON_TU_API_KEY"
    checks = preflight.run_checks(_write(tmp_path, cfg), tmp_path, scope="telegram")
    assert not any("api_key" in c.title for c in checks)
    assert not any(c.level == preflight.FAIL for c in checks)
    # Con el alcance completo sí debe fallar
    full = preflight.run_checks(_write(tmp_path, cfg), tmp_path)
    assert any("api_key" in c.title and c.level == preflight.FAIL for c in full)


def test_init_config_copies_example(tmp_path):
    example = Path(__file__).resolve().parent.parent / "config.example.json"
    (tmp_path / "config.example.json").write_text(
        example.read_text(encoding="utf-8"), encoding="utf-8")
    assert preflight.init_config(tmp_path / "config.json", tmp_path) == 0
    assert (tmp_path / "config.json").exists()
    # No sobrescribe una config existente
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    assert preflight.init_config(tmp_path / "config.json", tmp_path) == 0
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == "{}"
