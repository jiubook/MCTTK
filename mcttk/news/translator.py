"""mcttk/news/translator.py — AI 翻译、批量重试与文章摘要。"""

import contextlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from mcttk.core.config import (
    TranslationConfigError,
    _get_cfg,
    config_int,
    resolve_translation_roles,
)
from mcttk.core.glossary import (
    _get_glossary,
    build_glossary_prompt_for,
    find_missing_terms,
    repair_glossary_misses,
)
from mcttk.core.http import _make_proxies
from mcttk.core.log_setup import (
    elapsed_since,
    log_debug,
    log_error,
    log_info,
    log_warning,
)
from mcttk.core.utils import http_verify


def _clean_translation_value(value) -> str:
    """清理译文中的代码围栏、“译文：”前缀以及意外包裹的 JSON 外壳。

    模型偶尔会把整批结果塞进单个条目，或给译文加上解释性前缀。
    这里统一剥掉这些包装，避免脏数据进入最终输出。
    """
    text = str(value or "").strip()
    text = re.sub(r"^```(?:json|markdown|text|html)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text).strip()
    text = re.sub(r"^(?:以下是翻译后的内容|翻译后的内容|译文)\s*[:：]\s*", "", text).strip()

    # 译文内部若还嵌着 JSON 外壳，尝试取出真正的文本
    for marker in ('[{', '{"translations"', '{"translated_text"'):
        index = text.find(marker)
        if index < 0:
            continue
        try:
            parsed = json.JSONDecoder().raw_decode(text[index:])[0]
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            parsed = parsed.get("translations") or parsed.get("translated_text")
        if isinstance(parsed, list):
            values = []
            for item in parsed:
                if isinstance(item, dict):
                    item_text = item.get("translated_text") or item.get("text")
                    if item_text:
                        values.append(str(item_text).strip())
            if values:
                return "\n".join(values)
        if isinstance(parsed, str):
            return parsed.strip()
    return text


def _parse_json_response(text):
    """尽力把模型返回解析为 JSON，容忍 ```json 围栏；失败返回 None。"""
    if not text:
        return None
    with contextlib.suppress(json.JSONDecodeError):
        return json.loads(text)
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned)
    with contextlib.suppress(json.JSONDecodeError):
        return json.loads(cleaned)
    return None


def _extract_translation_items(parsed_result):
    """从模型返回中取出条目列表，兼容 {"translations": [...]} 与裸数组两种结构。"""
    if isinstance(parsed_result, dict):
        for key in ("translations", "results", "items"):
            value = parsed_result.get(key)
            if isinstance(value, list):
                return value
        # 单条目对象： {"id": ..., "translated_text": ...}
        if "id" in parsed_result:
            return [parsed_result]
        return []
    if isinstance(parsed_result, list):
        return parsed_result
    return []


def _iter_json_objects(raw: str):
    """扫描文本里"括号闭合完整"的 JSON 对象，用于从截断的返回里抢救数据

    用栈记录每个 `{` 的位置，遇到 `}` 就吐出对应的完整片段；被截断的外层对象
    不会闭合，自然就不会被吐出。
    """
    stack = []
    in_string = False
    escaped = False
    for index, char in enumerate(raw):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            stack.append(index)
        elif char == "}" and stack:
            start = stack.pop()
            yield raw[start:index + 1]


def _salvage_translation_items(raw: str) -> list[dict]:
    """从被截断/损坏的返回里抢救出完整条目

    典型场景：模型输出撞上 max_tokens 或连接中断，返回的 JSON 尾部被切掉。
    整体 json.loads 必然失败，但前面若干个 {"id": ..., "translated_text": ...}
    是完整的，捞出来就能少重发半个批次。
    """
    if not raw or "{" not in raw:
        return []
    salvaged = []
    for chunk in _iter_json_objects(raw):
        if '"id"' not in chunk:
            continue
        with contextlib.suppress(json.JSONDecodeError):
            obj = json.loads(chunk)
            if isinstance(obj, dict) and "id" in obj:
                salvaged.append(obj)
    return salvaged


# 记录服务端拒绝过的 response_format（host, endpoint, model, 类型），
# 避免同一个端点上的模型在本次运行里每次调用都白白撞一次 400；
# 不同端点可能能力不同，必须按实际请求目标隔离判断。
_REJECTED_RESPONSE_FORMATS = set()


def _rejected_format_key(provider, format_type):
    """结构化输出降级判定按请求目标隔离：同一 host+model 的不同 endpoint 互不影响。"""
    return (
        str(provider.get("host", "")),
        str(provider.get("endpoint", "")),
        str(provider.get("model", "")),
        format_type,
    )


def _response_format_candidates(provider, response_schema):
    """按服务端能力从强到弱排列本次请求可用的 response_format。

    不同 OpenAI 兼容服务端的结构化输出能力不同：有的支持完整的 json_schema，
    DeepSeek 只支持 {"type": "json_object"}，还有的服务端两者都不支持。
    候选末尾的 None 表示完全不传 response_format，退回用提示词约束 JSON。
    """
    if not response_schema or not provider.get("json_schema", True):
        return [None]

    candidates = [
        {
            "type": "json_schema",
            "json_schema": {
                "name": "translation_result",
                "strict": True,
                "schema": response_schema,
            },
        },
        {"type": "json_object"},
        None,
    ]
    return [
        fmt for fmt in candidates
        if fmt is None or _rejected_format_key(provider, fmt["type"]) not in _REJECTED_RESPONSE_FORMATS
    ]


def _apply_response_format(payload, fmt):
    """写入 response_format；json_object 模式要求提示词里出现 json 字样。"""
    if not fmt:
        payload.pop("response_format", None)
        return
    payload["response_format"] = fmt
    if fmt["type"] == "json_object":
        system_message = payload["messages"][0]
        if "json" not in str(system_message.get("content", "")).lower():
            # 部分服务端（如 DeepSeek）要求提示词显式提到 JSON 才允许 json_object
            system_message["content"] = (
                f"{system_message.get('content', '')}\n"
                "请只输出 JSON 对象，不要输出其他内容。"
            )


def _read_body(response):
    """尽力读取响应体；zstd 等 requests 不支持的编码会抛错，此时返回 None。"""
    try:
        body = response.text
    except Exception:
        return None
    return body if isinstance(body, str) else None


