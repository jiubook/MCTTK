"""mcttk/core/config.py — 项目默认配置、深度合并与加载。"""

import json
import os
from copy import deepcopy

from mcttk.core.log_setup import log_debug, log_error, log_info, log_warning
from mcttk.core.utils import CONFIG_DIR

DEFAULT_CONFIG = {
    "openai_compat": {
        "host": "api.example.com",
        "endpoint": "/v1/chat/completions",
        "api_key_env": "OPENAI_API_KEY",
        "api_key": "",
        "model": "gpt-4o",
        "json_schema": True,
        "max_tokens": 10000,
        "timeout": 120
    },
    "translation": {
        "mode": "only",
        "selected": "",
        "main": "",
        "reviewers": [],
        "review_rounds": 1,
    },
    "translation_providers": {},
    "prompts": {
        "translate_text_default": (
            "你是专业的 Minecraft 游戏翻译。请将下面文本翻译成简体中文。\n"
            "翻译规则（非常重要）：\n"
            "1. 使用 Minecraft 官方中文译名（Java版）。\n"
            "2. 不要直译游戏术语。\n"
            "要求：\n"
            "- 保留版本号/编号（如 MC-12345）、URL、代码片段、反引号内容不被改写\n"
            "- 如包含 Markdown 链接 [text](url)，请只翻译 visible text\n"
            "- 仅输出译文，不要解释"
        ),
        "translate_blocks_system": (
            "你是 Minecraft 官方更新日志翻译专家，请把用户提供的 JSON 数组逐条翻译成简体中文。"
            "保持游戏特有的语气，专业且简洁。\n"
            "翻译规则（非常重要）：\n"
            "1. 使用 Minecraft 官方中文译名（Java版）。\n"
            "2. 不要直译游戏术语。\n"
            "输出格式：返回一个 JSON 对象，格式为：\n"
            "{\"translations\": [{\"id\": \"t0000\", \"translated_text\": \"翻译后的中文\"}]}\n"
            "要求：\n"
            "1. translations 数组中每项的 id 必须与输入数组中的 id 一一对应\n"
            "2. 保持与输入相同的条目数量和顺序\n"
            "3. 只翻译文本内容，保留 URL / MC-编号 / 代码块 / 版本号不翻译\n"
            "4. 保留原文的换行\n"
            "5. translated_text 字段为翻译后的简体中文"
        ),
        "translate_review_system": (
            "你是 Minecraft 新闻的中文审校编辑。用户会给出 JSON 数组，每项包含 id、"
            "source_text（英文原文，摘要审校时为摘要参考正文）与 translated_text"
            "（当前中文译文或摘要初稿）。请逐条审校并润色 translated_text：检查语病、"
            "错译、漏译、生硬直译、欧化长句与拗口表达，让读者一读就顺；标题保持标题风格，"
            "摘要保持一句话摘要，不要扩写成段落。\n"
            "要求：\n"
            "1. 不改变原文事实与信息量，不添加原文没有的解释、评价或内容\n"
            "2. 使用 Minecraft 官方中文译名（Java版），严格遵循提供的术语对照\n"
            "3. 保留版本号/编号（如 MC-12345）、URL、Markdown 链接目标、代码片段、"
            "反引号内容与占位符不被改写\n"
            "4. 返回一个 JSON 对象，格式为：\n"
            "{\"translations\": [{\"id\": \"t0000\", \"translated_text\": \"润色后的中文\"}]}\n"
            "5. id、条目数量和顺序必须与输入完全一致\n"
            "6. 只输出 JSON，不要解释\n"
            "7. translated_text 已准确流畅、不需要改动时，原样返回该条 translated_text；"
            "不要把“无需修改”“无需改动”之类的说明当作译文"
        ),
        "translate_title_system": (
            "请将 Minecraft 新闻标题翻译成简体中文。"
            "要求：保留版本号/编号/专有名词的拼写，不要添加额外解释，只输出译文标题。"
        ),
        "summarize_system": (
            "你是 Minecraft 新闻编辑。下面是已翻译成简体中文的一篇文章，请写一句话摘要，用于文章开头。\n"
            "要求：\n"
            "1. 只输出摘要本身：不要「摘要：」前缀、不要引号、不要解释\n"
            "2. 直接写内容，不要用「本文」「这篇文章」开头\n"
            "3. 说清这篇更新/活动最重要的内容与版本号，让人看完就知道讲了什么\n"
            "4. 使用 Minecraft 官方中文译名"
        )
    },
    "minecraft_api": {
        "search_url": "https://net-secondary.web.minecraft-services.net/api/v1.0/zh-cn/search",
        "pageSize": 5,
        "sortType": "Recent",
        "category": "News",
        "site_base": "https://www.minecraft.net"
    },
    "version_manifest": {
        "enabled": True,
        "manifest_url": "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
        # max_versions 是探测窗口（最多 HEAD N 个候选），不是产出上限：
        # 按产出计数时，模板配错会一路扫到清单尾部，发出成百上千个请求
        "max_versions": 5,
        # 官网对不同类型用不同 slug（均已实测）：快照 minecraft-26-4-snapshot-9、
        # 预发布 minecraft-26-4-pre-release-2、RC minecraft-26-3-release-candidate-3、
        # 正式版 minecraft-java-edition-26-3。预发布 / RC 的 -pre- / -rc- 由
        # _version_id_to_url() 展开成官网的完整写法；未在此列出的类型会被跳过。
        "url_templates": {
            "java_snapshot": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
            "java_prerelease": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
            "java_rc": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
            "java_release": "https://www.minecraft.net/zh-hans/article/minecraft-java-edition-{version_id}"
        }
    },
    "news_types": {
        "java_release": True,
        "java_snapshot": True,
        "java_prerelease": True,
        "java_rc": True,
        "bedrock_release": True,
        "bedrock_beta": True,
    },
    "feedback_site": {
        "enabled": True,
        "base_url": "https://feedback.minecraft.net",
        "knowledge_base_url": (
            "https://feedback.minecraft.net/hc/en-us/categories/"
            "115000410252-Knowledge-Base"
        ),
        "use_api": True,
        "api_locale": "en-us",
        "timeout": 30,
        "sections": [
            {
                "name": "Release Changelogs",
                "name_cn": "基岩正式版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360001186971-Release-Changelogs"
                ),
                "section_id": "360001186971",
                "enabled": True,
                "articles_count": 3,
            },
            {
                "name": "Beta and Preview Information and Changelogs",
                "name_cn": "基岩测试版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360001185332-Beta-and-Preview-Information-and-Changelogs"
                ),
                "section_id": "360001185332",
                "enabled": True,
                "articles_count": 3,
            },
            {
                "name": "Snapshot Information and Changelogs",
                "name_cn": "java快照版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360002267532-Snapshot-Information-and-Changelogs"
                ),
                "section_id": "360002267532",
                "enabled": False,
                "articles_count": 3,
            },
            {
                "name": "Minecraft Education Changelogs",
                "name_cn": "教育版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360001293291-Minecraft-Education-Changelogs"
                ),
                "section_id": "360001293291",
                "enabled": False,
                "articles_count": 3,
            },
        ],
    },
    "mcbbs": {
        "enabled": False,
        "base_url": "https://www.mcbbs.co",
        "forum_fid": 45,
        "username": "",
        "password": "",
        "captcha_answer": "",
        "sortid_map": {
            "java_snapshot": 4,
            "java_prerelease": 4,
            "java_rc": 4,
            "java_release": 4,
            "bedrock_beta": 20,
            "bedrock_release": 20,
            "commentary": 16,
            "normal": 16,
        },
        "attach_json": True,
        "highlight": {
            "enabled": True,
            "colors": {
                "java_release": "#EE1B2E",
                "java_snapshot": "#3C9D40",
                "java_prerelease": "#3C9D40",
                "java_rc": "#3C9D40",
                "bedrock_release": "#EE1B2E",
                "bedrock_beta": "#3C9D40",
                "normal": "#EC1282",
            },
            "bold_types": [
                "java_release", "java_snapshot", "java_prerelease",
                "java_rc", "bedrock_release", "bedrock_beta",
            ],
            "exclude_forums": ["块讯回收区"],
            "max_attempts": 6,
            "max_age_hours": 168,
            "max_age_days": 30,
        },
    },
    "http": {
        # 默认开着校验：翻译请求带着 bearer API key，关掉等于把密钥和正文交给中间的任何人。
        # 内网 / 杀毒软件做 TLS 解密导致证书报错时，优先用 ca_bundle 指定它们的根证书。
        "verify_ssl": True,
        # 自定义 CA 证书路径（.pem）。设置后优先于 verify_ssl，
        # 用于代理/杀毒软件做 TLS 解密、其根证书不在 certifi 中的场景
        "ca_bundle": "",
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
        ),
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "proxies": { "http": "", "https": "" },
        "timeout": 120
    },
    "output": { "save_dir": "output" },
    "retry": {
        "translation": { "max_retries": 3, "parse_retries": 2, "wait_for_input": False },
        "download":    { "max_retries": 3, "wait_for_input": False },
        # 论坛登录会概率性被要求验证码、页面结构还可能变，一次失败就整轮不发布代价太大，
        # 所以登录失败时换新会话重试；凭证被站点明确拒绝不重试（见 poster.login）
        "login":       { "max_attempts": 3, "wait_seconds": 10 },
        # 登录失败/发帖失败会让文章「已生成但没发布」；开启后下一次运行把它补发出去
        "backfill_unposted": True,
        "max_article_attempts": 3,
        # B站运行期投稿失败的总尝试次数（含首次）；超过后不再自动补投
        "bili_publish_max_attempts": 3,
    },
    "concurrency": {
        "translation_workers": 1,
        "batch_max_chars": 1000,
        "batch_max_items": 10
    },
    "glossary": {
        # 译名一致性校验：翻译完成后检查"强制层"译名是否真的出现在译文里，
        # 缺失的条目做定点重译。轮数固定，不会无限重试。
        "verify": True,
        "verify_max_rounds": 1,
        "verify_max_items": 20,
    },
    "summary": {
        # 文章开头的「摘要：…」（写进 JSON 的 translated_summary，MCBBS 与 B站专栏共用）：
        # 「动态-专栏」的预览窗口实测只有约 90 字，署名模块占满之后读者每次看到的都是
        # 同一句 AI 提示；摘要放在最前面，预览里才有内容。
        "enabled": True,
        # 下面两个数字只是**提示**（追加进提示词），程序不按字数硬切：重构时一篇文章
        # 常常塞进一堆改动，长摘要比被切成半句话有用。80 给「摘要：」与预览窗口留了余量。
        # 下限防「一句话应付」：只给上限时模型会给「26.4 快照 9 发布。」这种等于没说的摘要
        "min_chars": 40,
        "max_chars": 80,
        # 送给总结 API 的正文上限：长更新日志的中段对一句话摘要边际收益递减，
        # 输入越长越容易撞超时 / max_tokens 截断
        "input_max_chars": 6000,
    },
    # B站专栏投稿（mcttk/publish/bili/poster.py 读取）。键集合必须与 mcttk.publish.bili.poster.DEFAULT_BILI_CONFIG
    # 一致，tests/test_config_json.py 会比对，避免两处默认值漂移。
    "bilibili": {
        "enabled": False,
        "cookie_file": "config/bili_cookies.json",
        "category_id": 26,
        "candidate_categories": [26, 4, 15, 6],
        "tags": ["Minecraft", "我的世界", "更新日志"],
        "original": False,
        "reprint": True,
        "renderer": "html",
        "template_id": 1,
        "ai_declare": True,
        "publish_types": [
            "java_snapshot", "java_prerelease", "java_rc", "java_release",
            "bedrock_beta", "bedrock_release",
        ],
        "exclude_sources": ["feedback"],
        "submit": "draft",
        "title_suffix": " [AI翻译]",
        "max_title_chars": 80,
        "summary_max_chars": 100,
        # 专栏正文字数上限（0 = 不限）；超限时转换器从文末整块丢英文原文
        "max_body_chars": 100_000,
        # 免裁小节：这些标题（原文或译文包含即命中）之后的英文原文不参与裁剪，
        # 否则落款小节的下载 / 漏洞追踪器 / 反馈地址会跟着丢。空列表 = 全部可裁
        "keep_bilingual_headings": [
            "Get the Release",
            "Get the Snapshot",
            "Get the Pre-Release",
            "Get the Release Candidate",
            "Get the beta/preview",
        ],
        "attach_cover": True,
        "rehost_images": True,
        "max_inline_images": 20,
        "ai_notice": "",
        "interval_seconds": 20,
        "max_per_run": 3,
    },
    # pushrelay 群推送：MCBBS / B站发布成功后先登记，任一平台审核通过后把
    # 「标题 + 摘要 + 短链接」写进共享 inbox 目录（同 stem 的另一个平台链接会一并附上）。
    # 目标群、凭据与发送节奏都在 pushrelay 的 jobs.json / config.json 里，不在这里配置。
    "notify": {
        "enabled": False,
        # 相对 output.save_dir；pushrelay 把同一个目录挂到容器内 /notify
        "inbox_dir": "notify/inbox",
        "summary_max_chars": 200,
        "pending_max_age_hours": 168,
    },
}


