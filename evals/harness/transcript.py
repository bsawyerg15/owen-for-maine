"""Read an agent run's messages: the tool calls it made and what each one returned.

Graders and probes judge what the agent actually did and saw (these), never what it says it did.
"""
import dataclasses
import json

from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage


def tool_calls(messages):
    """Every ToolUseBlock, in order: .id, .name, .input."""
    return [b for m in messages if isinstance(m, AssistantMessage) for b in m.content if isinstance(b, ToolUseBlock)]


def _text(content):
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [] if isinstance(part, dict))


def tool_results(messages):
    """{tool_use_id: (is_error, text)} for every tool result."""
    results = {}
    for m in messages:
        if isinstance(m, UserMessage) and isinstance(m.content, list):
            for b in m.content:
                if isinstance(b, ToolResultBlock):
                    results[b.tool_use_id] = (bool(b.is_error), _text(b.content))
    return results


def to_json(messages):
    """The messages as JSON, for saving a transcript next to the results."""
    records = [{"type": type(m).__name__, **(dataclasses.asdict(m) if dataclasses.is_dataclass(m) else {"value": m})}
               for m in messages]
    return json.dumps(records, indent=1, default=str)
