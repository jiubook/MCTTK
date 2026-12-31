"""test_translation_review.py — 多 provider 评审链的顺序、润色与失败回退测试。"""

import json
import threading

import requests

import mcttk.news.feedback as feedback
import mcttk.news.scraper as scraper
import mcttk.news.translator as translator
from mcttk.news.translator import review_translation, translate_blocks


def _provider(name):
    return {
        "host": f"{name}.fake-host.test",
        "endpoint": "/v1/chat/completions",
        "api_key": "sk-test",
        "model": f"model-{name}",
        "json_schema": True,
        "max_tokens": 100,
        "timeout": 10,
    }


def _cfg(mode="review", main="api1", reviewers=("api2",), rounds=1):
    return {
        "openai_compat": _provider("legacy"),
        "translation": {
            "mode": mode,
            "selected": "api1",
            "main": main,
            "reviewers": list(reviewers),
            "review_rounds": rounds,
        },
        "translation_providers": {
            "api1": _provider("api1"),
            "api2": _provider("api2"),
            "api3": _provider("api3"),
        },
        "prompts": {
            "translate_text_default": "翻译",
            "translate_blocks_system": "sys",
            "translate_title_system": "翻译标题",
            "translate_review_system": "审校提示",
        },
        "concurrency": {
            "translation_workers": 1,
            "batch_max_chars": 10000,
            "batch_max_items": 10,
        },
        "retry": {"translation": {"parse_retries": 2}},
        "glossary": {"verify": False},
    }


def _is_main_call(text, provider):
    """翻译测试里区分主翻译与评审调用。

    正文主翻译现在会显式传主 provider，不能再靠 provider is None 判断；
    同一 provider 兼任评审时，用输入条目结构区分：主翻译条目带 text，
    评审条目带 source_text / translated_text。标题与摘要主翻译仍不传 provider。
    """
    if provider is None:
        return True
    if provider["id"] != "api1":
        return False
    try:
        items = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return True
    return bool(items) and "text" in items[0]


def _blocks(texts):
    return [
        {"id": f"b{i + 1:04d}", "type": "p", "source_text": text}
        for i, text in enumerate(texts)
    ]


def _batch_response(items, text_for):
    return json.dumps(
        {"translations": [
            {"id": item["id"], "translated_text": text_for(item)}
            for item in items
        ]},
        ensure_ascii=False,
    )