def _short_error(response, limit=300):
    """截取响应体，便于定位 400/5xx 的具体原因。"""
    if response is None:
        return "<无响应>"
    body = _read_body(response)
    if body is None:
        encoding = ""
        with contextlib.suppress(Exception):
            encoding = response.headers.get("content-encoding", "")
        return f"<无法解码响应体，content-encoding={encoding or '未知'}>"
    body = body.strip().replace("\n", " ")
    return body[:limit] if body else "<空响应体>"


def _is_response_format_rejected(response):
    """判断 400 是否是"服务端不支持该 response_format"引起的。"""
    if response.status_code != 400:
        return False
    body = _read_body(response)
    if body is None:
        # 连响应体都解不出来时无法判断原因，直接降级：
        # 换成更保守的输出格式不影响结果正确性
        return True
    body = body.lower()
    return "response_format" in body or "json_schema" in body or "json schema" in body


def _call_provider(provider, cfg, text, system_prompt, response_schema=None):
    """用指定 provider 发起一次翻译请求（内部含重试与结构化输出降级）。"""
    provider_id = provider.get("id") or "openai_compat"
    host = provider["host"]
    endpoint = provider["endpoint"]
    api_key = provider["api_key"]
    model = provider["model"]
    max_tokens = config_int(
        provider.get("max_tokens", 10000), 10000,
        name=f"{provider_id}.max_tokens", minimum=1,
    )
    timeout = config_int(
        provider.get("timeout", 120), 120,
        name=f"{provider_id}.timeout", minimum=1,
    )
    # 翻译请求带着 bearer API key，这里的 verify 必须是 ca_bundle/verify_ssl 的统一判定，
    # 否则配了 ca_bundle 的 TLS 解密环境会在这一步直接证书报错
    verify = http_verify(cfg["http"])
    max_retries = config_int(
        cfg.get("retry", {}).get("translation", {}).get("max_retries", 3), 3,
        name="retry.translation.max_retries", minimum=0,
    )
    proxies = _make_proxies(cfg)

    if not api_key or "********" in api_key:
        log_error("[翻译] 错误: provider %s 未配置 API Key", provider_id)
        return None
    if not host or "example" in host:
        log_error("[翻译] 错误: provider %s 未配置 API Host", provider_id)
        return None
    if not model or "your-" in model:
        log_error("[翻译] 错误: provider %s 未配置 Model", provider_id)
        return None

    api_url = f"https://{host}{endpoint}"
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    # 结构化输出：仅在调用方提供 schema 且配置开启时使用。
    # 服务端不支持当前方式时按候选列表降级，见 _response_format_candidates。
    format_candidates = _response_format_candidates(provider, response_schema)
    format_index = 0

    retry_count = 0
    while format_index < len(format_candidates) and retry_count <= max_retries:
        current_format = format_candidates[format_index]
        # 每轮重建 payload：上一轮的 response_format 与提示词补充不能残留
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text}
            ],
            "max_tokens": max_tokens
        }
        _apply_response_format(payload, current_format)

        try:
            if retry_count > 0:
                log_warning(f"[翻译] 第 {retry_count} 次重试（共 {max_retries} 次）...")
            log_debug("[翻译] 请求: provider=%s model=%s host=%s 输入 %d 字符 提示词 %d 字符",
                      provider_id, model, host, len(text), len(system_prompt))
            call_started = time.monotonic()
            response = requests.post(
                api_url, json=payload, headers=headers,
                timeout=timeout, verify=verify, proxies=proxies
            )
            # 服务端不支持该结构化输出方式时立即降级，不占用重试次数
            if current_format and _is_response_format_rejected(response):
                _REJECTED_RESPONSE_FORMATS.add(_rejected_format_key(provider, current_format["type"]))
                log_warning("[翻译] 服务端不支持 response_format=%s，降级重试: %s",
                            current_format['type'], _short_error(response))
                format_index += 1
                continue
            response.raise_for_status()
            result = response.json()
            choice = result["choices"][0]
            content = choice["message"]["content"]
            usage = result.get("usage") or {}
            log_info("[翻译] API 调用完成(%s): 输入 %d 字符 → 输出 %d 字符，用时 %s，tokens %s→%s",
                     provider_id, len(text), len(content or ""), elapsed_since(call_started),
                     usage.get("prompt_tokens", "-"), usage.get("completion_tokens", "-"))
            if choice.get("finish_reason") == "length":
                # 输出被 max_tokens 截断：调用方会靠拆分重试补救，这里只做提示
                log_warning(f"[翻译] 警告: 输出被 max_tokens={max_tokens} 截断（finish_reason=length）")
            return content
        except requests.exceptions.Timeout:
            log_warning("[翻译] 请求超时（%s 秒，用时 %s）", timeout, elapsed_since(call_started))
        except requests.exceptions.ConnectionError as e:
            log_error("[翻译] 连接失败: %s", e)
        except requests.exceptions.HTTPError as e:
            log_error("[翻译] HTTP 错误: %s | 响应: %s", e, _short_error(getattr(e, 'response', None)))
        except requests.exceptions.RequestException as e:
            # ChunkedEncodingError / ContentDecodingError / TooManyRedirects 等
            # 也属于瞬时请求异常，必须按 max_retries 重试而不是直接冒泡。
            log_error("[翻译] 请求异常: %s", e)
        except (KeyError, IndexError) as e:
            log_error("[翻译] 响应格式错误: %s", e)
            return None
        except json.JSONDecodeError as e:
            log_error("[翻译] JSON 解析失败: %s", e)
            return None

        retry_count += 1
        if retry_count <= max_retries:
            time.sleep(retry_count * 2)

    if format_index >= len(format_candidates):
        log_error("[翻译] 服务端拒绝了所有结构化输出方式（json_schema/json_object/纯提示词），跳过")
    else:
        log_error("[翻译] 已重试 %d 次仍失败，跳过本次翻译（输入 %d 字符）", max_retries, len(text))
    return None


