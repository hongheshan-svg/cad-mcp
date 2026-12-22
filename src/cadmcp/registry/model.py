"""能力库条目的公共定义。各类条目共用这些元数据，检索和审批状态只看这里。"""
from __future__ import annotations

import re

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Kind = Literal["method", "module", "card", "data", "case"]
# 设计项目的阶段，用来按当前进度推送条目。
Stage = Literal["intake", "requirements", "stations", "concept", "detail", "build", "review"]
Status = Literal["draft", "approved", "retired"]
Effect = Literal["read", "workspace", "cad"]  # read 只计算，workspace 写工作区，cad 驱动 CAD


# 整个署名就是 AI 或模型名（可带版本号）时拒绝；只含这些字样的真人姓名不受影响。
_MACHINE = re.compile(
    r"(?:(?:the|an?)\s*)?(?:(?:ai|a\.i\.|llm|assistant|agent|copilot|bot|model|人工智能|大模型|模型|助手|智能体|自动)"
    r"|(?:(?:anthropic|openai|google)[\s/-]*)?(?:claude|chatgpt|gpt|codex|gemini|llama|qwen|deepseek|kimi|glm|mistral"
    r"|opus|sonnet|haiku|fable|通义千问|文心一言|豆包)(?:[\s._/-]*(?:\d[\w.]*|opus|sonnet|haiku|fable|code|mini|pro|max|turbo))*)"
    r"(?:[\s_-]*(?:ai|assistant|agent|model|bot|助手|模型))*", re.IGNORECASE)


def _not_a_person(name: str) -> bool:
    text = name.strip()
    return not text or bool(_MACHINE.fullmatch(text))


class Entry(BaseModel):
    """一条能力的元数据。正文、输入模型和函数由各类条目自己保存。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^(method|module|card|data|case)/[a-z0-9]+(-[a-z0-9]+)*$")
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1, max_length=200)
    # 条件表达式，见 expr.evaluate_condition。缺少变量时结果为未知，不当作满足。
    applies_when: list[str] = []
    excludes_when: list[str] = []
    stages: list[Stage] = []
    functions: list[str] = []  # 机械功能，如 push、clamp、support
    tags: list[str] = []
    related: list[str] = []  # 其他条目的 id
    rules: list[str] = []  # 相关的规则号，如 A008，规则报错时据此推送
    source: str = Field(min_length=1)  # 出处：标准号、文档章节或代码路径
    scope: Literal["general", "company", "project"] = "general"
    status: Status = "draft"
    approved_by: str | None = None
    stability: Literal["experimental", "stable"] = "experimental"

    @property
    def kind(self) -> Kind:
        return self.id.split("/", 1)[0]  # type: ignore[return-value]

    @model_validator(mode="after")
    def _signed(self) -> Entry:
        # 审批必须署名，AI 不能只改一个状态字段就算已审。
        if (self.status == "approved") != bool(self.approved_by):
            raise ValueError("status=approved 与 approved_by 必须同时出现")
        if self.approved_by is not None and _not_a_person(self.approved_by):
            raise ValueError("approved_by 须填审批人姓名，不能为空白、AI 或模型名")
        return self


@dataclass(frozen=True)
class Method:
    """可执行的方法。input_model 严格校验输入，run 返回可序列化的字典。"""

    entry: Entry
    input_model: type[BaseModel]
    run: Callable[[Any], dict[str, Any]]
    effect: Effect = "read"
    example: dict[str, Any] | None = None

    def schema(self) -> dict[str, Any]:
        return self.input_model.model_json_schema()


def digest(value: Any) -> str:
    """规范化 JSON 的 SHA-256。上下游对象据此判断是否过期。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()
