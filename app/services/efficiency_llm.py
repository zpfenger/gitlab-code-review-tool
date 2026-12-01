"""人员能效 LLM 调用与解析模块

职责：
1. 构造 prompt（要求 LLM 同时输出评分 + 工作总结 + 简述）
2. 调 LLM（复用 settings 配置）
3. 解析输出（score / grade / work_summary / review_summary）

与 webhook_reviewer 解耦，独立单元便于测试。
"""
from __future__ import annotations
import re
from typing import List, Optional, Dict, Any, cast

import httpx
from loguru import logger

from app.services.llm_payload import build_thinking
from app.services.truncate_utils import truncate_text, truncate_diffs_by_files
from app.services.efficiency_prompt_template import (
    EFFICIENCY_STANDARD_TEMPLATE,
    EFFICIENCY_MONTHLY_STANDARD_TEMPLATE,
    get_efficiency_template,
    get_monthly_template,
)
from app.services.llm_usage import LLMResult, TokenUsage, parse_usage


# ── 用户提示词模板 ────────────────────────────────────
EFFICIENCY_USER_PROMPT = """以下是员工 {author_name} 当日的代码提交内容。

### 提交信息（commits）：
{commits_text}

### 代码变更（diffs）：
{diffs_text}

请按系统提示的格式输出评分简述、评分明细、主要工作（不超过 {top_n} 条）和总分。"""


EFFICIENCY_MONTHLY_USER_PROMPT = """以下是员工 {author_name} 在 {year_month} 的代码提交数据概览。

### 本月数据：
- 活跃天数：{active_days} 天
- 提交次数：{commits_count} 次
- 代码变更：+{additions} / -{deletions}
- 涉及项目：{projects}

### 每日评分详情：
{daily_scores_summary}

请按系统提示的格式输出月度评分简述、月度评分明细、月度主要工作（不超过 {top_n} 条）和月度总分。"""


# ── 等级映射 ──────────────────────────────────────────
def map_score_to_grade(score: Optional[int]) -> Optional[str]:
    """根据分数映射到等级"""
    if score is None:
        return None
    if score >= 90:
        return "优秀"
    if score >= 75:
        return "良好"
    if score >= 60:
        return "一般"
    return "待改进"


# ── 解析函数 ──────────────────────────────────────────
# 支持多种格式：总分：85分、总分: 85 分、总分85分、总得分：85分
# 标题行优先（## 总分 / ## 月度总分），避免误抓正文中复述的"总分 100 分"等字样
# 兼容 # 和 ## 两级标题（LLM 输出不一致时仍能正确解析）
_SCORE_HEADING_PATTERN = re.compile(r"^#{1,2}\s*(?:月度)?总[得]?分[:：]?\s*(\d+)\s*分?", re.MULTILINE)
_SCORE_PATTERN = re.compile(r"总[得]?分[:：]?\s*(\d+)\s*分?")
# 评分明细行：兼容多种格式：
# 1. 列表格式：- 注释（5分）：4 分，xxx
# 2. 加粗格式：- **注释质量（5分）**：5 分，xxx
# 3. 子标题格式：## 1. 注释质量（5分）：5分
_DIMENSION_LINE_PATTERN = re.compile(
    r"^\s*(?:[-*]|#+\s*\d+[.、)]?)\s*\**\s*(.+?)[（(](\d+)\s*分[）)]\s*\**[:：]\s*\**\s*(\d+(?:\.\d+)?)\s*\**\s*分",
    re.MULTILINE,
)
# 主要工作：兼容 # 和 ##，以及"今日主要工作"等变体
_WORK_HEADER_PATTERN = re.compile(r"^#{1,2}\s*[^\n]*?主要工作.*?\n(.+?)(?=\n#{1,2}\s|\Z)", re.MULTILINE | re.DOTALL)
_WORK_ITEM_PATTERN = re.compile(r"^\s*(?:\d+[.、)]|\-|\*)\s*(.+?)\s*$", re.MULTILINE)
# 评分简述：兼容 # 和 ##
_REVIEW_SUMMARY_PATTERN = re.compile(r"^#{1,2}\s*[^\n]*?评分简述.*?\n(.+?)(?=\n#{1,2}\s|\Z)", re.MULTILINE | re.DOTALL)


