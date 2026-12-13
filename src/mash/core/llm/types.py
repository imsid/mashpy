"""Provider-agnostic LLM request/response models."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..config import SystemPrompt


@dataclass
class LLMContentBlock:
    """Normalized content block used by the Mash runtime."""

    type: str
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Convert block to a plain dictionary."""
        return {"type": self.type, **self.data}

    @classmethod
    def text(cls, text: str) -> "LLMContentBlock":
        return cls(type="text", data={"text": text})

    @classmethod
    def tool_call(
        cls,
        *,
        tool_call_id: str,
        name: str,
        arguments: Dict[str, Any],
        signature: Optional[str] = None,
    ) -> "LLMContentBlock":
        data: Dict[str, Any] = {
            "id": tool_call_id,
            "name": name,
            "arguments": arguments,
        }
        # Provider-specific opaque token that must survive round-trips. Gemini
        # stamps every function_call with a signature the backend validates when
        # the call is replayed in history; other providers leave it unset.
        if signature is not None:
            data["signature"] = signature
        return cls(type="tool_call", data=data)

    @classmethod
    def reasoning(
        cls,
        *,
        item_id: str,
        summary: List[Dict[str, Any]],
        encrypted_content: Optional[str] = None,
    ) -> "LLMContentBlock":
        data: Dict[str, Any] = {"id": item_id, "summary": summary}
        if encrypted_content is not None:
            data["encrypted_content"] = encrypted_content
        return cls(type="reasoning", data=data)

    @classmethod
    def tool_result(
        cls,
        *,
        tool_call_id: str,
        content: str,
        is_error: bool = False,
        images: Optional[List[Dict[str, str]]] = None,
    ) -> "LLMContentBlock":
        data: Dict[str, Any] = {
            "tool_call_id": tool_call_id,
            "content": content,
            "is_error": is_error,
        }
        if images:
            data["images"] = list(images)
        return cls(type="tool_result", data=data)


@dataclass
class LLMMessage:
    """Normalized message for provider adapters."""

    role: str
    content: List[LLMContentBlock]
    tool_call_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "role": self.role,
            "content": [block.to_dict() for block in self.content],
        }
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        if self.metadata:
            data["metadata"] = self.metadata.copy()
        return data


@dataclass
class LLMToolDefinition:
    """Normalized tool definition."""

    name: str
    description: str
    parameters_json_schema: Dict[str, Any]
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_debug_dict(self) -> Dict[str, Any]:
        """Convert to a debug-friendly dictionary."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters_json_schema": self.parameters_json_schema,
            **self.metadata,
        }


@dataclass
class LLMTokenUsage:
    """Normalized token usage."""

    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None
    # The context the call read and wrote: all of its input, cached included,
    # plus its output. Providers differ in whether input_tokens counts cached
    # input (Anthropic's does not), so each provider sets this itself.
    context_tokens: Optional[int] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


def token_sum(*values: Optional[int]) -> Optional[int]:
    """The sum of the counts given, or None when the first two are missing."""
    if values[0] is None or values[1] is None:
        return None
    return sum(int(value or 0) for value in values)


@dataclass
class LLMRequest:
    """Normalized LLM request."""

    model: str
    system: SystemPrompt
    messages: List[LLMMessage]
    tools: List[LLMToolDefinition]
    max_tokens: int
    temperature: float = 1.0
    use_prompt_caching: bool = True
    streaming: bool = False
    provider_options: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResponse:
    """Normalized LLM response."""

    text: str
    tool_calls: List[Any]
    content_blocks: List[LLMContentBlock]
    thought_summary: str
    stop_reason: Optional[str] = None
    usage: Optional[LLMTokenUsage] = None
    provider_response: Any = None
    # ``finish_status``: how the provider said the call ended, in its own words
    # (Gemini's interaction status, OpenAI's response status, a Chat
    # Completions ``finish_reason``, Anthropic's ``stop_reason``).
    provider_metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMCapabilities:
    """Optional provider capabilities beyond the core contract.

    The ``native_tool_calling``/``structured_output``/``prompt_caching``/
    ``reasoning_content`` flags describe how much of the harness a model can
    support natively. They exist primarily for open-source models served over
    the Chat Completions wire (:class:`OSSCompatibleProvider`), which branches
    on them; the frontier adapters leave them at their defaults.
    """

    beta_flags: bool = False
    reasoning_controls: bool = False
    server_tools: bool = False
    streaming: bool = False
    native_tool_calling: bool = True
    structured_output: bool = False
    prompt_caching: bool = False
    reasoning_content: bool = False


def tool_result_images(message: "LLMMessage") -> List[Dict[str, str]]:
    """Every image the tool results in ``message`` carry, in order."""
    return [
        image
        for block in message.content
        if block.type == "tool_result"
        for image in block.data.get("images") or []
    ]


def coerce_content_blocks(content: str | List[Dict[str, Any]]) -> List[LLMContentBlock]:
    """Normalize stored message content into runtime blocks."""
    if isinstance(content, str):
        return [LLMContentBlock.text(content)]

    blocks: List[LLMContentBlock] = []
    for block in content:
        if not isinstance(block, dict):
            blocks.append(LLMContentBlock(type="text", data={"text": str(block)}))
            continue

        block_type = str(block.get("type", "text"))
        payload = {k: v for k, v in block.items() if k != "type"}

        if block_type == "tool_use":
            block_type = "tool_call"
            payload = {
                "id": payload.get("id"),
                "name": payload.get("name"),
                "arguments": payload.get("input", {}),
            }
        elif block_type == "tool_result":
            images = payload.get("images")
            payload = {
                "tool_call_id": payload.get("tool_call_id", payload.get("tool_use_id")),
                "content": payload.get("content", ""),
                "is_error": payload.get("is_error", False),
            }
            if images:
                payload["images"] = list(images)
        elif block_type == "reasoning":
            payload = {
                "id": payload.get("id", ""),
                "summary": payload.get("summary", []),
                **(
                    {"encrypted_content": payload["encrypted_content"]}
                    if "encrypted_content" in payload
                    else {}
                ),
            }

        blocks.append(LLMContentBlock(type=block_type, data=payload))
    return blocks