class TestBodyReviewChain:
    def test_executes_reviewers_in_configured_rounds_order(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            if _is_main_call(text, provider):
                calls.append(("main", len(items)))
                return _batch_response(items, lambda item: "主译")
            calls.append((provider["id"], len(items)))
            return _batch_response(
                items, lambda item: f"{provider['id']}润色{item['translated_text']}",
            )

        monkeypatch.setattr(translator, "translate_text", fake_translate)
        cfg = _cfg(rounds=2, reviewers=("api2", "api3"))

        blocks = translate_blocks(_blocks(["Hello", "World"]), config=cfg, glossary={})

        assert calls == [
            ("main", 2),
            ("api2", 2),
            ("api3", 2),
            ("api2", 2),
            ("api3", 2),
        ]
        assert blocks[0]["translated_text"] == "api3润色api2润色api3润色api2润色主译"
        assert blocks[1]["translated_text"] == blocks[0]["translated_text"]

    def test_single_reviewer_runs_each_round(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            if _is_main_call(text, provider):
                return _batch_response(items, lambda item: "主译")
            calls.append(provider["id"])
            return _batch_response(items, lambda item: f"{item['translated_text']}+")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        translate_blocks(
            _blocks(["Hello"]), config=_cfg(reviewers=("api2",), rounds=3), glossary={},
        )

        assert calls == ["api2", "api2", "api2"]

    def test_same_provider_can_translate_and_review(self, monkeypatch):
        providers = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            providers.append("main" if _is_main_call(text, provider) else provider["id"])
            if _is_main_call(text, provider):
                return _batch_response(items, lambda item: "主译")
            return _batch_response(items, lambda item: "同一个 provider 润色")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["Hello"]),
            config=_cfg(main="api1", reviewers=("api1",)),
            glossary={},
        )

        assert providers == ["main", "api1"]
        assert blocks[0]["translated_text"] == "同一个 provider 润色"

    def test_review_receives_source_draft_and_selected_glossary(self, monkeypatch):
        captured = {}

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            captured["text"] = text
            captured["system_prompt"] = kwargs["system_prompt"]
            return _batch_response(items, lambda item: "润色后")

        monkeypatch.setattr(translator, "translate_text", fake_translate)
        glossary = {
            "terms": {"Creeper": "苦力怕"},
            "release_names": {},
            "soft": {},
            "soft_strict": {},
            "ambiguous": {},
            "placeholders": {},
        }

        blocks = translate_blocks(
            _blocks(["Creeper explodes"]), config=_cfg(), glossary=glossary,
        )

        assert blocks[0]["translated_text"] == "润色后"
        assert captured["system_prompt"].startswith("审校提示")
        assert "Creeper" in captured["system_prompt"]
        assert "苦力怕" in captured["system_prompt"]
        review_item = json.loads(captured["text"])[0]
        assert review_item["source_text"] == "Creeper explodes"
        assert review_item["translated_text"] == "主译"

    def test_only_mode_never_calls_reviewer(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            calls.append(kwargs["provider"]["id"])
            return _batch_response(items, lambda item: "主译")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(mode="only"), glossary={})

        assert calls == ["api1"]
        assert blocks[0]["translated_text"] == "主译"