def translate_text(text, system_prompt=None, use_glossary=True, config=None, glossary=None,
                   response_schema=None, provider=None):
    """
    调用 OpenAI 兼容 API 翻译文本（支持自动重试）

    Args:
        text: 待翻译的文本
        system_prompt: 系统提示词（可选）
        use_glossary: 是否使用词汇表动态添加术语对照（默认 True）
        config: 配置字典，None 时使用模块级 CFG
        glossary: 词汇表字典，None 时使用模块级 GLOSSARY
        response_schema: JSON Schema dict，传入且所用 provider 的 json_schema 为真时
            启用结构化输出，强制模型返回符合该 schema 的 JSON
        provider: 已解析的 provider 配置；None 时按 only/review 配置取主翻译 provider
    """
    cfg = config or _get_cfg()
    gls = glossary if glossary is not None else _get_glossary()
    system_prompt = system_prompt or cfg["prompts"]["translate_text_default"]

    # 动态添加相关术语到提示词
    if use_glossary and gls:
        system_prompt = system_prompt + build_glossary_prompt_for(text, gls)

    if provider is None:
        try:
            provider = resolve_translation_roles(cfg)["main"]
        except TranslationConfigError as e:
            log_error("[翻译] 翻译配置错误: %s", e)
            return None
    return _call_provider(provider, cfg, text, system_prompt, response_schema)


def _chunk_items_for_translation(items, max_chars=1000, max_items=10):
    batches = []
    current_batch = []
    current_length = 0
    for item in items:
        item_length = len(json.dumps(item, ensure_ascii=False))
        if current_batch and (len(current_batch) >= max_items or current_length + item_length > max_chars):
            batches.append(current_batch)
            current_batch = []
            current_length = 0
        current_batch.append(item)
        current_length += item_length
    if current_batch:
        batches.append(current_batch)
    return batches


def _parse_batch_translation(translated_result: str, batch: list,
                             allow_line_fallback: bool = True) -> dict:
    """解析一批翻译返回 → {translate_idx: 译文}

    兼容 {"translations": [...]}、裸数组、纯文本按行对齐三种形态。

    Args:
        allow_line_fallback: 是否允许"纯文本按行对齐"回退。拆分重试时必须关掉：
            单条批次里模型的一段解释也会是"1 行 = 1 项"，会被当成译文写进结果。
    """
    batch_translations = {}
    allowed = {
        idx for idx in (_item_translate_idx(item) for item in (batch or [])) if idx >= 0
    }
    seen: set[int] = set()
    rejected: set[str] = set()
    duplicated: set[str] = set()
    # 兼容 {"translations": [...]} 与裸数组两种返回结构
    items = _extract_translation_items(_parse_json_response(translated_result))
    if not items:
        # 整体解析失败时先尝试从截断的 JSON 里抢救完整条目
        salvaged = _salvage_translation_items(translated_result)
        if salvaged:
            log_warning(f"[翻译] 返回不完整，已从残缺 JSON 抢救出 {len(salvaged)}/{len(batch)} 项")
            items = salvaged
    if items:
        for obj in items:
            if not isinstance(obj, dict) or "id" not in obj:
                continue
            tid = str(obj["id"])
            idx = _item_translate_idx(obj)
            if idx < 0 or idx not in allowed:
                rejected.add(tid)
                continue
            # 兼容 API 返回 translated_text 或 text 两种字段名
            value = _clean_translation_value(
                obj.get("translated_text") or obj.get("text") or ""
            )
            if not value:
                continue
            if idx in seen:
                # 同一 id 第二次出现不再覆盖：后到值可能是模型重复输出，
                # 保留先到值至少让结果与「按顺序返回」的预期一致。
                duplicated.add(tid)
                continue
            seen.add(idx)
            batch_translations[idx] = value
    else:
        # 回退：模型完全没按 JSON 返回时，按行与输入顺序对齐。
        # 仅在"行数与条目数完全一致"且"返回内容不含 JSON 片段"时采用，
        # 否则模型的解释性文字会被当成译文写进最终结果。
        lines = [
            line.strip() for line in (translated_result or "").splitlines() if line.strip()
        ]
        looks_like_json = "{" in translated_result or "[" in translated_result
        if allow_line_fallback and not looks_like_json and len(lines) == len(batch):
            for item, line in zip(batch, lines, strict=True):
                tid = str(item["id"])
                if tid.startswith("t"):
                    with contextlib.suppress(ValueError):
                        batch_translations[int(tid[1:])] = _clean_translation_value(line)
        else:
            reason = "含 JSON 片段但无法解析" if looks_like_json else \
                f"行数({len(lines)})与条目数({len(batch)})不符"
            log_info(f"[翻译] 返回非标准 JSON（{reason}），已忽略该批返回")

    # 解析不出任何译文时必须显式告警：否则返回格式一变，整批译文会被静默丢弃
    if batch and not batch_translations:
        log_warning(f"[翻译] 警告: 未能解析出任何译文（期望 {len(batch)} 项），"
              f"返回内容前 200 字符: {translated_result[:200]!r}")
    if rejected:
        log_warning("[翻译] 忽略了不属于当前批次的 id: %s", ", ".join(sorted(rejected)))
    if duplicated:
        log_warning("[翻译] 忽略了重复的 id（保留首次出现的译文）: %s",
                    ", ".join(sorted(duplicated)))
    return batch_translations


def _item_translate_idx(item: dict) -> int:
    """从 {"id": "t0007"} 取出 7；取不到返回 -1"""
    tid = str((item or {}).get("id") or "")
    if tid.startswith("t") and tid[1:].isdigit():
        try:
            return int(tid[1:])
        except ValueError:
            # 少数 Unicode 数字（如 "²"）能通过 isdigit 但不能转 int；按无效 ID 处理，
            # 否则一条坏 ID 会让整批已取到的译文被丢弃
            return -1
    return -1


_BATCH_TRANSLATION_SCHEMA = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "translated_text": {"type": "string"}
                },
                "required": ["id", "translated_text"],
                "additionalProperties": False
            }
        }
    },
    "required": ["translations"],
    "additionalProperties": False
}


def _review_roles(cfg: dict) -> dict | None:
    """review 模式返回解析后的角色；only 模式或配置错误返回 None。"""
    try:
        roles = resolve_translation_roles(cfg)
    except TranslationConfigError as e:
        log_warning("[评审] 翻译配置错误，跳过评审: %s", e)
        return None
    return roles if roles["mode"] == "review" else None


_REVIEW_FAILED_KEY = "_review_failed_providers"
_REVIEW_STATE_LOCK = threading.Lock()