def _deep_merge(a: dict, b: dict) -> dict:
    """深度合并字典 b 到 a；结果与默认值/调用方输入完全隔离。"""
    if not b:
        return deepcopy(a)
    result = deepcopy(a)
    for key, value in b.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def load_config(config_path: str = None) -> dict:
    """加载统一配置文件"""
    if config_path is None:
        config_path = os.path.join(CONFIG_DIR, "config.json")

    config = deepcopy(DEFAULT_CONFIG)
    if os.path.exists(config_path):
        try:
            # utf-8-sig：Windows 编辑器（记事本另存的「UTF-8」、老版 Visual Studio）会在
            # 文件头写 BOM，用 utf-8 读会让 json.load 直接抛错、整份配置回落默认值，
            # 用户只看到一句「未配置翻译 API」，完全看不出是 BOM 的锅
            with open(config_path, encoding="utf-8-sig") as f:
                user_config = json.load(f)
            if isinstance(user_config, dict):
                config = _deep_merge(config, user_config)
            else:
                log_error("[配置] 顶层必须是对象，已忽略文件内容: %s", config_path)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            log_error(f"[配置] 加载失败，使用默认配置: {e}")
    else:
        log_info(f"[配置] 配置文件不存在: {config_path}")

    # 环境变量覆盖 API Key；openai_compat 允许被显式设为 null（只用新 provider 表时），
    # 非对象值不能在启动阶段抛 AttributeError
    legacy = config.get("openai_compat")
    if isinstance(legacy, dict):
        env_var = legacy.get("api_key_env", "OPENAI_API_KEY")
        if isinstance(env_var, str) and env_var.strip():
            env_key = os.getenv(env_var.strip())
            if env_key:
                legacy["api_key"] = env_key

    # 多 provider 时每个 provider 可以指定自己的环境变量；
    # 这里只覆盖显式配置了 api_key_env 的条目，避免把 OPENAI_API_KEY 误套给其它 provider
    providers = config.get("translation_providers")
    if isinstance(providers, dict):
        for entry in providers.values():
            if not isinstance(entry, dict):
                continue
            provider_env = entry.get("api_key_env")
            if not isinstance(provider_env, str) or not provider_env.strip():
                continue
            provider_key = os.getenv(provider_env.strip())
            if provider_key:
                entry["api_key"] = provider_key

    return config