def parse_score(text: str) -> int:
    """从 LLM 输出中解析总分（0 表示未识别或超出 0-100 范围）

    优先匹配 "## 总分" 标题行；无标题行时取最后一个 "总分：XX"
    （总分位于输出末尾，取最后可避免误抓正文中的复述）。
    """
    if not text:
        return 0
    match = _SCORE_HEADING_PATTERN.search(text)
    if match:
        score = int(match.group(1))
        return score if 0 <= score <= 100 else 0
    matches = _SCORE_PATTERN.findall(text)
    if not matches:
        # 记录无法解析的情况，便于调试
        logger.warning(f"无法从 LLM 输出中解析总分，原始内容末 200 字: ...{text[-200:]}")
        return 0
    score = int(matches[-1])
    return score if 0 <= score <= 100 else 0


def parse_dimension_scores(text: str) -> List[tuple]:
    """解析评分明细各维度分，返回 [(维度名, 得分, 满分)]

    得分超出该维度满分时按满分截断，避免模型给出越界分数。
    """
    if not text:
        return []
    results = []
    for m in _DIMENSION_LINE_PATTERN.finditer(text):
        name = m.group(1).strip()
        max_score = int(m.group(2))
        score = min(float(m.group(3)), float(max_score))
        results.append((name, score, max_score))
    return results


def validate_score(text: str, parsed_total: int) -> int:
    """用评分明细之和校验总分，明细解析充分时以重算值为准

    LLM 的加法经常出错，且不同模型出错方式不同；以明细重算可消除
    算术误差和总分误抓，是跨模型一致性的最后一道防线。
    """
    dimensions = parse_dimension_scores(text)
    # 明细维度过少视为解析不充分，直接信任原总分
    if len(dimensions) < 4:
        return parsed_total
    recomputed = max(0, min(100, round(sum(s for _, s, _ in dimensions))))
    if recomputed != parsed_total:
        logger.warning(
            f"总分校验不一致: LLM 输出 {parsed_total} 分，"
            f"明细重算 {recomputed} 分，以重算为准"
        )
    return recomputed


def parse_work_summary(text: str, top_n: int = 5) -> List[str]:
    """从 LLM 输出中提取工作总结条目列表"""
    if not text:
        return []
    block_match = _WORK_HEADER_PATTERN.search(text)
    if not block_match:
        return []
    block = block_match.group(1)
    items = [m.group(1).strip() for m in _WORK_ITEM_PATTERN.finditer(block)]
    items = [it for it in items if it]
    return items[:top_n]


def parse_review_summary(text: str) -> str:
    """从 LLM 输出中提取评分简述段落（fallback：截断前 200 字）"""
    if not text:
        return ""
    match = _REVIEW_SUMMARY_PATTERN.search(text)
    if match:
        summary = match.group(1).strip()
        # 取第一段（双换行分隔）
        return summary.split("\n\n")[0].strip()[:200]
    return text[:200]


# ── Prompt 构造 ───────────────────────────────────────
def build_system_prompt(
    author_name: str,
    top_n: int = 5,
    custom_template: Optional[str] = None,
) -> str:
    """构造日度能效评分系统提示词

    Args:
        author_name: 员工姓名
        top_n: 工作总结条目上限
        custom_template: 自定义提示词模板（可选）

    Returns:
        格式化后的系统提示词
    """
    return get_efficiency_template(
        author_name=author_name,
        top_n=top_n,
        custom_template=custom_template,
    )


def build_user_prompt(author_name: str, commits_text: str,
                       diffs_text: str, top_n: int = 5) -> str:
    return EFFICIENCY_USER_PROMPT.format(
        author_name=author_name,
        commits_text=commits_text or "(无)",
        diffs_text=diffs_text or "(无)",
        top_n=top_n,
    )


