"""Configuration for agent execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

SystemPrompt = str | List[Dict[str, Any]]

@dataclass
class AgentConfig:
    """Configuration for agent behavior."""

    agent_id: str
    system_prompt: SystemPrompt
    max_steps: int = 30
    max_tokens: int = 4096
    temperature: float = 1.0
    skills_enabled: bool = True
    prompt_caching_enabled: bool = True
    streaming_enabled: bool = True
    max_parallel_tools: int = 8
    # The companion summarizes a conversation's board after a turn that leaves
    # this many tokens on it since its last summary, before the next message
    # starts. 0 turns compaction off. Other agents do not compact: a request they run outside
    # a conversation starts from its system prompt and message.
    compaction_token_threshold: int = 500_000
    # A tool result longer than this is saved whole to a file in the agent's
    # sandbox folder, and the model gets a note with its size and path to read
    # it with run_code; without a sandbox the model gets the whole result. The
    # event log keeps the full result either way.
    tool_result_context_chars: int = 20_000
    compaction_temperature: float = 0.0
    # Sent with every model call of the agent, e.g. {"thinking_level": "low"}
    # for Gemini. Options are provider-specific: OpenAI, Anthropic and the
    # open-model providers pass keys they don't handle to their API.
    provider_options: Dict[str, Any] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate configuration."""
        if not self.agent_id:
            raise ValueError("agent_id is required")
        if isinstance(self.system_prompt, str):
            if not self.system_prompt:
                raise ValueError("system_prompt is required")
        elif not self.system_prompt:
            raise ValueError("system_prompt is required")
        if self.max_steps <= 0:
            raise ValueError("max_steps must be positive")
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if self.max_parallel_tools < 1:
            raise ValueError("max_parallel_tools must be >= 1")
        if self.compaction_token_threshold < 0:
            raise ValueError("compaction_token_threshold must be >= 0")
        if self.tool_result_context_chars < 1000:
            raise ValueError("tool_result_context_chars must be at least 1000")