def _review_failed_providers(cfg: dict) -> set[str]:
    """本次运行内已请求失败、需要跳过的评审 provider id。

    状态挂在配置对象上：CLI 一次运行只加载一份配置，各篇文章共享同一个 cfg，
    因此某个评审 provider 在整轮运行里只会在第一次请求失败后停用；测试隔离也靠
    每次传入新的 cfg，不会互相污染。

    读取与创建必须整体在锁内完成：多个批次线程并发首次进入时，锁外的
    get-or-create 会各自建集合互相覆盖，先创建方后续的失败标记会落在
    被 cfg 丢弃的旧集合上，熔断就此失效一轮。
    """
    with _REVIEW_STATE_LOCK:
        failed = cfg.get(_REVIEW_FAILED_KEY)
        if not isinstance(failed, set):
            failed = set()
            cfg[_REVIEW_FAILED_KEY] = failed
        return failed


def _mark_review_provider_failed(cfg: dict, provider_id: str) -> bool:
    """标记评审 provider 本轮不可用；首次标记返回 True，用来只告警一次。"""
    # 先在锁内拿到 cfg 里唯一的集合引用，再持锁写入；两次加锁不嵌套。
    # 集合一经写入 cfg 就不会再被替换，两次持锁之间引用始终有效。
    failed = _review_failed_providers(cfg)
    with _REVIEW_STATE_LOCK:
        if provider_id in failed:
            return False
        failed.add(provider_id)
        return True


def _parse_review_translation(raw: str, review_items: list, label: str,
                              candidate_cleaner=None) -> dict:
    """严格解析评审返回，返回 {原始 id: 润色后译文}。

    与主翻译不同，评审不能沿用"截断抢救"或按数值索引归一 id 的宽容策略：
    评审响应不完整、id 拼写不一致或译文不是字符串时，必须保留上一版，
    否则一次损坏的评审会覆盖已完成的译文。

    candidate_cleaner 用于摘要等有专用清洗规则的场景：每轮候选在采纳前先清洗，
    清洗后为空则丢弃该轮候选，避免「摘要：」这类包装覆盖上一轮有效润色。
    """
    parsed = _parse_json_response(raw)
    if isinstance(parsed, dict):
        entries = parsed.get("translations")
    elif isinstance(parsed, list):
        entries = parsed
    else:
        entries = None
    if not isinstance(entries, list):
        log_warning("[评审] %s 返回不是完整 JSON，保留上一版", label)
        return {}

    allowed_ids = {str(item["id"]) for item in review_items}
    previous_by_id = {
        str(item["id"]): str(item.get("translated_text") or "").strip()
        for item in review_items
    }
    updated = {}
    rejected: set[str] = set()
    duplicated: set[str] = set()
    invalid_values = 0
    unusable_values = 0
    cleaned_empty_values = 0
    for obj in entries:
        if not isinstance(obj, dict):
            continue
        item_id = obj.get("id")
        if not isinstance(item_id, str) or item_id not in allowed_ids:
            rejected.add(str(item_id))
            continue
        value = obj.get("translated_text")
        if not isinstance(value, str):
            invalid_values += 1
            continue
        text = _clean_translation_value(value).strip()
        if candidate_cleaner is not None:
            text = str(candidate_cleaner(text) or "").strip()
            if not text:
                cleaned_empty_values += 1
                continue
        if not text:
            continue
        if _review_candidate_unusable(previous_by_id.get(item_id, ""), text):
            unusable_values += 1
            continue
        if item_id in updated:
            duplicated.add(item_id)
            continue
        updated[item_id] = text
    if rejected:
        log_warning("[评审] %s 忽略了不属于当前批次的 id: %s",
                    label, ", ".join(sorted(rejected)))
    if invalid_values:
        log_warning("[评审] %s 忽略了 %d 个 translated_text 非字符串的条目",
                    label, invalid_values)
    if unusable_values:
        log_warning("[评审] %s 忽略了 %d 条“无需修改”或长度骤减的评审返回，保留上一版",
                    label, unusable_values)
    if cleaned_empty_values:
        log_warning("[评审] %s 忽略了 %d 条清洗后为空的评审返回，保留上一版",
                    label, cleaned_empty_values)
    if duplicated:
        log_warning("[评审] %s 忽略了重复的 id（保留首次出现的译文）: %s",
                    label, ", ".join(sorted(duplicated)))
    return updated


_REVIEW_NO_CHANGE_MARKERS = {
    "无需修改", "无需改动", "无须修改", "无须改动",
    "不需要修改", "不需要改动", "无需润色", "不需要润色", "保持不变",
}


def _review_candidate_unusable(previous: str, candidate: str) -> bool:
    """判断评审返回是否明显不是译文，应保留上一版。

    模型偶尔无视提示词，把“无需修改”这类说明写进 translated_text；长度阈值取
    三分之一而不是一半：评审提示词本就要求消除欧化长句，把冗长初稿精简一半
    是正当润色，只有缩到不足三分之一才更可能是删内容而不是改写。
    """
    compact = candidate.strip(" \t\r\n。.!！")
    if compact in _REVIEW_NO_CHANGE_MARKERS:
        return True
    return len(previous) >= 8 and len(candidate) * 3 < len(previous)


def _review_once(review_items, provider, cfg, gls, label, candidate_cleaner=None):
    """调用一个评审 provider 润色一批条目，返回 {原始 id: 润色后译文}。

    请求级失败（重试耗尽、响应为空或纯空白）返回 None，与"请求成功但返回不可用 JSON"
    的 {} 区分开：前者会让调用方在本轮运行内停用该 provider。
    """
    try:
        system_prompt = str((cfg.get("prompts") or {}).get("translate_review_system") or "").strip()
        if not system_prompt:
            log_warning("[评审] 未配置 prompts.translate_review_system，跳过 %s", label)
            return {}
        if gls:
            texts = []
            for item in review_items:
                for field in ("source_text", "translated_text"):
                    value = str(item.get(field) or "").strip()
                    if value:
                        texts.append(value)
            if texts:
                system_prompt += build_glossary_prompt_for(texts, gls, label=label)
        raw = translate_text(
            json.dumps(review_items, ensure_ascii=False, indent=0),
            system_prompt=system_prompt,
            use_glossary=False,
            config=cfg,
            response_schema=_BATCH_TRANSLATION_SCHEMA,
            provider=provider,
        )
        if not raw or not str(raw).strip():
            # 纯空白响应同样说明 provider 不可用：只判 not raw 会让它以
            # "坏 JSON" 的身份绕过熔断，后续批次继续白等重试
            return None
        return _parse_review_translation(raw, review_items, label, candidate_cleaner)
    except Exception as e:  # noqa: BLE001 - 评审失败必须回退到上一版，不能影响主翻译结果
        log_warning("[评审] %s 调用失败，保留上一版: %s", label, e)
        return {}