# ── 懒加载全局配置 ────────────────────────────────────
_CFG = None


def _get_cfg() -> dict:
    global _CFG
    if _CFG is None:
        _CFG = load_config()
    return _CFG


def _load_modules_config() -> dict | None:
    """读取 config/modules_config.json；缺失时返回 None，转换器会退回内置默认模块。"""
    modules_cfg_path = os.path.join(CONFIG_DIR, "modules_config.json")
    if os.path.isfile(modules_cfg_path):
        # utf-8-sig：这份配置也是手工编辑的，带 BOM 时 json.load 会直接抛错
        try:
            with open(modules_cfg_path, encoding="utf-8-sig") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            log_error("[主] 读取模块配置失败，将使用内置默认模块: %s（%s）",
                      modules_cfg_path, e)
            return None
        if not isinstance(data, dict):
            log_error("[主] 模块配置顶层必须是对象，将使用内置默认模块: %s", modules_cfg_path)
            return None
        log_debug("[主] 已加载模块配置: %s", modules_cfg_path)
        return data
    log_debug("[主] 未找到模块配置，将使用内置默认模块: %s", modules_cfg_path)
    return None


def config_int(value, default: int, *, name: str, minimum: int | None = None,
               maximum: int | None = None) -> int:
    """读配置里的整数；写错时告警并回退默认/上下界，避免一处笔误废掉整轮。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        log_warning("[配置] %s 不是整数（%r），按默认值 %d 处理", name, value, default)
        return default
    if minimum is not None and number < minimum:
        log_warning("[配置] %s 小于下限（%r < %d），按下限处理", name, value, minimum)
        return minimum
    if maximum is not None and number > maximum:
        log_warning("[配置] %s 超过上限（%r > %d），按上限处理", name, value, maximum)
        return maximum
    return number


class TranslationConfigError(ValueError):
    """翻译 provider / 角色配置无法解析或缺少必要凭据。"""


def _provider_text(value, default: str = ""):
    """provider 文本字段归一：字符串去首尾空白，缺失或空串给默认值。

    非字符串原样保留、不在这里报错：translation_providers 里未生效的 provider
    不该阻止启动（同 api_key_env 的口径），类型错误由 validate_translation_config
    只对实际生效的 provider 报出；旧的 str() 强转会把数组/对象变成 "[]" 这类
    非空字符串蒙混过关，拖到发请求时才暴露。
    """
    if value is None:
        return default
    if not isinstance(value, str):
        return value
    value = value.strip()
    return value or default


def _coerce_json_schema(provider_id: str, value) -> bool:
    """json_schema 收敛成布尔：字符串 "false"/"0" 等按关闭，其余非布尔按真值。

    JSON 里误写成字符串 "false" 是最常见的真值陷阱：bool("false") 是 True，
    直接强转会让用户明明写了 false 却仍在发 json_schema 请求，所以按字面判断。
    """
    if isinstance(value, bool):
        return value
    coerced = (
        value.strip().lower() not in ("", "false", "0", "no", "off")
        if isinstance(value, str) else bool(value)
    )
    log_warning(
        "[配置] provider「%s」的 json_schema 不是布尔值（%r），按 %s 处理",
        provider_id, value, "开启" if coerced else "关闭",
    )
    return coerced


def _normalize_provider(provider_id: str, entry: dict, *, legacy: bool) -> dict:
    """把单个 provider 配置补齐成统一形状，避免调用方到处 .get()。"""
    if not isinstance(entry, dict):
        raise TranslationConfigError(f"翻译 provider「{provider_id}」必须是对象")
    source = {**DEFAULT_CONFIG["openai_compat"], **entry} if legacy else entry
    api_key_env = source.get("api_key_env")
    if api_key_env is None:
        api_key_env = ""
    elif isinstance(api_key_env, str):
        api_key_env = api_key_env.strip()
    # 非字符串原样保留，等 validate_translation_config 只在生效 provider 上报错：
    # 没被选中的 provider 写错格式不应该阻止启动
    return {
        "id": provider_id,
        "host": _provider_text(source.get("host")),
        "endpoint": _provider_text(source.get("endpoint"), "/v1/chat/completions"),
        "api_key": _provider_text(source.get("api_key")),
        "api_key_env": api_key_env,
        "model": _provider_text(source.get("model")),
        "json_schema": _coerce_json_schema(provider_id, source.get("json_schema", True)),
        "max_tokens": source.get("max_tokens", 10000),
        "timeout": source.get("timeout", 120),
    }


def resolve_translation_providers(cfg: dict | None) -> dict[str, dict]:
    """返回本次配置可用的 provider 表；未配置 translation_providers 时沿用旧 openai_compat。"""
    cfg = cfg or {}
    raw = cfg.get("translation_providers")
    if raw is not None and not isinstance(raw, dict):
        raise TranslationConfigError("translation_providers 必须是对象（provider id → 配置）")
    if isinstance(raw, dict) and raw:
        providers = {}
        for provider_id, entry in raw.items():
            key = str(provider_id).strip()
            if not key:
                raise TranslationConfigError("translation_providers 的 provider id 不能为空")
            if key in providers:
                raise TranslationConfigError(f"翻译 provider id 重复: {key}")
            providers[key] = _normalize_provider(key, entry, legacy=False)
        return providers

    legacy = cfg.get("openai_compat")
    if legacy is not None and not isinstance(legacy, dict):
        raise TranslationConfigError("openai_compat 必须是对象")
    return {"openai_compat": _normalize_provider("openai_compat", legacy or {}, legacy=True)}


def _provider_id_field(value, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TranslationConfigError(f"{field} 必须是 provider id 字符串")
    return value.strip()


def resolve_translation_roles(cfg: dict | None) -> dict:
    """解析 only / review 模式下的主翻译与评审 provider。

    返回 {"mode", "main", "main_id", "reviewers", "reviewer_ids", "rounds"}。
    角色允许指向同一个 provider（同一个 api/key 先翻译再评审）。
    """
    cfg = cfg or {}
    translation = cfg.get("translation")
    if translation is None:
        translation = {}
    elif not isinstance(translation, dict):
        raise TranslationConfigError("translation 必须是对象")

    raw_mode = translation.get("mode")
    # mode 只在缺省时取默认：false / 0 / [] 这类写错必须报出来，
    # 不能被 or 吞成默认的 only，让用户以为评审已启用其实没生效
    mode = "only" if raw_mode is None else raw_mode
    if not isinstance(mode, str) or mode.strip().lower() not in ("only", "review"):
        raise TranslationConfigError(
            f"translation.mode 只能是 only 或 review，当前为 {raw_mode!r}"
        )
    mode = mode.strip().lower()

    providers = resolve_translation_providers(cfg)
    selected_id = _provider_id_field(translation.get("selected"), "translation.selected")
    main_id = _provider_id_field(translation.get("main"), "translation.main")

    if mode == "only":
        provider_id = selected_id
        if not provider_id:
            if len(providers) == 1:
                provider_id = next(iter(providers))
            else:
                raise TranslationConfigError(
                    "only 模式配置了多个翻译 provider，必须用 translation.selected 指定使用哪一个"
                )
        if provider_id not in providers:
            raise TranslationConfigError(f"translation.selected 指向不存在的 provider: {provider_id}")
        return {
            "mode": "only",
            "main": providers[provider_id],
            "main_id": provider_id,
            "reviewers": [],
            "reviewer_ids": [],
            "rounds": 1,
        }

    if not main_id:
        main_id = selected_id
    if not main_id:
        if len(providers) == 1:
            main_id = next(iter(providers))
        else:
            raise TranslationConfigError(
                "review 模式配置了多个翻译 provider，必须用 translation.main（或 selected）指定主翻译 provider"
            )
    if main_id not in providers:
        raise TranslationConfigError(f"translation.main 指向不存在的 provider: {main_id}")

    reviewers_raw = translation.get("reviewers")
    if reviewers_raw is None or reviewers_raw == []:
        reviewer_ids = [main_id]
    elif not isinstance(reviewers_raw, list):
        raise TranslationConfigError("translation.reviewers 必须是 provider id 数组")
    else:
        reviewer_ids = []
        for item in reviewers_raw:
            if not isinstance(item, str) or not item.strip():
                raise TranslationConfigError("translation.reviewers 每项都必须是非空 provider id 字符串")
            reviewer_id = item.strip()
            if reviewer_id not in providers:
                raise TranslationConfigError(f"translation.reviewers 指向不存在的 provider: {reviewer_id}")
            reviewer_ids.append(reviewer_id)

    rounds = config_int(
        translation.get("review_rounds", 1), 1,
        name="translation.review_rounds", minimum=1, maximum=5,
    )
    return {
        "mode": "review",
        "main": providers[main_id],
        "main_id": main_id,
        "reviewers": [providers[reviewer_id] for reviewer_id in reviewer_ids],
        "reviewer_ids": reviewer_ids,
        "rounds": rounds,
    }


def validate_translation_config(cfg: dict | None) -> dict:
    """启动前校验实际会用到的 provider；未配置完整时抛出可读错误，避免跑到一半才发现。"""
    roles = resolve_translation_roles(cfg)
    checked = set()
    for provider in [roles["main"], *roles["reviewers"]]:
        provider_id = provider["id"]
        if provider_id in checked:
            continue
        checked.add(provider_id)
        # 类型检查必须在占位符/缺失检查之前：非字符串值参与 "example" in host
        # 或 .strip() 会直接抛 TypeError，把可读的配置错误变成堆栈回溯
        for field in ("host", "endpoint", "api_key", "model"):
            if not isinstance(provider[field], str):
                raise TranslationConfigError(
                    f"翻译 provider「{provider_id}」的 {field} 必须是字符串，"
                    f"当前为 {provider[field]!r}"
                )
        missing = []
        if not provider["host"] or "example" in provider["host"]:
            missing.append("host")
        if not provider["api_key"].strip() or "********" in provider["api_key"]:
            missing.append("api_key")
        if not provider["model"] or "your-" in provider["model"]:
            missing.append("model")
        api_key_env = provider.get("api_key_env")
        if api_key_env != "" and not isinstance(api_key_env, str):
            raise TranslationConfigError(
                f"翻译 provider「{provider_id}」的 api_key_env 必须是字符串"
            )
        if missing:
            raise TranslationConfigError(
                f"翻译 provider「{provider_id}」未配置 {' / '.join(missing)}"
                "（请检查 openai_compat 或 translation_providers）"
            )
    return roles
