"""配置校验与模型错误翻译：把"看起来像 400 的玄学问题"定位到具体配置项。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sandbox_agent.config import Settings
from sandbox_agent.errors import explain_model_error

VLLM_CONTEXT_ERROR = (
    "Error code: 400 - {'error': {'message': \"This model's maximum context length is 262144 tokens. "
    "However, you requested 262144 output tokens and your prompt contains 4529 characters "
    "(more than 0 characters, which is the upper bound for 0 input tokens).\", 'code': 400}}"
)


def test_rejects_max_tokens_larger_than_context_window() -> None:
    """把 max_tokens 当成上下文长度是高频误解，必须在启动时拦住。"""
    with pytest.raises(ValidationError) as excinfo:
        Settings(max_tokens=262144)
    assert "max_tokens" in str(excinfo.value)


def test_accepts_sane_output_budget() -> None:
    assert Settings(max_tokens=4096).max_tokens == 4096


def test_explains_context_length_error() -> None:
    hint = explain_model_error(RuntimeError(VLLM_CONTEXT_ERROR))
    assert hint is not None
    assert "MAX_TOKENS" in hint
    assert "不是上下文长度" in hint


def test_explains_auth_and_model_errors() -> None:
    assert "鉴权" in (explain_model_error(RuntimeError("Error code: 401 - invalid api key")) or "")
    assert "模型名" in (explain_model_error(RuntimeError("Error code: 404 - model not found")) or "")


def test_unknown_error_returns_none() -> None:
    assert explain_model_error(RuntimeError("something unexpected")) is None


def test_container_404_is_not_explained_as_model_error() -> None:
    """docker.errors.NotFound 的文本也含 404，不能因此让用户去查模型配置。"""
    exc = RuntimeError(
        "404 Client Error for http+docker://localnpipe/v1.56/containers/abc/exec: "
        'Not Found ("No such container: abc")'
    )
    hint = explain_model_error(exc) or ""
    assert "模型名" not in hint
    assert "容器" in hint


def test_real_docker_not_found_is_recognized_by_type() -> None:
    from docker.errors import NotFound

    hint = explain_model_error(NotFound('Not Found ("No such container: abc")')) or ""
    assert "模型名" not in hint
    assert "容器" in hint