def _run_review_chain(review_items, roles, cfg, gls, label, candidate_cleaner=None):
    """按 reviewers 顺序跑 review_rounds 轮评审，返回 (当前条目, 被采纳过的条目 id)。"""
    current = [
        {
            "id": str(item["id"]),
            "source_text": str(item.get("source_text") or ""),
            "translated_text": str(item.get("translated_text") or ""),
        }
        for item in review_items
    ]
    reviewed_ids: set[str] = set()
    failed_providers = _review_failed_providers(cfg)
    for round_index in range(1, roles["rounds"] + 1):
        for provider in roles["reviewers"]:
            provider_id = provider["id"]
            if provider_id in failed_providers:
                continue
            active = [
                item for item in current
                if str(item.get("translated_text") or "").strip()
            ]
            if not active:
                return current, reviewed_ids
            stage_label = f"{label} 第 {round_index} 轮 {provider_id}"
            updated = _review_once(active, provider, cfg, gls, stage_label, candidate_cleaner)
            if updated is None:
                if _mark_review_provider_failed(cfg, provider_id):
                    log_warning(
                        "[评审] provider %s 请求失败（重试耗尽），本轮剩余评审跳过它: %s",
                        provider_id, stage_label,
                    )
                continue
            if not updated:
                log_warning("[评审] %s 未产出有效润色，保留上一版", stage_label)
                continue
            active_by_id = {str(item["id"]): item for item in active}
            changed = 0
            for item_id, text in updated.items():
                target = active_by_id.get(item_id)
                if target is not None:
                    target["translated_text"] = text
                    reviewed_ids.add(item_id)
                    changed += 1
            missing = len(active) - changed
            log_info(
                "[评审] %s 完成：%d/%d 项%s",
                stage_label, changed, len(active),
                f"，{missing} 项保留上一版" if missing else "",
            )
    return current, reviewed_ids


def _apply_review_chain(review_items, roles, cfg, gls, label, candidate_cleaner=None):
    """按 reviewers 顺序跑 review_rounds 轮评审；失败或缺失条目保留上一版。"""
    current, _ = _run_review_chain(
        review_items, roles, cfg, gls, label, candidate_cleaner,
    )
    return current


def review_translation(text, source_text="", label="译文", config=None, glossary=None,
                       candidate_cleaner=None):
    """对一段已完成的主翻译结果执行评审链；only 模式或评审失败时原样返回。"""
    if not text:
        return text
    cfg = config or _get_cfg()
    gls = glossary if glossary is not None else _get_glossary()
    roles = _review_roles(cfg)
    if roles is None:
        return text
    items = [{
        "id": "t0000",
        "source_text": str(source_text or ""),
        "translated_text": str(text),
    }]
    try:
        reviewed = _apply_review_chain(
            items, roles, cfg, gls, label, candidate_cleaner,
        )
    except Exception as e:  # noqa: BLE001 - 评审异常不能影响已完成的主翻译
        log_warning("[评审] %s 评审异常，保留上一版: %s", label, e)
        return text
    polished = str(reviewed[0].get("translated_text") or "").strip()
    return polished or text