class TestReviewFailureFallback:
    def test_empty_reviewer_response_keeps_main_translation(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            calls.append(kwargs["provider"]["id"])
            return ""

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert calls == ["api2"]
        assert blocks[0]["translated_text"] == "主译"

    def test_invalid_review_output_keeps_previous_version(self, monkeypatch, capsys):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            return "这是一段解释性文字，不是译文 JSON"

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert blocks[0]["translated_text"] == "主译"
        assert "保留上一版" in capsys.readouterr().out

    def test_truncated_review_json_does_not_salvage_partial_items(self, monkeypatch):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            return '{"translations": [{"id": "t0000", "translated_text": "残缺候选"}'

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert blocks[0]["translated_text"] == "主译"

    def test_non_string_reviewed_text_does_not_overwrite(self, monkeypatch):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            return json.dumps({
                "translations": [
                    {"id": "t0000", "translated_text": 123},
                ],
            }, ensure_ascii=False)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert blocks[0]["translated_text"] == "主译"

    def test_mismatched_id_alias_does_not_overwrite(self, monkeypatch):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            return json.dumps({
                "translations": [
                    {"id": "t0", "translated_text": "别名不该采用"},
                ],
            }, ensure_ascii=False)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert blocks[0]["translated_text"] == "主译"

    def test_partial_review_updates_only_valid_items(self, monkeypatch):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: f"主译-{item['id']}")
            return json.dumps({
                "translations": [
                    {"id": "t0000", "translated_text": "只润色第一条"},
                ],
            }, ensure_ascii=False)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello", "World"]), config=_cfg(), glossary={})

        assert blocks[0]["translated_text"] == "只润色第一条"
        assert blocks[1]["translated_text"] == "主译-t0001"

    def test_wrong_or_empty_id_does_not_overwrite(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            calls.append(kwargs["provider"]["id"])
            return json.dumps({
                "translations": [
                    {"id": "t9999", "translated_text": "不该采用"},
                    {"id": "t0000", "translated_text": ""},
                ],
            }, ensure_ascii=False)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert calls == ["api2"]
        assert blocks[0]["translated_text"] == "主译"

    def test_review_exception_keeps_previous_version(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            calls.append(kwargs["provider"]["id"])
            raise RuntimeError("review boom")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert calls == ["api2"]
        assert blocks[0]["translated_text"] == "主译"

    def test_no_change_wording_does_not_overwrite_translation(self, monkeypatch):
        original = "这是一段已经翻译正确且流畅的正文译文。"

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: original)
            return _batch_response(items, lambda item: "无需修改")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert blocks[0]["translated_text"] == original

    def test_review_length_collapse_does_not_overwrite_translation(self, monkeypatch):
        original = "这是一段已经翻译正确且流畅的正文译文。"

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: original)
            return _batch_response(items, lambda item: "短稿")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(_blocks(["Hello"]), config=_cfg(), glossary={})

        assert blocks[0]["translated_text"] == original

    def test_whitespace_review_does_not_erase_previous_polish(self, monkeypatch):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            if _is_main_call(text, provider):
                return _batch_response(items, lambda item: "主译")
            if provider["id"] == "api2":
                return _batch_response(items, lambda item: "第一轮润色")
            # 清理后会只剩换行的嵌套 JSON：不能被当成非空译文覆盖上一轮润色
            blank = '{"translations": [{"translated_text": "\\n"}, {"translated_text": " "}]}'
            return json.dumps({
                "translations": [
                    {"id": item["id"], "translated_text": blank}
                    for item in items
                ],
            }, ensure_ascii=False)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["Hello"]), config=_cfg(reviewers=("api2", "api3")), glossary={},
        )

        assert blocks[0]["translated_text"] == "第一轮润色"

    def test_next_reviewer_still_runs_after_previous_failure(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            if _is_main_call(text, provider):
                return _batch_response(items, lambda item: "主译")
            calls.append(provider["id"])
            if provider["id"] == "api2":
                return None
            return _batch_response(items, lambda item: "api3润色")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["Hello"]), config=_cfg(reviewers=("api2", "api3")), glossary={},
        )

        assert calls == ["api2", "api3"]
        assert blocks[0]["translated_text"] == "api3润色"

    def test_review_update_uses_item_id_when_main_has_gaps(self, monkeypatch):
        """主翻译缺中间一条时，评审返回的 idx 不能按压缩后的列表位置落盘。"""

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                ids = {item["id"] for item in items}
                if {"t0000", "t0002"} <= ids:
                    return json.dumps({
                        "translations": [
                            {"id": "t0000", "translated_text": "主译-0"},
                            {"id": "t0002", "translated_text": "主译-2"},
                        ],
                    }, ensure_ascii=False)
                return json.dumps({"translations": []})
            return json.dumps({
                "translations": [
                    {"id": "t0002", "translated_text": "润色-2"},
                ],
            }, ensure_ascii=False)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["a", "b", "c"]), config=_cfg(), glossary={},
        )

        assert blocks[0]["translated_text"] == "主译-0"
        assert blocks[1].get("translated_text") is None
        assert blocks[2]["translated_text"] == "润色-2"

    def test_review_does_not_write_to_neighbouring_item(self, monkeypatch):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                ids = {item["id"] for item in items}
                if {"t0001", "t0002"} <= ids:
                    return json.dumps({
                        "translations": [
                            {"id": "t0001", "translated_text": "主译-1"},
                            {"id": "t0002", "translated_text": "主译-2"},
                        ],
                    }, ensure_ascii=False)
                return json.dumps({"translations": []})
            return json.dumps({
                "translations": [
                    {"id": "t0001", "translated_text": "润色-1"},
                ],
            }, ensure_ascii=False)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["a", "b", "c"]), config=_cfg(), glossary={},
        )

        assert blocks[0].get("translated_text") is None
        assert blocks[1]["translated_text"] == "润色-1"
        assert blocks[2]["translated_text"] == "主译-2"


