"""test_translation_config.py — 多翻译 provider 与 only/review 角色解析测试。"""

import json

import pytest

from mcttk.core.config import (
    DEFAULT_CONFIG,
    TranslationConfigError,
    load_config,
    resolve_translation_providers,
    resolve_translation_roles,
    validate_translation_config,
)


def _provider(name="api1", **overrides):
    provider = {
        "host": f"{name}.fake-host.test",
        "endpoint": "/v1/chat/completions",
        "api_key": "sk-test",
        "model": "test-model",
        "json_schema": True,
        "max_tokens": 100,
        "timeout": 10,
    }
    provider.update(overrides)
    return provider


def _cfg(**translation):
    return {
        "openai_compat": _provider("legacy"),
        "translation": {"mode": "only", **translation},
        "translation_providers": {
            "api1": _provider("api1"),
            "api2": _provider("api2"),
        },
    }


class TestProviders:
    def test_legacy_openai_compat_is_used_when_provider_list_missing(self):
        cfg = {"openai_compat": _provider("legacy")}

        providers = resolve_translation_providers(cfg)

        assert set(providers) == {"openai_compat"}
        assert providers["openai_compat"]["host"] == "legacy.fake-host.test"

    def test_legacy_provider_fills_missing_fields_from_defaults(self):
        providers = resolve_translation_providers({
            "openai_compat": {"host": "legacy.test", "api_key": "k", "model": "m"},
        })

        provider = providers["openai_compat"]
        assert provider["endpoint"] == "/v1/chat/completions"
        assert provider["max_tokens"] == 10000
        assert provider["timeout"] == 120

    def test_new_provider_does_not_inherit_legacy_host_or_key(self):
        cfg = {
            "openai_compat": _provider("legacy"),
            "translation_providers": {"api2": {"host": "api2.test", "model": "m2"}},
        }

        provider = resolve_translation_providers(cfg)["api2"]

        assert provider["host"] == "api2.test"
        assert provider["api_key"] == ""

    def test_provider_map_must_be_object(self):
        with pytest.raises(TranslationConfigError):
            resolve_translation_providers({"translation_providers": ["api1"]})

    def test_provider_entry_must_be_object(self):
        with pytest.raises(TranslationConfigError):
            resolve_translation_providers({"translation_providers": {"api1": "bad"}})

    def test_json_schema_string_false_is_normalized_to_off(self):
        provider = resolve_translation_providers({
            "translation_providers": {"api1": {**_provider("api1"), "json_schema": "false"}},
        })["api1"]

        assert provider["json_schema"] is False

    def test_json_schema_non_bool_is_normalized_to_bool(self):
        provider = resolve_translation_providers({
            "translation_providers": {"api1": {**_provider("api1"), "json_schema": 1}},
        })["api1"]

        assert provider["json_schema"] is True


class TestRoleResolution:
    def test_only_mode_single_provider_is_selected_automatically(self):
        cfg = {"openai_compat": _provider("legacy")}

        roles = resolve_translation_roles(cfg)

        assert roles["mode"] == "only"
        assert roles["main_id"] == "openai_compat"
        assert roles["reviewers"] == []
        assert roles["rounds"] == 1

    def test_only_mode_requires_selected_when_multiple_providers(self):
        with pytest.raises(TranslationConfigError, match="selected"):
            resolve_translation_roles(_cfg())

    def test_only_mode_uses_explicit_provider(self):
        roles = resolve_translation_roles(_cfg(selected="api2"))

        assert roles["main_id"] == "api2"
        assert roles["main"]["host"] == "api2.fake-host.test"
        assert roles["reviewers"] == []

    def test_only_mode_rejects_unknown_provider(self):
        with pytest.raises(TranslationConfigError, match="不存在"):
            resolve_translation_roles(_cfg(selected="api9"))

    def test_review_mode_defaults_reviewer_to_main(self):
        roles = resolve_translation_roles(_cfg(mode="review", main="api1"))

        assert roles["mode"] == "review"
        assert roles["main_id"] == "api1"
        assert roles["reviewer_ids"] == ["api1"]
        assert [p["id"] for p in roles["reviewers"]] == ["api1"]
        assert roles["rounds"] == 1

    def test_review_mode_accepts_same_provider_as_main(self):
        cfg = {
            "openai_compat": _provider("legacy"),
            "translation": {"mode": "review", "main": "api1", "reviewers": ["api1"]},
            "translation_providers": {"api1": _provider("api1")},
        }

        roles = resolve_translation_roles(cfg)

        assert roles["main_id"] == "api1"
        assert roles["reviewer_ids"] == ["api1"]

    def test_review_mode_keeps_reviewer_order_and_rounds(self):
        roles = resolve_translation_roles(_cfg(
            mode="review", main="api1", reviewers=["api2", "api1"], review_rounds=2,
        ))

        assert roles["reviewer_ids"] == ["api2", "api1"]
        assert roles["rounds"] == 2

    def test_review_rounds_is_bounded(self):
        assert resolve_translation_roles(_cfg(
            mode="review", main="api1", review_rounds=99,
        ))["rounds"] == 5
        assert resolve_translation_roles(_cfg(
            mode="review", main="api1", review_rounds=0,
        ))["rounds"] == 1

    @pytest.mark.parametrize("reviewers", ["api2", ["api2", 1], ["api9"], {""}])
    def test_review_mode_rejects_bad_reviewers(self, reviewers):
        with pytest.raises(TranslationConfigError):
            resolve_translation_roles(_cfg(mode="review", main="api1", reviewers=reviewers))

    def test_unknown_mode_is_rejected(self):
        with pytest.raises(TranslationConfigError, match="mode"):
            resolve_translation_roles(_cfg(mode="both"))

    @pytest.mark.parametrize("bad_mode", [False, 0, [], {"mode": "only"}])
    def test_non_string_mode_is_rejected(self, bad_mode):
        """mode 写错类型必须报出来，不能被 or 吞成默认的 only。"""
        with pytest.raises(TranslationConfigError, match="translation.mode"):
            resolve_translation_roles(_cfg(mode=bad_mode))

    def test_missing_mode_falls_back_to_only(self):
        roles = resolve_translation_roles({
            "translation": {"selected": "api1"},
            "translation_providers": {"api1": _provider("api1")},
        })
        assert roles["mode"] == "only"

    def test_legacy_review_mode_uses_legacy_provider_for_both_roles(self):
        cfg = {"openai_compat": _provider("legacy"), "translation": {"mode": "review"}}

        roles = resolve_translation_roles(cfg)

        assert roles["main_id"] == "openai_compat"
        assert roles["reviewer_ids"] == ["openai_compat"]