def translate_blocks(blocks: list, config=None, glossary=None) -> list:
    """批量翻译内容块"""
    if not blocks:
        return blocks
    cfg = config or _get_cfg()
    gls = glossary if glossary is not None else _get_glossary()
    try:
        roles = resolve_translation_roles(cfg)
    except TranslationConfigError as e:
        log_warning("[评审] 翻译配置错误，跳过评审: %s", e)
        roles = None
    review_roles = roles if roles is not None and roles["mode"] == "review" else None
    main_provider = roles["main"] if roles is not None else None

    for block in blocks:
        if block.get("type") == "pre":
            block["translated_text"] = block.get("source_text", "")

    items_to_translate = []
    block_index_map = {}
    for block_idx, block in enumerate(blocks):
        if block.get("type") in ("img", "pre"):
            continue
        source_text = (block.get("source_text") or "").strip()
        if not source_text:
            continue
        translate_idx = len(items_to_translate)
        items_to_translate.append({"id": f"t{translate_idx:04d}", "text": source_text})
        block_index_map[translate_idx] = block_idx

    if not items_to_translate:
        log_info("[翻译] 无需翻译（%d 个内容块里没有可译文本）", len(blocks))
        return blocks

    translate_started = time.monotonic()
    max_workers = config_int(
        cfg.get("concurrency", {}).get("translation_workers", 3), 3,
        name="concurrency.translation_workers", minimum=1, maximum=32,
    )
    batch_max_chars = config_int(
        cfg.get("concurrency", {}).get("batch_max_chars", 1000), 1000,
        name="concurrency.batch_max_chars", minimum=1,
    )
    batch_max_items = config_int(
        cfg.get("concurrency", {}).get("batch_max_items", 10), 10,
        name="concurrency.batch_max_items", minimum=1,
    )
    # 返回被截断时允许拆几层重试（0 = 不重试，退回"整批丢弃"的旧行为）
    parse_retries = config_int(
        cfg.get("retry", {}).get("translation", {}).get("parse_retries", 2), 2,
        name="retry.translation.parse_retries", minimum=0,
    )
    batches = _chunk_items_for_translation(items_to_translate, max_chars=batch_max_chars, max_items=batch_max_items)
    system_prompt = cfg["prompts"]["translate_blocks_system"]
    translate_idx_to_translation = {}
    # 记录哪些条目在主翻译阶段真的被评审成功过：术语补译评审失败时，
    # 只有这些条目需要保留已评审的旧译文，其余条目可以接受未评审的补译
    reviewed_translate_idxs: set[int] = set()
    log_info("[翻译] 开始翻译 %d 个文本块（%d 批次，并发 %d，每批 ≤%d 字 / ≤%d 项）",
             len(items_to_translate), len(batches), max(1, max_workers),
             batch_max_chars, batch_max_items)

    def run_batch(batch, batch_system_prompt, allow_line_fallback=True):
        """发一批给模型并解析返回，失败返回 {}"""
        translated_result = translate_text(
            json.dumps(batch, ensure_ascii=False, indent=0),
            system_prompt=batch_system_prompt, use_glossary=False, config=cfg,
            response_schema=_BATCH_TRANSLATION_SCHEMA,
            provider=main_provider,
        )
        if not translated_result:
            return {}
        return _parse_batch_translation(translated_result, batch, allow_line_fallback)

    def send_with_glossary(batch, label, allow_line_fallback=True):
        """按当前批次内容拼上术语提示后发送"""
        batch_system_prompt = system_prompt
        if gls:
            batch_texts = [item.get("text", "") for item in batch]
            batch_system_prompt = system_prompt + build_glossary_prompt_for(
                batch_texts, gls, label=label
            )
        return run_batch(batch, batch_system_prompt, allow_line_fallback)

    def translate_items(batch, label, depth=0):
        """翻译一批；有条目没解析出来就拆分重试（有界）

        模型返回被截断（撞 max_tokens、连接中断）时，整体 JSON 解析必然失败。
        这里先用 _parse_batch_translation 抢救出完整条目，只把缺的那几条
        对半拆分重试：批次越小越不容易再被截断，也避免整批重发浪费 token。
        递归深度受 retry.translation.parse_retries 限制，最多 1+2+4 次请求。
        拆分出来的重试不接受"按行对齐"回退 —— 单条批次的模型解释性文字
        也会满足"1 行 = 1 项"，那样等于把垃圾写进译文。
        """
        if not batch:
            return {}
        got = send_with_glossary(batch, label, allow_line_fallback=(depth == 0))
        missing = [item for item in batch if _item_translate_idx(item) not in got]
        if not missing:
            return got
        if depth >= parse_retries:
            log_error(f"[翻译] {label} 仍有 {len(missing)}/{len(batch)} 项未取到译文，放弃")
            return got

        if len(missing) > 1:
            mid = len(missing) // 2
            log_warning(f"[翻译] {label} 只解析出 {len(batch) - len(missing)}/{len(batch)} 项，"
                        f"拆分重试（{len(missing[:mid])}+{len(missing[mid:])} 项）")
            got.update(translate_items(missing[:mid], f"{label}.{depth + 1}a", depth + 1))
            got.update(translate_items(missing[mid:], f"{label}.{depth + 1}b", depth + 1))
        else:
            log_warning(f"[翻译] {label} 缺 1 项，单条重试")
            got.update(translate_items(missing, f"{label}.{depth + 1}", depth + 1))
        return got

    def translate_batch(batch_index, batch):
        batch_started = time.monotonic()
        batch_translations = translate_items(batch, f"批次 {batch_index + 1}")
        reviewed_idxs: set[int] = set()
        if batch_translations and review_roles is not None:
            try:
                review_items = []
                for item in batch:
                    idx = _item_translate_idx(item)
                    if idx not in batch_translations:
                        continue
                    review_items.append({
                        "id": str(item["id"]),
                        "source_text": str(item.get("text") or ""),
                        "translated_text": batch_translations[idx],
                    })
                reviewed, reviewed_ids = _run_review_chain(
                    review_items, review_roles, cfg, gls, f"批次 {batch_index + 1}",
                )
                for item in reviewed:
                    idx = _item_translate_idx(item)
                    text = str(item.get("translated_text") or "").strip()
                    if idx >= 0 and text:
                        batch_translations[idx] = text
                id_to_idx = {str(item["id"]): _item_translate_idx(item) for item in review_items}
                reviewed_idxs = {
                    id_to_idx[item_id] for item_id in reviewed_ids
                    if item_id in id_to_idx and id_to_idx[item_id] >= 0
                }
            except Exception as e:  # noqa: BLE001 - 评审异常必须保留主翻译结果
                log_warning("[评审] 批次 %d 评审异常，保留主翻译: %s", batch_index + 1, e)
        if batch_translations:
            log_info("[翻译] 批次 %d/%d 完成: %d/%d 项，用时 %s",
                     batch_index + 1, len(batches), len(batch_translations), len(batch),
                     elapsed_since(batch_started))
        else:
            log_error("[翻译] 批次 %d/%d 失败，跳过（%d 项）",
                      batch_index + 1, len(batches), len(batch))
        return batch_translations, reviewed_idxs

    if max_workers <= 1:
        for i, batch in enumerate(batches):
            try:
                translations, reviewed_idxs = translate_batch(i, batch)
                translate_idx_to_translation.update(translations)
                reviewed_translate_idxs.update(reviewed_idxs)
            except Exception as e:  # noqa: BLE001 - 与并发分支一致：单批异常不中断整篇
                log_error(f"[翻译] 批次异常: {e}")
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(translate_batch, i, b): i for i, b in enumerate(batches)}
            for future in as_completed(futures):
                try:
                    translations, reviewed_idxs = future.result()
                    translate_idx_to_translation.update(translations)
                    reviewed_translate_idxs.update(reviewed_idxs)
                except Exception as e:
                    log_error(f"[翻译] 批次异常: {e}")

    # 译名一致性校验：主翻译跑完后串行补一轮（轮数固定，见 repair_glossary_misses）
    gls_cfg = cfg.get("glossary") or {}

    def run_repair_batch(batch, batch_system_prompt):
        # 补译只认结构化结果：按行对齐的回退会把解释性文字当成译文
        fixed = run_batch(batch, batch_system_prompt, allow_line_fallback=False)
        if not fixed or review_roles is None:
            return fixed
        # 术语补译的候选也必须经过评审；评审失败的候选不采用，
        # 以免主 provider 的补译覆盖掉上一版已经评审过的译文。
        try:
            review_items = []
            for item in batch:
                idx = _item_translate_idx(item)
                if idx not in fixed:
                    continue
                review_items.append({
                    "id": str(item["id"]),
                    "source_text": str(item.get("text") or ""),
                    "translated_text": fixed[idx],
                })
            reviewed, reviewed_ids = _run_review_chain(
                review_items, review_roles, cfg, gls, "词汇表补译",
            )
            result = {}
            reviewed_by_idx = {}
            for item in reviewed:
                idx = _item_translate_idx(item)
                text = str(item.get("translated_text") or "").strip()
                if str(item["id"]) in reviewed_ids and text:
                    reviewed_by_idx[idx] = text
            for item in review_items:
                idx = _item_translate_idx(item)
                if str(item["id"]) in reviewed_ids:
                    polished = reviewed_by_idx.get(idx) or ""
                    if not polished:
                        # 评审没有产出可用文本：保持丢弃候选、保留旧译文
                        continue
                    # review_items 的原文放在 source_text 字段，与请求体一致
                    if find_missing_terms(item.get("source_text") or "", polished, gls):
                        # 评审版丢掉了必用术语：回退本轮合规补译候选（它本来就是
                        # 冲着术语生成的）；候选也不合规时由下游复检兜底拒绝，
                        # 行为退化为保留旧译文，不会比不开评审更差
                        result[idx] = fixed[idx]
                    else:
                        result[idx] = polished
                elif idx not in reviewed_translate_idxs:
                    # 这条旧译文从来没被评审过，评审不可用时不能拿"未评审"
                    # 当作丢弃补译的理由，否则开了评审反而比 only 模式译名更差
                    result[idx] = fixed[idx]
            return result
        except Exception as e:  # noqa: BLE001 - 评审异常时放弃补译候选，保留上一版
            log_warning("[评审] 词汇表补译评审异常，保留上一版: %s", e)
            return {
                idx: text for idx, text in fixed.items()
                if idx not in reviewed_translate_idxs
            }

    if gls and gls_cfg.get("verify", True) and translate_idx_to_translation:
        translate_idx_to_translation = repair_glossary_misses(
            items_to_translate,
            translate_idx_to_translation,
            gls,
            run_repair_batch,
            cfg["prompts"],
            max_rounds=config_int(
                gls_cfg.get("verify_max_rounds", 1), 1,
                name="glossary.verify_max_rounds", minimum=0,
            ),
            max_items=config_int(
                gls_cfg.get("verify_max_items", 20), 20,
                name="glossary.verify_max_items", minimum=0,
            ),
        )

    translated_count = 0
    source_chars = 0
    translated_chars = 0
    for translate_idx, block_idx in block_index_map.items():
        source_chars += len(items_to_translate[translate_idx]["text"])
        if translate_idx in translate_idx_to_translation:
            translation = translate_idx_to_translation[translate_idx]
            blocks[block_idx]["translated_text"] = translation
            translated_count += 1
            translated_chars += len(translation or "")

    missing = len(items_to_translate) - translated_count
    if missing:
        log_warning("[翻译] 正文完成: %d/%d 块成功，%d 块保留原文（原文 %d 字符 → 译文 %d 字符，%d 批次，用时 %s）",
                    translated_count, len(items_to_translate), missing,
                    source_chars, translated_chars, len(batches), elapsed_since(translate_started))
    else:
        log_info("[翻译] 正文完成: %d/%d 块全部成功（原文 %d 字符 → 译文 %d 字符，%d 批次，用时 %s）",
                 translated_count, len(items_to_translate),
                 source_chars, translated_chars, len(batches), elapsed_since(translate_started))
    return blocks