class TestReviewRoleResolution:
    def test_out_of_range_review_rounds_warns_once_per_body(self, monkeypatch, capsys):
        class FakeResponse:
            def __init__(self, content):
                self.status_code = 200
                self.headers = {}
                self._content = content

            def json(self):
                return {"choices": [{"message": {"content": self._content}}]}

            def raise_for_status(self):
                pass

        def fake_post(url, **kwargs):
            items = json.loads(kwargs["json"]["messages"][1]["content"])
            if "api2.fake-host.test" in url:
                content = _batch_response(items, lambda item: "润色")
            else:
                content = _batch_response(items, lambda item: "主译")
            return FakeResponse(content)

        monkeypatch.setattr(translator.requests, "post", fake_post)
        monkeypatch.setattr(translator.time, "sleep", lambda *_: None)
        cfg = _cfg(rounds=9, reviewers=("api2",))
        cfg["http"] = {"verify_ssl": False, "proxies": {}, "user_agent": "ua", "accept": "*/*"}
        cfg["retry"]["translation"]["max_retries"] = 0
        cfg["concurrency"]["batch_max_items"] = 1

        translate_blocks(_blocks(["a", "b", "c"]), config=cfg, glossary={})

        out = capsys.readouterr().out
        assert out.count("translation.review_rounds") == 1