class TestConfigValidation:
    def test_valid_roles_pass(self):
        roles = validate_translation_config(_cfg(selected="api1"))
        assert roles["main_id"] == "api1"

    def test_missing_effective_provider_key_is_reported(self):
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api1"]["api_key"] = ""

        with pytest.raises(TranslationConfigError, match="api1"):
            validate_translation_config(cfg)

    def test_whitespace_provider_key_is_reported(self):
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api1"]["api_key"] = "   "

        with pytest.raises(TranslationConfigError, match="api_key"):
            validate_translation_config(cfg)

    def test_unused_provider_is_not_validated(self):
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api2"]["api_key"] = ""
        cfg["translation_providers"]["api2"]["api_key_env"] = 123

        roles = validate_translation_config(cfg)

        assert roles["main_id"] == "api1"

    def test_placeholder_host_is_rejected(self):
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api1"]["host"] = "api.example.com"

        with pytest.raises(TranslationConfigError, match="host"):
            validate_translation_config(cfg)

    def test_missing_model_is_reported(self):
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api1"]["model"] = ""

        with pytest.raises(TranslationConfigError, match="model"):
            validate_translation_config(cfg)

    def test_placeholder_model_is_rejected(self):
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api1"]["model"] = "your-model"

        with pytest.raises(TranslationConfigError, match="model"):
            validate_translation_config(cfg)

    def test_non_string_api_key_env_is_reported_as_config_error(self):
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api1"]["api_key_env"] = 123

        with pytest.raises(TranslationConfigError, match="api_key_env"):
            validate_translation_config(cfg)

    @pytest.mark.parametrize("field,bad_value", [
        ("host", ["api1.test"]),
        ("endpoint", {"path": "/v1"}),
        ("api_key", 12345),
        ("model", {"name": "test-model"}),
    ])
    def test_non_string_fields_on_active_provider_are_reported(self, field, bad_value):
        """生效 provider 的文本字段写成数组/对象/数字时，启动必须报字段名。"""
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api1"][field] = bad_value

        with pytest.raises(TranslationConfigError, match=f"{field} 必须是字符串"):
            validate_translation_config(cfg)

    def test_non_string_field_on_unused_provider_does_not_block_startup(self):
        """未选中的 provider 类型写错不阻止启动（与 api_key_env 同一口径）。"""
        cfg = _cfg(selected="api1")
        cfg["translation_providers"]["api2"]["host"] = []

        roles = validate_translation_config(cfg)

        assert roles["main_id"] == "api1"


class TestProviderEnvOverride:
    def test_each_provider_reads_its_own_env_var(self, tmp_path, monkeypatch):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "openai_compat": {"host": "legacy.test", "api_key": "legacy-key", "model": "m"},
            "translation_providers": {
                "api1": {"host": "api1.test", "model": "m1", "api_key_env": "MCTTK_KEY_1"},
                "api2": {"host": "api2.test", "model": "m2", "api_key_env": "MCTTK_KEY_2"},
            },
        }), encoding="utf-8")
        monkeypatch.setenv("MCTTK_KEY_1", "key-one")
        monkeypatch.setenv("MCTTK_KEY_2", "key-two")
        monkeypatch.setenv("OPENAI_API_KEY", "legacy-env-key")

        cfg = load_config(str(path))

        assert cfg["translation_providers"]["api1"]["api_key"] == "key-one"
        assert cfg["translation_providers"]["api2"]["api_key"] == "key-two"
        # 环境变量覆盖只影响显式声明 api_key_env 的 provider
        assert DEFAULT_CONFIG["openai_compat"]["api_key"] == ""

    def test_provider_without_env_var_keeps_config_key(self, tmp_path, monkeypatch):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "translation_providers": {
                "api1": {"host": "api1.test", "model": "m1", "api_key": "config-key"},
            },
        }), encoding="utf-8")
        monkeypatch.setenv("OPENAI_API_KEY", "legacy-env-key")

        cfg = load_config(str(path))

        assert cfg["translation_providers"]["api1"]["api_key"] == "config-key"

    def test_null_openai_compat_does_not_crash_load(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "openai_compat": None,
            "translation_providers": {
                "api1": {"host": "api1.test", "model": "m1", "api_key": "key-one"},
            },
        }), encoding="utf-8")

        cfg = load_config(str(path))

        assert cfg["translation_providers"]["api1"]["api_key"] == "key-one"

    def test_non_string_api_key_env_does_not_crash_load(self, tmp_path, monkeypatch):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "translation_providers": {
                "api1": {"host": "api1.test", "model": "m1", "api_key_env": 123},
            },
        }), encoding="utf-8")
        monkeypatch.setenv("OPENAI_API_KEY", "legacy-env-key")

        cfg = load_config(str(path))

        with pytest.raises(TranslationConfigError, match="api_key_env"):
            validate_translation_config(cfg)