def all_translatable_blocks_failed(blocks: list) -> bool:
    """存在可译正文，但没有任何一块拿到译文。

    部分块失败时保留原文是现有降级策略；所有块都失败时不能当成「翻译完成」
    继续保存并推进状态，否则 API 整轮不可用会发布整篇英文且失去重试机会。
    只有图片/代码块（没有可译文本）的文章不算翻译失败。
    """
    has_text = False
    for block in blocks or []:
        if block.get("type") in ("img", "pre"):
            continue
        if not (block.get("source_text") or "").strip():
            continue
        has_text = True
        if (block.get("translated_text") or "").strip():
            return False
    return has_text


_SUMMARY_SKIP_TYPES = ("img", "pre", "code")
_SUMMARY_BREAKS = "。！？；"


def _summary_text(blocks: list, limit: int, types: tuple[str, ...] | None = None) -> str:
    """把译文块拼成一段文本，攒到 limit 字符为止。

    types=None 表示"只跳过图片/代码块"（喂给 API 的输入），给具体类型时只取那几种
    （本地兜底只要 p 块：标题、列表项读起来不像一句话）。
    """
    if limit <= 0:
        return ""
    parts = []
    total = 0
    for block in blocks or []:
        btype = str(block.get("type") or "").lower()
        if types is None:
            if btype in _SUMMARY_SKIP_TYPES:
                continue
        elif btype not in types:
            continue
        text = (block.get("translated_text") or block.get("source_text") or "").strip()
        if not text:
            continue
        parts.append(re.sub(r"\s+", " ", text))
        total += len(text)
        if total >= limit:
            break
    return " ".join(parts)[:limit]


def _clean_summary(text: str) -> str:
    """把模型返回的摘要清成一行纯文本：去代码围栏、去「摘要：」前缀、去包裹引号。

    模型很爱把摘要写回成「摘要：……」或整段带引号的样子，这些都会原样出现在
    预览窗口里，所以在这里统一剥掉。
    """
    text = str(text or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    text = re.sub(r"^(?:文章)?摘要\s*[:：]\s*", "", text)
    text = text.strip().strip("\"'“”‘’「」").strip()
    return re.sub(r"\s+", " ", text)


def _clip_summary(text: str, limit: int) -> str:
    """本地兜底的截取：优先在句末 / 逗号处断开，不把半句话塞进预览窗口。

    只给「正文截取」这条兜底路径用；API 生成的摘要不裁（见 summarize_translated）。
    """
    if limit <= 0 or not text:
        return ""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(ch) for ch in _SUMMARY_BREAKS + "，")
    # 断点太靠前（只剩半句）就不如直接截断，避免摘要短得看不出内容
    if cut + 1 >= max(1, int(limit * 0.6)):
        return head[:cut + 1]
    return head.rstrip()


def _summary_setting(summary_cfg: dict, key: str, default: int) -> int:
    """读摘要的字数配置；写错（`"80字"`、非数字）时退回默认值。

    一篇文章不该因为配置里一个笔误被整篇跳过：摘要只是开头的一句话。
    """
    value = summary_cfg.get(key, default)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        log_warning("[摘要] summary.%s 不是数字（%r），按默认值 %s 处理", key, value, default)
        return default


def _local_summary(blocks: list, limit: int) -> str:
    """不调 API 的兜底摘要：优先正文段落，整篇只有列表/标题时才退而取任意可读块。

    只认 p 块的话，纯更新日志（正文全是 li）会截出空串，专栏开头就退回模板化署名。
    """
    text = _summary_text(blocks, limit, types=("p",)) or _summary_text(blocks, limit)
    return _clip_summary(text, limit)