class TestReviewCircuitBreaker:
    def _cfg(self, batch_items=10):
        cfg = _cfg(rounds=1, reviewers=("api2",))
        cfg["http"] = {"verify_ssl": False, "proxies": {}, "user_agent": "ua", "accept": "*/*"}
        cfg["retry"]["translation"]["max_retries"] = 2
        cfg["concurrency"]["batch_max_items"] = batch_items
        return cfg

    def test_request_failure_disables_reviewer_for_rest_of_run(self, monkeypatch):
        review_requests = []
        main_requests = []

        class FakeResponse:
            def __init__(self, content):
                self.status_code = 200
                self.headers = {}
                self._content = content

            def json(self):
                return {"choices": [{"message": {"content": self._content}}]}

            def raise_for_status(self):
                pass

        def fake_post(url, **kwargs):
            if "api2.fake-host.test" in url:
                review_requests.append(url)
                raise requests.exceptions.ConnectTimeout("评审超时")
            main_requests.append(url)
            items = json.loads(kwargs["json"]["messages"][1]["content"])
            return FakeResponse(_batch_response(items, lambda item: "主译"))

        monkeypatch.setattr(translator.requests, "post", fake_post)
        monkeypatch.setattr(translator.time, "sleep", lambda *_: None)

        blocks = translate_blocks(
            _blocks(["a", "b", "c"]), config=self._cfg(batch_items=1), glossary={},
        )

        assert len(main_requests) == 3
        # max_retries=2 时首批会尝试 3 次，之后本轮直接跳过该评审 provider
        assert len(review_requests) == 3
        assert [block["translated_text"] for block in blocks] == ["主译"] * 3

    def test_invalid_review_json_does_not_open_circuit(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            if _is_main_call(text, kwargs.get("provider")):
                return _batch_response(items, lambda item: "主译")
            calls.append(kwargs["provider"]["id"])
            return "这不是 JSON"

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        translate_blocks(
            _blocks(["a", "b"]), config=self._cfg(batch_items=1), glossary={},
        )

        assert calls == ["api2", "api2"]

    def test_whitespace_only_review_response_opens_circuit(self, monkeypatch):
        review_requests = []
        main_requests = []

        class FakeResponse:
            def __init__(self, content):
                self.status_code = 200
                self.headers = {}
                self._content = content

            def json(self):
                return {"choices": [{"message": {"content": self._content}}]}

            def raise_for_status(self):
                pass

        def fake_post(url, **kwargs):
            if "api2.fake-host.test" in url:
                review_requests.append(url)
                return FakeResponse("   \n  ")
            main_requests.append(url)
            items = json.loads(kwargs["json"]["messages"][1]["content"])
            return FakeResponse(_batch_response(items, lambda item: "主译"))

        monkeypatch.setattr(translator.requests, "post", fake_post)
        monkeypatch.setattr(translator.time, "sleep", lambda *_: None)

        blocks = translate_blocks(
            _blocks(["a", "b", "c"]), config=self._cfg(batch_items=1), glossary={},
        )

        assert len(main_requests) == 3
        # 空白响应是请求级失败：首批一次就熔断，后续批次不再请求评审 provider
        assert len(review_requests) == 1
        assert [block["translated_text"] for block in blocks] == ["主译"] * 3

    def test_concurrent_first_access_shares_one_set(self):
        """并发首次访问必须拿到同一个集合：锁外的 get-or-create 会互相覆盖。"""
        cfg = self._cfg()
        barrier = threading.Barrier(8)
        results = []

        def worker():
            barrier.wait()
            results.append(translator._review_failed_providers(cfg))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(results) == 8
        assert all(r is results[0] for r in results)
        assert cfg[translator._REVIEW_FAILED_KEY] is results[0]


class TestReviewTranslation:
    def test_only_mode_returns_original_without_api_call(self, monkeypatch):
        calls = []

        def fake_translate(*args, **kwargs):
            calls.append(1)
            return "不该调用"

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        assert review_translation("初稿", source_text="Draft", config=_cfg(mode="only")) == "初稿"
        assert calls == []

    def test_returns_polished_text(self, monkeypatch):
        def fake_translate(text, **kwargs):
            items = json.loads(text)
            assert kwargs["provider"]["id"] == "api2"
            return _batch_response(items, lambda item: "润色后的标题")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = review_translation(
            "标题初稿", source_text="Title", label="标题", config=_cfg(),
        )

        assert out == "润色后的标题"

    def test_review_failure_keeps_draft(self, monkeypatch):
        calls = []

        def fake_translate(*args, **kwargs):
            calls.append(kwargs["provider"]["id"])
            return None

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = review_translation(
            "标题初稿", source_text="Title", label="标题", config=_cfg(),
        )

        assert calls == ["api2"]
        assert out == "标题初稿"

    def test_missing_review_prompt_skips_polish(self, monkeypatch):
        calls = []

        def fake_translate(*args, **kwargs):
            calls.append(1)
            return "不该写回"

        monkeypatch.setattr(translator, "translate_text", fake_translate)
        cfg = _cfg()
        cfg["prompts"].pop("translate_review_system")

        assert review_translation("初稿", source_text="Draft", config=cfg) == "初稿"
        assert calls == []

    def test_moderate_shortening_is_accepted_as_polish(self, monkeypatch):
        """把冗长初稿精简近一半是正当润色，不应被长度启发式误杀。"""
        draft = "这" * 60

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            assert kwargs["provider"]["id"] == "api2"
            return _batch_response(items, lambda item: "短" * 25)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = review_translation(draft, source_text="long source", config=_cfg())

        # 25 * 3 >= 60：精简到一半左右仍应被采纳（旧阈值 25 * 2 < 60 会误杀）
        assert out == "短" * 25

    def test_extreme_shortening_is_rejected(self, monkeypatch):
        draft = "这" * 60

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            return _batch_response(items, lambda item: "短" * 15)

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = review_translation(draft, source_text="long source", config=_cfg())

        # 15 * 3 < 60：缩到不足三分之一仍按删内容处理，保留上一版
        assert out == draft


class TestReviewAndGlossaryRepair:
    def _glossary_cfg(self):
        cfg = _cfg()
        cfg["glossary"] = {"verify": True, "verify_max_rounds": 1, "verify_max_items": 20}
        return cfg

    def _glossary(self):
        return {
            "terms": {"Creeper": "苦力怕"},
            "release_names": {},
            "soft": {},
            "soft_strict": {},
            "ambiguous": {},
            "placeholders": {},
        }

    def test_glossary_repair_candidate_is_reviewed_before_apply(self, monkeypatch):
        review_calls = []
        repair_calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            system_prompt = kwargs.get("system_prompt") or ""
            if _is_main_call(text, provider):
                if "漏用了指定译名" in system_prompt:
                    repair_calls.append(1)
                    return _batch_response(items, lambda item: "主译补译 苦力怕")
                return _batch_response(items, lambda item: "主译初稿")
            review_calls.append(provider["id"])
            if len(review_calls) == 1:
                return _batch_response(items, lambda item: "评审初稿")
            return _batch_response(items, lambda item: "评审补译 苦力怕")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["Creeper appears"]),
            config=self._glossary_cfg(),
            glossary=self._glossary(),
        )

        assert repair_calls == [1]
        assert review_calls == ["api2", "api2"]
        assert blocks[0]["translated_text"] == "评审补译 苦力怕"

    def test_failed_review_discards_unreviewed_repair_candidate(self, monkeypatch):
        review_calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            system_prompt = kwargs.get("system_prompt") or ""
            if _is_main_call(text, provider):
                if "漏用了指定译名" in system_prompt:
                    return _batch_response(items, lambda item: "主译补译 苦力怕")
                return _batch_response(items, lambda item: "主译初稿")
            review_calls.append(provider["id"])
            if len(review_calls) == 1:
                return _batch_response(items, lambda item: "评审初稿")
            return None

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["Creeper appears"]),
            config=self._glossary_cfg(),
            glossary=self._glossary(),
        )

        assert review_calls == ["api2", "api2"]
        assert blocks[0]["translated_text"] == "评审初稿"

    def test_unreviewed_repair_candidate_is_kept_when_review_unavailable(self, monkeypatch):
        review_calls = []

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            system_prompt = kwargs.get("system_prompt") or ""
            if _is_main_call(text, provider):
                if "漏用了指定译名" in system_prompt:
                    return _batch_response(items, lambda item: "主译补译 苦力怕")
                return _batch_response(items, lambda item: "主译初稿")
            review_calls.append(provider["id"])
            if len(review_calls) == 1:
                # 主翻译评审返回了有效 JSON 但没有条目，视为这条从未评审成功
                return json.dumps({"translations": []})
            return None

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["Creeper appears"]),
            config=self._glossary_cfg(),
            glossary=self._glossary(),
        )

        assert review_calls == ["api2", "api2"]
        assert blocks[0]["translated_text"] == "主译补译 苦力怕"

    def test_reviewed_repair_dropping_term_falls_back_to_candidate(self, monkeypatch):
        """评审把补译改到丢掉必用术语时，回退本轮合规候选而不是空手而归。"""

        def fake_translate(text, **kwargs):
            items = json.loads(text)
            provider = kwargs.get("provider")
            system_prompt = kwargs.get("system_prompt") or ""
            if _is_main_call(text, provider):
                if "漏用了指定译名" in system_prompt:
                    return _batch_response(items, lambda item: "主译补译 苦力怕")
                return _batch_response(items, lambda item: "主译初稿")
            return _batch_response(items, lambda item: "评审改写无术语")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        blocks = translate_blocks(
            _blocks(["Creeper appears"]),
            config=self._glossary_cfg(),
            glossary=self._glossary(),
        )

        # 修复前：评审版被采纳 → 下游术语复检拒绝 → 只能保留旧译文
        assert blocks[0]["translated_text"] == "主译补译 苦力怕"