# ── 月度 Prompt 构造 ───────────────────────────────────
def build_monthly_system_prompt(author_name: str, year_month: str,
                                 top_n: int = 10,
                                 custom_template: Optional[str] = None) -> str:
    """构造月度能效汇总系统提示词

    Args:
        author_name: 员工姓名
        year_month: 年月（如 2026-01）
        top_n: 工作总结条目上限
        custom_template: 自定义提示词模板（可选）

    Returns:
        格式化后的系统提示词
    """
    return get_monthly_template(
        author_name=author_name,
        year_month=year_month,
        top_n=top_n,
        custom_template=custom_template,
    )


def build_monthly_user_prompt(author_name: str, year_month: str,
                               active_days: int, commits_count: int,
                               additions: int, deletions: int,
                               projects: str, daily_scores_summary: str,
                               top_n: int = 10) -> str:
    return EFFICIENCY_MONTHLY_USER_PROMPT.format(
        author_name=author_name, year_month=year_month,
        active_days=active_days, commits_count=commits_count,
        additions=additions, deletions=deletions,
        projects=projects, daily_scores_summary=daily_scores_summary,
        top_n=top_n,
    )


# ── LLM 调用 ──────────────────────────────────────────
def call_llm(
    *,
    api_url: str,
    api_key: str,
    model: str,
    author_name: str,
    commits_text: str,
    diffs: List[str],
    top_n: int = 5,
    max_tokens: int = 4096,
    temperature: float = 0.0,
    timeout: int = 240,
    max_retries: int = 3,
    retry_delay: int = 10,
    review_max_tokens: int = 10000,
    custom_prompt_template: Optional[str] = None,
    enable_thinking: bool = False,
) -> Optional[LLMResult]:
    """同步调用 LLM，返回原始 markdown 文本和 usage；失败返回 None

    Args:
        diffs: 按文件分隔的 diff 列表，每项格式 "--- {path} ---\n{diff}"
        custom_prompt_template: 自定义提示词模板（可选）
    """
    import time

    diffs_text = truncate_diffs_by_files(diffs, review_max_tokens)
    commits_text = truncate_text(commits_text, review_max_tokens // 5)

    messages = [
        {"role": "system", "content": build_system_prompt(
            author_name=author_name,
            top_n=top_n,
            custom_template=custom_prompt_template,
        )},
        {"role": "user", "content": build_user_prompt(
            author_name=author_name,
            commits_text=commits_text,
            diffs_text=diffs_text,
            top_n=top_n,
        )},
    ]

    for attempt in range(max_retries):
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(
                    api_url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        **build_thinking(api_url, enable_thinking),
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                content = (data.get("choices", [{}])[0]
                              .get("message", {})
                              .get("content"))
                usage = parse_usage(data, model)
                if content:
                    return LLMResult(content=content, usage=usage)
                logger.warning("LLM 返回空内容")
                return None
        except httpx.TimeoutException:
            logger.warning(
                f"LLM 请求超时 (尝试 {attempt + 1}/{max_retries}, "
                f"超时上限 {timeout}s, 输入 {len(diffs_text)} 字符, "
                f"thinking={'on' if enable_thinking else 'off'})"
            )
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
        except httpx.HTTPStatusError as e:
            logger.error(f"LLM 请求失败: {e.response.status_code}")
            return None
        except Exception as e:
            logger.error(f"LLM 请求异常: {type(e).__name__}: {e}")
            return None

    logger.error("达到最大重试次数")
    return None


# ── LLM 兜底解析 ────────────────────────────────────────
_LLM_PARSE_PROMPT = """请从以下文本中提取结构化信息，严格按照 JSON 格式返回。

文本内容：
{text}

请提取以下字段并返回 JSON：
{{
    "score": 0-100的整数（总分），
    "review_summary": "评分简述（1-2句话，200字以内）",
    "work_summary": ["工作内容1", "工作内容2", ...]（最多{top_n}条）
}}

注意：
1. 如果某个字段无法从文本中提取，使用默认值：score=0，review_summary=""，work_summary=[]
2. 只返回 JSON，不要有其他内容
3. score 必须是 0-100 的整数"""


def parse_with_llm(
    raw_text: str,
    *,
    api_url: str,
    api_key: str,
    model: str,
    top_n: int = 5,
    timeout: int = 60,
) -> Dict[str, object]:
    """使用 LLM 兜底解析非标准格式的输出

    当正则解析失败时，调用此函数让 LLM 从原始文本中提取结构化信息。

    Args:
        raw_text: LLM 原始输出文本
        api_url: LLM API 地址
        api_key: API 密钥
        model: 模型名称
        top_n: 工作总结条目上限
        timeout: 请求超时时间

    Returns:
        解析结果字典，包含 score/review_summary/work_summary/usage，
        失败返回空字典
    """
    import json as _json

    prompt = _LLM_PARSE_PROMPT.format(text=raw_text[:3000], top_n=top_n)

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                api_url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "你是一个数据提取助手，只返回 JSON 格式的结果。"},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.0,
                    "max_tokens": 1000,
                    # 解析任务无需思考，强制关闭以降低耗时
                    **build_thinking(api_url, False),
                },
            )
            resp.raise_for_status()
            data = resp.json()
            content = (data.get("choices", [{}])[0]
                          .get("message", {})
                          .get("content", ""))

            # 解析本次调用的 usage
            usage = parse_usage(data, model)

            if not content:
                logger.warning("LLM 解析返回空内容")
                return {"usage": usage}

            # 提取 JSON（兼容 markdown 代码块）
            json_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", content)
            json_str = json_match.group(1).strip() if json_match else content.strip()

            result = _json.loads(json_str)

            # 验证并修正返回值
            score = int(result.get("score", 0))
            if not (0 <= score <= 100):
                score = 0

            review_summary = str(result.get("review_summary", ""))[:200]

            work_summary = result.get("work_summary", [])
            if not isinstance(work_summary, list):
                work_summary = []
            work_summary = [str(w).strip() for w in work_summary if w][:top_n]

            logger.info(f"LLM 兜底解析成功: score={score}, work_items={len(work_summary)}")
            return {
                "score": score,
                "review_summary": review_summary,
                "work_summary": work_summary,
                "usage": usage,
            }

    except _json.JSONDecodeError as e:
        logger.warning(f"LLM 解析结果 JSON 解析失败: {e}")
        return {}
    except Exception as e:
        logger.error(f"LLM 兜底解析异常: {type(e).__name__}: {e}")
        return {}