def summarize_translated(blocks: list, title: str = "", config=None, glossary=None) -> str:
    """把整篇译文压成一句摘要（写进 JSON 的 translated_summary）。

    为什么在翻译阶段做：摘要要出现在正文最前面，而 Python 侧的转换器不联网，
    只能在翻译完成、拿到整篇译文时生成。为什么交给 API 而不是本地截第一段：
    更新日志的第一段经常是「挖矿愉快！」这类寒暄，本地截取拼不出"这篇讲了什么"。
    API 不可用、返回为空或关了 summary.enabled 时退回本地截取——摘要粗糙可以接受，
    开头空着不行。

    正文若漏译了英文术语（如 Deep Freeze），它会原样留在摘要输入里；这里像正文
    一样对摘要输入做术语注入，让摘要也落到官方译名上。
    """
    cfg = config or _get_cfg()
    gls = glossary if glossary is not None else _get_glossary()
    bili_enabled = bool((cfg.get("bilibili") or {}).get("enabled"))
    mcbbs_enabled = bool((cfg.get("mcbbs") or {}).get("enabled"))
    if not (bili_enabled or mcbbs_enabled):
        # 摘要服务的两个平台都没开，就别为每篇文章白花一次 API 调用
        log_debug("[摘要] MCBBS 与 B站专栏都未启用，跳过摘要")
        return ""
    summary_cfg = cfg.get("summary") or {}
    limit = _summary_setting(summary_cfg, "max_chars", 80)
    if limit <= 0 or not blocks:
        return ""

    excerpt = _summary_text(blocks, _summary_setting(summary_cfg, "input_max_chars", 6000))
    user_content = f"标题：{title}\n\n正文：\n{excerpt}" if title else f"正文：\n{excerpt}"

    def finalize_summary(candidate: str) -> str:
        """清洗评审候选；候选为空时保留传入的摘要。"""
        # 先清洗再判断回退：评审只返回「摘要：」这类会被清空的包装时，
        # 不能把已经生成的有效摘要覆盖成空串
        reviewed = review_translation(
            candidate,
            source_text=user_content,
            label="摘要",
            config=cfg,
            glossary=gls,
            # 每轮评审都按摘要规则清洗：包装文字（如「摘要：」）清洗后为空时
            # 保留当前版本，不能让下一轮用空壳覆盖上一轮的有效润色
            candidate_cleaner=_clean_summary,
        )
        if reviewed == candidate:
            # only 模式或评审失败时没改过候选：本地兜底摘要的首尾引号是正文原样，
            # 不能当成模型包装剥掉（旧流程就是原样返回）
            return candidate
        return _clean_summary(reviewed) or candidate

    if not summary_cfg.get("enabled", True):
        summary = _local_summary(blocks, limit)
        log_info("[摘要] 已关闭 API 总结，改用正文截取（%d 字）: %s", len(summary), summary)
        # 关闭 API 摘要意味着这条链路不再调用任何 API：不能又为省额度关闭总结、
        # 却在 review 模式下把本地截取送给评审产生额外费用
        return summary

    if not excerpt:
        return ""
    # 上下限只是"提醒"，写进提示词让模型自己收敛，程序不按字数硬切：更新日志重构时
    # 常常一篇文章塞进一堆改动，长一点的摘要也比被切成半句话有用（专栏预览本来
    # 也只显示开头约 90 字，长出来的部分在预览里自然看不到）
    floor = min(max(_summary_setting(summary_cfg, "min_chars", 0), 0), limit)
    system_prompt = str((cfg.get("prompts") or {}).get("summarize_system") or "").strip()
    if 0 < floor < limit:
        system_prompt += (
            f"\n输出长度参考：{floor}～{limit} 个字符（中文按字计），不是硬限制："
            f"少于 {floor} 字说明关键内容没写全，要补上版本号与主要改动；"
            f"多于 {limit} 字程序不会截断，但「动态-专栏」只预览开头约 90 字。"
        )
    else:
        system_prompt += f"\n输出长度参考：{limit} 个字符左右（不是硬限制）。"
    # 摘要输入取自译文块，正文漏译的英文术语会跟着进来；按输入做术语注入，
    # 只补实际出现的英文，纯中文的 excerpt 不会命中、也就不会多塞对照
    if gls:
        system_prompt = system_prompt + build_glossary_prompt_for(user_content, gls, label="摘要")

    started = time.monotonic()
    try:
        raw = translate_text(user_content, system_prompt=system_prompt, use_glossary=False, config=cfg)
    except requests.RequestException as e:
        # translate_text 只兜了 Timeout / ConnectionError / HTTPError，其余请求异常
        # （TooManyRedirects、ChunkedEncodingError 等）会漏出来。摘要只是锦上添花，
        # 绝不能因此让整篇文章在 process_article 里被跳过
        log_warning("[摘要] 请求失败（%s），改用正文截取", e)
        raw = None
    summary = _clean_summary(raw or "")
    if not summary:
        summary = _local_summary(blocks, limit)
        log_warning("[摘要] API 没给出可用摘要，改用正文截取（%d 字）: %s", len(summary), summary)
        return finalize_summary(summary)
    summary = finalize_summary(summary)
    if len(summary) > limit:
        # 不裁：超上限的摘要照样整条用，只是预览里会被平台从中间截断
        log_info("[摘要] 比参考上限 %d 字长（实际 %d 字），按原样使用", limit, len(summary))
    elif floor and len(summary) < floor:
        log_debug("[摘要] 比参考下限 %d 字短（实际 %d 字），先照用", floor, len(summary))

    log_info("[摘要] 完成（%d 字，用时 %s）: %s", len(summary), elapsed_since(started), summary)
    return summary


# ── 内容提取 ─────────────────────────────────────────

def blocks_to_plaintext(blocks: list, field: str = "source_text") -> str:
    """将 blocks 列表转为纯文本"""
    text_parts = []
    for block in blocks or []:
        if block.get("type") == "img":
            meta = block.get("meta") or {}
            src = meta.get("src", "")
            alt = meta.get("alt", "")
            if src:
                text_parts.append(f"[IMAGE:{alt}]({src})" if alt else f"[IMAGE]({src})")
            continue
        text = (block.get(field) or "").strip()
        if text:
            text_parts.append(text)
    return "\n\n".join(text_parts).strip()