class TestTitleReviewHook:
    def _capture_review(self, monkeypatch, owner):
        captured = {}

        def fake_review(text, **kwargs):
            captured.update(text=text, **kwargs)
            return "润色标题"

        monkeypatch.setattr(owner, "review_translation", fake_review)
        return captured

    def _fake_blocks(self, blocks, **kwargs):
        for block in blocks:
            block["translated_text"] = "正文译文"

    def test_scraper_reviews_title_before_body(self, monkeypatch):
        order = []
        captured = {}
        article = {
            "title": "Title",
            "release_date": "",
            "header_image_url": "",
            "blocks": [{"type": "p", "source_text": "Hello", "translated_text": "", "meta": {}}],
        }
        monkeypatch.setattr(scraper, "parse_article_page", lambda *a, **k: article)
        monkeypatch.setattr(scraper, "translate_text", lambda *a, **k: "标题初稿")

        def fake_blocks(blocks, **kwargs):
            order.append("body_translate")
            self._fake_blocks(blocks, **kwargs)

        def fake_review(text, **kwargs):
            order.append("title_review")
            captured.update(text=text, **kwargs)
            return "润色标题"

        monkeypatch.setattr(scraper, "translate_blocks", fake_blocks)
        monkeypatch.setattr(scraper, "summarize_translated", lambda *a, **k: "")
        monkeypatch.setattr(scraper, "review_translation", fake_review)

        data = scraper.process_article(
            {"url": "https://example.com/a", "title": "Title"}, config=_cfg(),
        )

        assert order == ["title_review", "body_translate"]
        assert data["translated_title"] == "润色标题"
        assert captured["text"] == "标题初稿"
        assert captured["source_text"] == "Title"
        assert captured["label"] == "标题"

    def test_feedback_reviews_title(self, monkeypatch):
        class FakeScraper:
            def __init__(self, config):
                self.config = config

            def fetch_article_content(self, url):
                return {"title": "Title", "content": "<p>Hello</p>", "posted_date": ""}

        monkeypatch.setattr(feedback, "FeedbackScraper", FakeScraper)
        monkeypatch.setattr(feedback, "translate_text", lambda *a, **k: "标题初稿")
        monkeypatch.setattr(
            feedback,
            "convert_feedback_html_to_blocks",
            lambda *a, **k: [{"type": "p", "source_text": "Hello", "translated_text": "", "meta": {}}],
        )
        monkeypatch.setattr(feedback, "translate_blocks", self._fake_blocks)
        monkeypatch.setattr(feedback, "summarize_translated", lambda *a, **k: "")
        captured = self._capture_review(monkeypatch, feedback)
        config = _cfg()
        config["feedback_site"] = {"base_url": "https://feedback.example"}

        data = feedback.process_feedback_news(
            {"url": "/a", "title": "feedback"}, config,
        )

        assert data["translated_title"] == "润色标题"
        assert captured["text"] == "标题初稿"
        assert captured["source_text"] == "Title"
        assert captured["label"] == "标题"


