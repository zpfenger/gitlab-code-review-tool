"""LLM 请求体公共参数构造。"""


def build_thinking(api_url: str, enable_thinking: bool) -> dict:
    """构造深度思考开关参数。

    仅火山方舟支持 thinking 字段，其它 OpenAI 兼容端点传了会 400，
    因此按 api_url 判断是否下发。方舟 doubao-seed-2-1 系列默认开启思考，
    关闭后单次请求耗时可从 ~100s 回落到 ~30s。
    """
    if "volces.com" not in (api_url or ""):
        return {}
    return {"thinking": {"type": "enabled" if enable_thinking else "disabled"}}