def call_and_parse(
    *,
    api_url: str,
    api_key: str,
    model: str,
    author_name: str,
    commits_text: str,
    diffs: List[str],
    top_n: int = 5,
    enable_llm_fallback: bool = True,
    **llm_kwargs,
) -> Dict[str, object]:
    """便捷封装：调用 LLM 并解析所有字段

    Args:
        diffs: 按文件分隔的 diff 列表，每项格式 "--- {path} ---\n{diff}"
        enable_llm_fallback: 正则解析失败时是否启用 LLM 兜底解析（默认开启）

    返回字典:
        {
            "raw": str | None,        # 原始输出
            "score": int,             # 0-100
            "grade": str | None,
            "work_summary": list[str],
            "review_summary": str,
            "success": bool,
            "parse_method": str,      # 解析方法："regex" 或 "llm_fallback"
        }
    """
    raw_result = call_llm(
        api_url=api_url, api_key=api_key, model=model,
        author_name=author_name, commits_text=commits_text,
        diffs=diffs, top_n=top_n, **llm_kwargs,
    )
    usage = None
    if isinstance(raw_result, LLMResult):
        raw = raw_result.content
        usage = raw_result.usage
    else:
        raw = raw_result

    if raw is None:
        return {
            "raw": None, "score": 0, "grade": None,
            "work_summary": [], "review_summary": "",
            "success": False, "usage": None, "parse_method": "failed",
        }

    # 记录 LLM 原始输出，便于调试解析问题
    logger.debug(f"LLM 原始输出 [{author_name}]: {raw[:500]}...")

    # 正则解析
    score = parse_score(raw)
    score = validate_score(raw, score)
    work_summary = parse_work_summary(raw, top_n=top_n)
    review_summary = parse_review_summary(raw)

    # 检测解析质量
    parse_failed = (score == 0 or len(work_summary) == 0)

    if parse_failed and enable_llm_fallback:
        logger.info(f"正则解析不完整 [{author_name}]，启用 LLM 兜底解析")

        fallback_result = parse_with_llm(
            raw,
            api_url=api_url,
            api_key=api_key,
            model=model,
            top_n=top_n,
            timeout=llm_kwargs.get("timeout", 60),
        )

        if fallback_result:
            # 使用 LLM 解析结果补充正则解析失败的字段
            if score == 0 and fallback_result.get("score", 0) > 0:
                score = fallback_result["score"]
                logger.info(f"LLM 兜底解析补充 score: {score}")

            if not work_summary and fallback_result.get("work_summary"):
                work_summary = fallback_result["work_summary"]
                logger.info(f"LLM 兜底解析补充 work_summary: {len(work_summary)} 条")

            if not review_summary and fallback_result.get("review_summary"):
                review_summary = fallback_result["review_summary"]
                logger.info("LLM 兜底解析补充 review_summary")

            # 合并兜底解析的 usage，避免 token 统计遗漏
            fallback_usage = fallback_result.get("usage")
            if fallback_usage:
                usage = _merge_token_usages([usage, fallback_usage])

            parse_method = "llm_fallback"
        else:
            logger.warning(f"LLM 兜底解析也失败 [{author_name}]")
            parse_method = "regex_partial"
    else:
        parse_method = "regex"

    if score == 0:
        logger.warning(f"评分解析失败 [{author_name}]，LLM 输出可能格式不符")

    return {
        "raw": raw,
        "score": score,
        "grade": map_score_to_grade(score) if score > 0 else None,
        "work_summary": work_summary,
        "review_summary": review_summary,
        "success": True,
        "usage": usage,
        "parse_method": parse_method,
    }