class TestSummaryReview:
    def _summary_cfg(self, mode="review"):
        cfg = _cfg(mode=mode)
        cfg["prompts"]["summarize_system"] = "写摘要"
        cfg["summary"] = {"enabled": True, "max_chars": 80, "input_max_chars": 100}
        cfg["bilibili"] = {"enabled": True}
        return cfg

    def test_summary_is_reviewed_after_generation(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            provider = kwargs.get("provider")
            if _is_main_call(text, provider):
                calls.append(("main", text))
                return "摘要初稿"
            calls.append((provider["id"], text))
            items = json.loads(text)
            assert items[0]["translated_text"] == "摘要初稿"
            return _batch_response(items, lambda item: "润色后的摘要")

        monkeypatch.setattr(translator, "translate_text", fake_translate)
        cfg = self._summary_cfg()

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": "正文内容"}],
            title="标题",
            config=cfg,
            glossary={},
        )

        assert out == "润色后的摘要"
        assert [name for name, _ in calls] == ["main", "api2"]
        review_item = json.loads(calls[1][1])[0]
        assert review_item["source_text"].endswith("正文内容")
        assert review_item["translated_text"] == "摘要初稿"

    def test_summary_review_failure_keeps_generated_summary(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            if _is_main_call(text, kwargs.get("provider")):
                calls.append("main")
                return "摘要初稿"
            calls.append(kwargs["provider"]["id"])
            return None

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": "正文内容"}],
            config=self._summary_cfg(),
            glossary={},
        )

        assert calls == ["main", "api2"]
        assert out == "摘要初稿"

    def test_summary_review_cleaned_empty_keeps_generated_summary(self, monkeypatch):
        def fake_translate(text, **kwargs):
            if _is_main_call(text, kwargs.get("provider")):
                return "摘要初稿"
            items = json.loads(text)
            return _batch_response(items, lambda item: "摘要：")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": "正文内容"}],
            config=self._summary_cfg(),
            glossary={},
        )

        assert out == "摘要初稿"

    def test_summary_review_mid_chain_wrapper_keeps_previous_polish(self, monkeypatch):
        """第二轮只返回「摘要：」时，不能冲掉第一轮已清洗并采纳的润色。"""
        review_inputs = []

        def fake_translate(text, **kwargs):
            if _is_main_call(text, kwargs.get("provider")):
                return "摘要初稿"
            items = json.loads(text)
            review_inputs.append(items[0]["translated_text"])
            if len(review_inputs) == 1:
                return _batch_response(items, lambda item: "摘要：第一轮润色")
            return _batch_response(items, lambda item: "摘要：")

        monkeypatch.setattr(translator, "translate_text", fake_translate)
        cfg = self._summary_cfg()
        cfg["translation"]["review_rounds"] = 2

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": "正文内容"}],
            config=cfg,
            glossary={},
        )

        assert review_inputs == ["摘要初稿", "第一轮润色"]
        assert out == "第一轮润色"

    def test_disabled_api_summary_skips_review_and_api(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            calls.append(1)
            return "不该调用"

        monkeypatch.setattr(translator, "translate_text", fake_translate)
        cfg = self._summary_cfg()
        cfg["summary"]["enabled"] = False

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": "正文内容"}],
            title="标题",
            config=cfg,
            glossary={},
        )

        assert out == "正文内容"
        assert calls == []

    def test_api_summary_failure_local_fallback_is_reviewed(self, monkeypatch):
        calls = []

        def fake_translate(text, **kwargs):
            provider = kwargs.get("provider")
            if _is_main_call(text, provider):
                calls.append("main")
                return None
            calls.append(provider["id"])
            items = json.loads(text)
            assert items[0]["translated_text"] == "正文内容"
            return _batch_response(items, lambda item: "润色后的摘要")

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": "正文内容"}],
            config=self._summary_cfg(),
            glossary={},
        )

        assert out == "润色后的摘要"
        assert calls == ["main", "api2"]

    def test_only_mode_summary_has_no_review_call(self, monkeypatch):
        providers = []

        def fake_translate(text, **kwargs):
            providers.append(kwargs.get("provider"))
            return "摘要初稿"

        monkeypatch.setattr(translator, "translate_text", fake_translate)

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": "正文内容"}],
            config=self._summary_cfg(mode="only"),
            glossary={},
        )

        assert out == "摘要初稿"
        assert providers == [None]

    def test_only_mode_local_summary_keeps_original_quotes(self, monkeypatch):
        calls = []

        def fake_translate(*args, **kwargs):
            calls.append(1)
            return "不该调用"

        monkeypatch.setattr(translator, "translate_text", fake_translate)
        cfg = self._summary_cfg(mode="only")
        cfg["summary"]["enabled"] = False
        text = "「挖矿愉快」团队带来了新的快照。"

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": text}],
            title="标题",
            config=cfg,
            glossary={},
        )

        assert out == text
        assert calls == []

    def test_only_mode_api_failure_fallback_summary_keeps_original_quotes(self, monkeypatch):
        monkeypatch.setattr(translator, "translate_text", lambda *args, **kwargs: None)
        cfg = self._summary_cfg(mode="only")
        text = "「挖矿愉快」团队带来了新的快照。"

        out = translator.summarize_translated(
            [{"type": "p", "translated_text": text}],
            title="标题",
            config=cfg,
            glossary={},
        )

        assert out == text