# ── 多次采样取中位数 ────────────────────────────────────
def _median_int(scores: List[int]) -> int:
    """取中位数并四舍五入为整数（偶数个取中间两数均值）"""
    s = sorted(scores)
    n = len(s)
    if n % 2 == 1:
        return s[n // 2]
    return round((s[n // 2 - 1] + s[n // 2]) / 2)


def _merge_token_usages(usages: List[Any]) -> Optional[TokenUsage]:
    """累加多次调用的 token 用量，便于按总量记账"""
    valid = [u for u in usages if u is not None]
    if not valid:
        return None
    return TokenUsage(
        model=valid[0].model,
        prompt_tokens=sum(u.prompt_tokens for u in valid),
        completion_tokens=sum(u.completion_tokens for u in valid),
        total_tokens=sum(u.total_tokens for u in valid),
    )


def call_and_parse_samples(
    *,
    samples: int = 1,
    **call_kwargs,
) -> Dict[str, object]:
    """多次采样评分取中位数，抑制单次评分的高方差噪声。

    实测同一模型对同一提交反复评分仍波动 8~16 分（temperature=0），
    多次采样取中位数是目前唯一可靠的降噪手段。

    samples=1 时等价于 call_and_parse（向后兼容）。多次中失败的采样被跳过；
    全部失败时返回失败 dict。

    返回结构与 call_and_parse 一致，额外含：
    - scores: 各次成功采样的分数列表（落库用于审计波动）
    - score_range: 极差（max-min），反映本次评分波动幅度
    score/grade 取中位数；raw/review_summary/work_summary 取最接近中位数的代表采样。
    """
    samples = max(1, int(samples))
    if samples == 1:
        result = call_and_parse(**call_kwargs)
        result.setdefault("scores", [result["score"]] if result["success"] else [])
        result.setdefault("score_range", 0)
        return result

    results: List[Dict[str, object]] = []
    for _ in range(samples):
        r = call_and_parse(**call_kwargs)
        if r.get("success"):
            results.append(r)

    if not results:
        return {
            "raw": None, "score": 0, "grade": None,
            "work_summary": [], "review_summary": "",
            "success": False, "usage": None,
            "scores": [], "score_range": 0, "parse_method": "failed",
        }

    results.sort(key=lambda r: cast(int, r["score"]))
    scores = [cast(int, r["score"]) for r in results]
    median_score = _median_int(scores)
    # 代表采样：分数最接近中位数的那次，其 raw/summary 作为最终展示
    representative = min(results, key=lambda r: abs(cast(int, r["score"]) - median_score))

    # 收集所有使用的解析方法
    parse_methods = set(r.get("parse_method", "unknown") for r in results)
    parse_method = "mixed" if len(parse_methods) > 1 else (parse_methods.pop() if parse_methods else "unknown")

    return {
        "raw": representative["raw"],
        "score": median_score,
        "grade": map_score_to_grade(median_score),
        "work_summary": representative["work_summary"],
        "review_summary": representative["review_summary"],
        "success": True,
        "usage": _merge_token_usages([r.get("usage") for r in results]),
        "scores": scores,
        "score_range": max(scores) - min(scores),
        "parse_method": parse_method,
    }


# ── 月度 LLM 调用 ──────────────────────────────────────
def call_monthly_llm(
    *,
    api_url: str,
    api_key: str,
    model: str,
    author_name: str,
    year_month: str,
    active_days: int,
    commits_count: int,
    additions: int,
    deletions: int,
    projects: str,
    daily_scores_summary: str,
    top_n: int = 10,
    max_tokens: int = 4096,
    temperature: float = 0.0,
    timeout: int = 240,
    max_retries: int = 3,
    retry_delay: int = 10,
    custom_prompt_template: Optional[str] = None,
    enable_thinking: bool = False,
) -> Optional[str]:
    """同步调用 LLM 生成月度总结，返回原始 markdown 文本

    Args:
        custom_prompt_template: 自定义月度提示词模板（可选）
    """
    import time

    messages = [
        {"role": "system", "content": build_monthly_system_prompt(
            author_name=author_name, year_month=year_month, top_n=top_n,
            custom_template=custom_prompt_template,
        )},
        {"role": "user", "content": build_monthly_user_prompt(
            author_name=author_name, year_month=year_month,
            active_days=active_days, commits_count=commits_count,
            additions=additions, deletions=deletions,
            projects=projects, daily_scores_summary=daily_scores_summary,
            top_n=top_n,
        )},
    ]

    for attempt in range(max_retries):
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(
                    api_url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        **build_thinking(api_url, enable_thinking),
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                content = (data.get("choices", [{}])[0]
                              .get("message", {})
                              .get("content"))
                if content:
                    return content
                logger.warning("月度 LLM 返回空内容")
                return None
        except httpx.TimeoutException:
            logger.warning(
                f"月度 LLM 请求超时 (尝试 {attempt + 1}/{max_retries}, "
                f"超时上限 {timeout}s, thinking={'on' if enable_thinking else 'off'})"
            )
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
        except httpx.HTTPStatusError as e:
            logger.error(f"月度 LLM 请求失败: {e.response.status_code}")
            return None
        except Exception as e:
            logger.error(f"月度 LLM 请求异常: {type(e).__name__}: {e}")
            return None

    logger.error("月度 LLM 达到最大重试次数")
    return None


def call_and_parse_monthly(
    *,
    api_url: str,
    api_key: str,
    model: str,
    author_name: str,
    year_month: str,
    active_days: int,
    commits_count: int,
    additions: int,
    deletions: int,
    projects: str,
    daily_scores_summary: str,
    top_n: int = 10,
    **llm_kwargs,
) -> Dict[str, object]:
    """调用月度 LLM 并解析结果"""
    raw = call_monthly_llm(
        api_url=api_url, api_key=api_key, model=model,
        author_name=author_name, year_month=year_month,
        active_days=active_days, commits_count=commits_count,
        additions=additions, deletions=deletions,
        projects=projects, daily_scores_summary=daily_scores_summary,
        top_n=top_n, **llm_kwargs,
    )
    if raw is None:
        return {
            "raw": None, "score": 0, "grade": None,
            "work_summary": [], "review_summary": "",
            "success": False,
        }

    logger.debug(f"月度 LLM 原始输出 [{author_name}/{year_month}]: {raw[:500]}...")

    score = parse_score(raw)
    score = validate_score(raw, score)
    if score == 0:
        logger.warning(f"月度评分解析失败 [{author_name}/{year_month}]")

    return {
        "raw": raw,
        "score": score,
        "grade": map_score_to_grade(score) if score > 0 else None,
        "work_summary": parse_work_summary(raw, top_n=top_n),
        "review_summary": parse_review_summary(raw),
        "success": True,
    }
