"""Transversal aspect: agent provider runtimes.

Provider-neutral contracts: the session feature depends on the `AgentRuntime` protocol, on the
domain events built here, and on the `PROVIDERS` factory — never on a vendor
SDK. `claude_agent_sdk` is imported **only** by the Claude adapters in this module, and a second provider's SDK
must be confined to its own adapter exactly the same way.

Adding a provider:

1. Implement the `AgentRuntime` protocol in a new class in this module.
2. The adapter owns all vendor state — subprocess, HTTP session, and its own conversation history
   when the vendor SDK is stateless: `send(text, images)` must work N times on a live runtime.
3. Emit the required domain events (`session.status`, `message.user`, `assistant.message`,
   `tool.use`, `tool.result`, `turn.result`, `error`) and only the optional ones the adapter's
   `AgentCapabilities` declares. Absence of an optional event is compliance, not a bug. Images the
   agent produces (generated, captured or returned by a tool) are stored with `images.save*` and
   travel only as metadata on `tool.result.images`; a native image generator reports itself as the
   `ImageGeneration` tool, so it renders as a generation card from `tool.use` to `tool.result`.
4. `interrupt()` may be a no-op when the `interrupt` capability is `False`.
5. A broken transport costs at most the running turn: `recover()` reconnects keeping the
   conversation, and a long-lived stream recovers itself before it reports `failed`.
6. `trace_sources()` names where the provider's native session log lives (`traces.TraceSource`), so
   the Trace tab reads it; it is cheap and may return `[]` before the conversation exists.
7. The `answer` classmethod runs one standalone headless turn outside any session (AI visibility runs):
   web search and fetch only where the vendor has them, every other tool off, nothing kept.
8. Register a `ProviderDescriptor` in `PROVIDERS`.

A provider may have several adapters (`AdapterDescriptor`): implementations of the same contract
with a different integration technology, e.g. Claude through its SDK or through its CLI. Each one
is a complete `AgentRuntime`; a session picks one when it opens and keeps it. Adding an adapter is
adding its runtime class to the provider's `adapters`; the first one is the default.

Nothing outside this module changes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, Protocol, TypedDict, runtime_checkable
from uuid import UUID, uuid4

# The single import of a vendor SDK in the whole service belongs to the Claude SDK adapter, and a second provider's SDK must stay confined to its own adapter the same way. The Claude CLI adapter imports none: it drives the CLI through `claude_cli`; the Antigravity adapter imports none either: it drives the Antigravity CLI through `antigravity`.
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIJSONDecodeError,
    ConversationResetMessage,
    HookCallback,
    HookContext,
    HookInput,
    HookJSONOutput,
    HookMatcher,
    PermissionResult,
    PermissionResultAllow,
    PermissionResultDeny,
    ProcessError,
    RateLimitEvent,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from mic_sessions.shared import antigravity, claude_cli, opencode
from mic_sessions.shared import images as session_images
from mic_sessions.shared.agent_conduct import conduct_instructions
from mic_sessions.shared.browser import playwright_server
from mic_sessions.shared.definition_execution import (
    definition_api_command as _definition_api_command_impl,
)
from mic_sessions.shared.definition_execution import (
    definition_api_prefix as _definition_api_prefix_impl,
)
from mic_sessions.shared.definition_execution import (
    definition_command_denial as _definition_command_denial,
)
from mic_sessions.shared.env import get_settings
from mic_sessions.shared.images import Image
from mic_sessions.shared.mooi import Credential
from mic_sessions.shared.traces import TraceSource, codex_rollout
from mic_sessions.shared.web import ApiException

LOG = logging.getLogger("sessions")

STATUS_PROVISIONING = "provisioning"
STATUS_READY = "ready"
STATUS_WORKING = "working"
STATUS_WAITING = "waiting"
STATUS_LIMITED = "limited"
STATUS_COMPACTING = "compacting"
STATUS_FAILED = "failed"
STATUS_CLOSED = "closed"

_SUMMARY_LIMIT = 100_000
_COMPACT_SUMMARY_LIMIT = 16_000
_TITLE_LIMIT = 120
_FILE_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit"}
_QUESTION_TOOL = "AskUserQuestion"
_READ_ONLY_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead", "WebSearch", "WebFetch", "Bash"}


def _definition_api_command(command: Any, api_prefix: str | None, workspace: Path | None) -> bool:
    return _definition_api_command_impl(command, api_prefix, workspace)


def _definition_api_prefix(instructions: str) -> str | None:
    return _definition_api_prefix_impl(instructions)
IMAGE_GENERATION_TOOL = "ImageGeneration"
VIEW_IMAGE_TOOL = "ViewImage"
_DENIED_MESSAGE = "The user declined this action"
_KIND_PERMISSION = "permission"
_KIND_QUESTION = "question"
_INTERRUPTED_MESSAGE = "The agent connection was interrupted"
RECOVERABLE_DETAIL = "The agent lost its connection. Reconnect to continue; the workspace and its changes are kept."
_ASIDE_TIMEOUT_SECONDS = 300
_TASK_SUBTYPES = frozenset({"task_started", "task_progress", "task_notification", "task_updated"})
# Both Claude task vocabularies: `task_notification` says `stopped` where `task_updated` says `killed`.
_TASK_STATUSES = {"pending": "started", "running": "working", "completed": "completed",
                  "failed": "failed", "stopped": "interrupted", "killed": "interrupted"}


def _aside_prompt(question: str) -> str:
    """Wraps a side question so the model answers it on its own, outside the main task."""
    return (
        "The user has a quick side question while the main task continues elsewhere. Answer it "
        "directly and concisely from this conversation and what you already know. You cannot use "
        "tools, run commands or change files now; if the answer needs information you do not have, "
        "say so briefly and suggest how to find it. Do not continue the main task.\n\n"
        f"<side_question>\n{question}\n</side_question>"
    )


# A headless one-shot answer (`ProviderDescriptor.answer`): the only tools it may use, where the adapter
# has them, and the neutral guidance it runs with. The prompt itself always travels verbatim.
_RESEARCH_TOOLS = ("WebSearch", "WebFetch")
_ANSWER_INSTRUCTIONS = (
    "Answer the user's question directly and helpfully, as a general-purpose assistant would. Search the "
    "web when current information helps, and give the full URL of every source you rely on. You cannot run "
    "commands or read or change files."
)


def _answer_text(parts: Sequence[str], final: str | None = None) -> str:
    """The answer of a one-shot turn: the provider's final text when it reports one, else every message."""
    text = final.strip() if isinstance(final, str) else ""
    return text or "\n\n".join(part.strip() for part in parts if part and part.strip())


class AgentEvent(TypedDict):
    """One domain event: `type` is an event name and `data` its exact payload."""

    type: str
    data: dict[str, Any]


def session_status(status: str, detail: str | None = None) -> AgentEvent:
    return {"type": "session.status", "data": {"status": status, "detail": detail}}


def message_user(message_id: str, text: str, images: Sequence[Image] = ()) -> AgentEvent:
    return {"type": "message.user", "data": {
        "messageId": message_id, "text": text, "images": [image.payload() for image in images]}}


def assistant_delta(message_id: str, text: str) -> AgentEvent:
    return {"type": "assistant.delta", "data": {"messageId": message_id, "text": text}}


def assistant_message(message_id: str, text: str) -> AgentEvent:
    return {"type": "assistant.message", "data": {"messageId": message_id, "text": text}}


def thinking_delta(message_id: str, text: str) -> AgentEvent:
    return {"type": "thinking.delta", "data": {"messageId": message_id, "text": text}}


def thinking_message(message_id: str, text: str) -> AgentEvent:
    return {"type": "thinking.message", "data": {"messageId": message_id, "text": text}}


def tool_use(tool_use_id: str, name: str, title: str, input_data: dict[str, Any]) -> AgentEvent:
    return {
        "type": "tool.use",
        "data": {"toolUseId": tool_use_id, "name": name, "title": title, "input": input_data},
    }


def tool_result(tool_use_id: str, is_error: bool, summary: str, images: Sequence[Image] = ()) -> AgentEvent:
    data: dict[str, Any] = {"toolUseId": tool_use_id, "isError": is_error, "summary": summary}
    if images:
        data["images"] = [image.payload() for image in images]
    return {"type": "tool.result", "data": data}


def subagent_updated(tool_use_id: str, **fields: Any) -> AgentEvent:
    """The lifecycle of one delegated agent, keyed by the tool call that delegated it. Only fields
    the provider exposed are sent; clients merge them into what they already know."""
    return {"type": "subagent.updated",
            "data": {"toolUseId": tool_use_id, **{key: value for key, value in fields.items() if value is not None}}}


def _with_parent(event: AgentEvent, parent: str | None) -> AgentEvent:
    """Marks an event produced inside a delegated agent, so clients nest it under its delegation
    instead of mixing it with the main agent's turn."""
    if not parent or parent == "root":
        return event
    return {"type": event["type"], "data": {**event["data"], "parentToolUseId": parent}}


def _claude_task_update(task_tools: dict[str, str], subtype: str, data: Mapping[str, Any]) -> AgentEvent | None:
    """Claude reports each delegated agent as a task tied to the `Agent` tool call that started
    it. Tasks of other tools (a background command) share the shape; clients ignore those.
    `task_tools` remembers task id -> delegating call, since later task updates omit the call."""
    task_id = str(data.get("task_id") or "")
    tool_use_id = data.get("tool_use_id") or task_tools.get(task_id)
    if not isinstance(tool_use_id, str) or not tool_use_id:
        return None
    if task_id:
        task_tools[task_id] = tool_use_id
    patch = data.get("patch") if isinstance(data.get("patch"), dict) else {}
    status = {"task_started": "started", "task_progress": "working"}.get(subtype) or _TASK_STATUSES.get(
        str(patch.get("status") or data.get("status") or ""))
    if status is None:
        return None
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    summary = data.get("summary") if subtype == "task_notification" else patch.get("error")
    return subagent_updated(
        tool_use_id, taskId=task_id or None, status=status,
        description=data.get("description") or None,
        lastToolName=data.get("last_tool_name") or None,
        summary=summary if isinstance(summary, str) and summary else None,
        usage={"totalTokens": usage.get("total_tokens"), "toolUses": usage.get("tool_uses"),
               "durationMs": usage.get("duration_ms")} if usage else None,
    )


def permission_request(request_id: str, tool_name: str, title: str, input_data: dict[str, Any]) -> AgentEvent:
    return {
        "type": "permission.request",
        "data": {"requestId": request_id, "toolName": tool_name, "title": title, "input": input_data},
    }


def permission_resolved(request_id: str, decision: str) -> AgentEvent:
    return {"type": "permission.resolved", "data": {"requestId": request_id, "decision": decision}}


def question_request(request_id: str, questions: list[dict[str, Any]]) -> AgentEvent:
    return {"type": "question.request", "data": {"requestId": request_id, "questions": questions}}


def question_resolved(request_id: str, answers: dict[str, Any]) -> AgentEvent:
    return {"type": "question.resolved", "data": {"requestId": request_id, "answers": answers}}


def turn_result(
    terminal_reason: str | None,
    subtype: str | None = None,
    duration_ms: int | None = None,
    cost_usd: float | None = None,
    usage: dict[str, Any] | None = None,
) -> AgentEvent:
    return {
        "type": "turn.result",
        "data": {
            "terminalReason": terminal_reason,
            "subtype": subtype,
            "durationMs": duration_ms,
            "costUsd": cost_usd,
            "usage": usage,
        },
    }


def changes_updated(changes: dict[str, Any]) -> AgentEvent:
    return {"type": "changes.updated", "data": changes}


def session_configuration(model: str, effort: str | None) -> AgentEvent:
    return {"type": "session.configuration", "data": {"model": model, "effort": effort}}


QUOTA_EXHAUSTED = "quota_exhausted"


def agent_error(message: str, *, code: str | None = None, resets_at: float | None = None) -> AgentEvent:
    """`code` is the adapter's structured classification of the provider error; consumers (the factory)
    react to it, never to the message wording. `resetsAt` (epoch seconds) when the provider says it."""
    data: dict[str, Any] = {"message": message}
    if code:
        data["code"] = code
    if resets_at is not None:
        data["resetsAt"] = resets_at
    return {"type": "error", "data": data}


def quota_error(message: str, resets_at: float | None = None) -> AgentEvent:
    """The provider refused the turn because the account ran out of quota (not a transient 429)."""
    return agent_error(message, code=QUOTA_EXHAUSTED, resets_at=resets_at)


def _epoch(value: Any) -> float | None:
    """A provider reset instant as epoch seconds: a number (seconds or milliseconds) or an ISO string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 1e11 else float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


class _ClaudeRejection:
    """Claude's own quota signal: a `rate_limit_event` whose window is `rejected` (and whose overage,
    when offered, is not allowed either). A later `rate_limit` error is quota only while it stands;
    any other 429 is transient and Claude Code retries it itself."""

    def __init__(self) -> None:
        self.rejected = False
        self.resets_at: float | None = None

    def update(self, status: Any, overage_status: Any, resets_at: Any) -> None:
        if status == "rejected" and overage_status not in ("allowed", "allowed_warning"):
            self.rejected, self.resets_at = True, _epoch(resets_at)
        elif status in ("allowed", "allowed_warning"):
            self.rejected, self.resets_at = False, None

    def error(self, error: Any) -> AgentEvent:
        message = f"Provider error: {error}"
        return quota_error(message, self.resets_at) if error == "rate_limit" and self.rejected else agent_error(message)


@dataclass(frozen=True)
class PermissionRequest:
    """The adapter is blocked until the player allows or denies this tool call."""

    request_id: str
    tool_name: str
    title: str
    input: dict[str, Any]


@dataclass(frozen=True)
class QuestionRequest:
    """The adapter is blocked until the player answers the agent's own questions."""

    request_id: str
    questions: list[dict[str, Any]]


Emit = Callable[[str, dict[str, Any]], Awaitable[None]]
"""Publishes one domain event to the session's event log."""

Ask = Callable[[PermissionRequest | QuestionRequest], Awaitable[dict[str, Any]]]
"""Announces to the host that the adapter is now blocked on the player, so the session can move to
`waiting` and expose the pending request. The answer itself does not come back through this call:
it arrives through `resolve(request_id, payload)` on the adapter, because a vendor callback has to
return a vendor-typed result that only the adapter can build. The returned dict is host context and
is empty today."""


@dataclass(frozen=True)
class AgentCapabilities:
    """What a provider can actually do. Everything defaults to `False`, so a new adapter is
    conservative until it opts in and the SPA renders only the affordances it declares."""

    streaming: bool = False
    thinking: bool = False
    permissions: bool = False
    questions: bool = False
    interrupt: bool = False
    editable_tool_input: bool = False
    cost: bool = False
    images: bool = False
    asides: bool = False

    def as_payload(self) -> dict[str, bool]:
        return {
            "streaming": self.streaming,
            "thinking": self.thinking,
            "permissions": self.permissions,
            "questions": self.questions,
            "interrupt": self.interrupt,
            "editableToolInput": self.editable_tool_input,
            "cost": self.cost,
            "images": self.images,
            "asides": self.asides,
        }


@dataclass(frozen=True)
class AgentConfig:
    model: str
    effort: str | None


@runtime_checkable
class AgentRuntime(Protocol):
    """One live agent conversation on one workspace.

    `capabilities` is a class attribute so a runtime instance and its descriptor can never disagree.
    Constructor contract: `(credential, workspace, branch, emit, ask, config, *, instructions="",
    environment=None)`, where `instructions` are session-level guidance the provider adds to its own
    system instructions and `environment` are variables every agent tool command receives.
    """

    capabilities: ClassVar[AgentCapabilities]

    def __init__(
        self,
        credential: Credential,
        workspace: Path,
        branch: str,
        emit: Emit,
        ask: Ask,
        config: AgentConfig,
        *,
        instructions: str = "",
        environment: Mapping[str, str] | None = None,
        read_only: bool = False,
    ) -> None: ...

    @staticmethod
    def configuration() -> dict[str, Any]: ...

    @classmethod
    def configure(cls, model: str | None, effort: str | None) -> AgentConfig: ...

    async def start(self) -> None: ...

    async def send(self, text: str, images: Sequence[Image] = ()) -> None:
        """Start a turn. `images` reach the model only when the `images` capability is declared."""

    async def refresh_usage(self) -> None: ...

    async def set_configuration(self, config: AgentConfig) -> AgentConfig: ...

    async def interrupt(self) -> None: ...

    async def compact(self, instructions: str | None = None) -> None: ...

    async def close(self) -> None: ...

    def trace_sources(self) -> Sequence[TraceSource]:
        """Where this conversation's native session log lives, for the Trace tab. Cheap: called on every
        trace sync. May return `[]` before the conversation exists or after `close()` (which deletes it)."""
        ...

    async def recover(self) -> None:
        """Reconnect after a broken provider transport, keeping the conversation and the workspace:
        only a running turn is lost. Raises when the session cannot continue."""

    async def resolve(self, request_id: str, payload: dict[str, Any]) -> None: ...

    def aside(self, question: str) -> AsyncIterator[str]:
        """Answer a side question from the conversation so far, in chunks, without touching it: no
        tools, no changes and nothing recorded. Runs beside a turn; only with the `asides` capability."""

    @classmethod
    async def answer(cls, credential: Credential, config: AgentConfig, prompt: str, scratch: Path) -> str:
        """One standalone headless turn outside any session: `prompt` verbatim, web search and fetch
        only where the adapter has them, every other tool (files, shell, MCP) off, run in the empty
        private directory `scratch`, which the caller removes. Nothing is resumed, shown or kept."""
        ...


CLAUDE_CAPABILITIES = AgentCapabilities(
    streaming=True,
    thinking=True,
    permissions=False,
    questions=True,
    interrupt=True,
    editable_tool_input=False,
    cost=True,
    images=True,
    asides=True,
)


@dataclass
class _PendingRequest:
    """One in-flight `can_use_tool` call, parked until the player answers it."""

    kind: str
    future: asyncio.Future[dict[str, Any]]


class _InMemoryTranscriptStore:
    """Keeps one runtime's opaque SDK transcript for reconnecting clients."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str | None], list[dict[str, Any]]] = {}
        self._entry_ids: dict[tuple[str, str, str | None], set[str]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _key(key: dict[str, Any]) -> tuple[str, str, str | None]:
        return (str(key["project_key"]), str(key["session_id"]), key.get("subpath"))

    async def append(self, key: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        """Persist SDK blobs in order and de-duplicate retried mirror frames."""
        storage_key = self._key(key)
        async with self._lock:
            stored = self._entries.setdefault(storage_key, [])
            known_ids = self._entry_ids.setdefault(storage_key, set())
            for entry in entries:
                entry_id = entry.get("uuid")
                if isinstance(entry_id, str) and entry_id in known_ids:
                    continue
                # The SDK owns this schema. A shallow copy prevents a caller
                # from mutating the top-level object after append returns.
                stored.append(dict(entry))
                if isinstance(entry_id, str):
                    known_ids.add(entry_id)

    async def load(self, key: dict[str, Any]) -> list[dict[str, Any]] | None:
        async with self._lock:
            entries = self._entries.get(self._key(key))
            return [dict(entry) for entry in entries] if entries else None

    async def forget(self, session_id: str) -> None:
        """Drops a throwaway conversation, such as a side question's fork."""
        async with self._lock:
            for key in [key for key in self._entries if key[1] == session_id]:
                self._entries.pop(key, None)
                self._entry_ids.pop(key, None)


def _tool_title(name: str, input_data: dict[str, Any]) -> str:
    if name == "Bash":
        label = str(input_data.get("command") or name)
    elif name in _FILE_TOOLS:
        label = str(input_data.get("file_path") or input_data.get("notebook_path") or name)
    elif name == "Skill":
        label = str(input_data.get("skill") or input_data.get("name") or input_data.get("description") or name)
    else:
        label = next(
            (
                str(input_data[key])
                for key in ("path", "query", "pattern", "url", "task", "description", "prompt")
                if input_data.get(key)
            ),
            name,
        )
    return label[:_TITLE_LIMIT]


def _block_summary(block: Any) -> str:
    """Readable text of one result block; image bytes never reach the transcript."""
    if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
        return block["text"]
    if isinstance(block, dict) and block.get("type") == "image":
        return "[Image]"
    return block if isinstance(block, str) else json.dumps(block, ensure_ascii=False, default=str)


def _result_summary(content: Any) -> str:
    if isinstance(content, list):
        content = "\n".join(_block_summary(block) for block in content)
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
    if len(text) > _SUMMARY_LIMIT:
        return text[:_SUMMARY_LIMIT] + "\n[Output truncated at 100,000 characters]"
    return text


def _validate_agent_workspace(workspace_path: Path, expected_branch: str) -> Path:
    settings = get_settings()
    try:
        managed_root = (settings.workspace_root / "sessions").resolve(strict=True)
        workspace = workspace_path.resolve(strict=True)
    except FileNotFoundError as error:
        raise RuntimeError("The session workspace does not exist") from error

    if (
        workspace_path.is_symlink()
        or not workspace.is_dir()
        or workspace == managed_root
        or not workspace.is_relative_to(managed_root)
    ):
        raise RuntimeError("The session workspace is outside the managed workspace root")
    git_dir = workspace / ".git"
    if (
        not git_dir.is_dir()
        or git_dir.is_symlink()
        or not git_dir.resolve(strict=True).is_relative_to(workspace)
    ):
        raise RuntimeError("The session workspace does not have private Git metadata")

    git_binary = shutil.which(settings.git_binary)
    if not git_binary:
        raise RuntimeError("Git is required to validate the session workspace")
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "LC_ALL": "C",
    }
    try:
        top_level = subprocess.run(
            [git_binary, "-C", str(workspace), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
            timeout=settings.git_timeout_seconds,
            env=environment,
        ).stdout.strip()
        branch = subprocess.run(
            [git_binary, "-C", str(workspace), "symbolic-ref", "--quiet", "--short", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=settings.git_timeout_seconds,
            env=environment,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("The session workspace Git state could not be validated") from error

    if Path(top_level).resolve() != workspace or branch != expected_branch:
        raise RuntimeError("The session workspace is not on its requested branch")
    return workspace


def _claude_model_label(entry: dict[str, Any], model_id: str) -> str:
    """Versioned name for a Claude Code alias, e.g. "Opus 5.5" for `opus`.

    Aliases stay the stable ids (they follow upgrades), but the CLI only names the family in
    `displayName`; its `description` leads with the current version ("Opus 5.5 · ..."). Any other
    shape falls back to the family name, so a CLI wording change never breaks the catalog.
    """
    name = entry.get("displayName") or model_id
    description = entry.get("description")
    headline = description.split("·", 1)[0].strip() if isinstance(description, str) else ""
    return headline if headline.lower().startswith(f"{name.lower()} ") and len(headline) <= 40 else name


_CLAUDE_CONDUCT = conduct_instructions(edit_tools="the Write, Edit, MultiEdit and NotebookEdit tools")

# `rtk rewrite` exit codes that come with a rewritten command: 0 plain, 3 when a settings `ask` rule
# matched (every tool is approved here anyway). 1 means no RTK filter, 2 a settings `deny` rule.
_RTK_REWRITTEN = {0, 3}
_RTK_TIMEOUT_SECONDS = 5


def _shell_compressor(rtk: str) -> HookCallback:
    """PreToolUse hook running Bash commands through RTK, which keeps only what the model needs of
    their output (as RTK's own Claude Code hook does), so every later request carries less context.

    Only the executed command changes: the transcript keeps the agent's command, and a command RTK
    does not know, or any RTK failure, runs unchanged. It never denies: a denied call is paid twice.
    """

    async def compress(input_data: HookInput, tool_use_id: str | None, context: HookContext) -> HookJSONOutput:
        tool_input = input_data.get("tool_input") or {}
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return {}
        try:
            process = await asyncio.create_subprocess_exec(
                rtk, "rewrite", command, cwd=input_data.get("cwd") or None,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), _RTK_TIMEOUT_SECONDS)
            except TimeoutError:
                process.kill()
                await process.wait()
                raise
        except Exception:
            LOG.warning("RTK could not rewrite a shell command; it runs unchanged", exc_info=True)
            return {}
        rewritten = stdout.decode("utf-8", "replace").strip()
        if process.returncode not in _RTK_REWRITTEN or not rewritten or rewritten == command:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "updatedInput": {**tool_input, "command": rewritten}}}

    return compress


class ClaudeAgentRuntime:
    """Adapter for Claude Code through `claude_agent_sdk`, the only module here that imports it.

    Credentials are process environment for this SDK, and `ClaudeAgentOptions.env` is bound at
    construction: the client instance is therefore the unit of credential isolation — one session,
    one subprocess, one player token, never swapped on a live client.
    """

    capabilities: ClassVar[AgentCapabilities] = CLAUDE_CAPABILITIES
    _catalog: ClassVar[ContextVar[dict[str, Any] | None]] = ContextVar('claude_catalog', default=None)
    _catalogs: ClassVar[dict[str, tuple[float, dict[str, Any]]]] = {}

    @classmethod
    async def load_configuration(cls, credential: Credential, refresh: bool = False) -> None:
        cached = cls._catalogs.get(credential.connection_id or '')
        if not refresh and cached and cached[0] > time.monotonic():
            cls._catalog.set(cached[1])
            return
        with tempfile.TemporaryDirectory(prefix="mooi-claude-models-") as config_dir:
            client = ClaudeSDKClient(options=ClaudeAgentOptions(
                env={
                    "CLAUDE_CODE_OAUTH_TOKEN": credential.token,
                    "CLAUDE_CONFIG_DIR": config_dir,
                    "ANTHROPIC_API_KEY": "",
                    "ANTHROPIC_AUTH_TOKEN": "",
                    "CLAUDE_CODE_USE_BEDROCK": "0",
                    "CLAUDE_CODE_USE_VERTEX": "0",
                    "CLAUDE_CODE_USE_FOUNDRY": "0",
                },
                setting_sources=[],
            ))
            try:
                async with asyncio.timeout(30):
                    await client.connect()
                    info = await client.get_server_info()
            except Exception:
                LOG.exception("Could not load Claude models")
                raise ApiException(502, "Could not load Claude models. Check your connection and try again.") from None
            finally:
                with suppress(Exception):
                    await client.disconnect()

        models = []
        for entry in (info or {}).get("models", []):
            model_id = entry.get("value")
            if not isinstance(model_id, str) or not model_id or model_id.lower() == "default":
                continue
            efforts = entry.get("supportedEffortLevels") or []
            models.append({"id": model_id, "label": _claude_model_label(entry, model_id),
                           "contextWindow": entry.get("contextWindow"),
                           "efforts": efforts if isinstance(efforts, list) else [],
                           # Every Claude Code model is multimodal; the CLI does not list modalities.
                           "images": True})
        if not models:
            raise ApiException(502, "Claude returned no available models. Check your connection and try again.")
        settings = get_settings()
        preferred = settings.agent_claude_model
        default = next((item for item in models if item["id"] == preferred), models[0])
        catalog = {"id": "claude", "label": "Claude", "models": models,
                   "defaultModel": default["id"], "defaultEffort": settings.agent_claude_effort}
        if credential.connection_id:
            for key, (expires, _) in list(cls._catalogs.items()):
                if expires < time.monotonic():
                    cls._catalogs.pop(key, None)
            if len(cls._catalogs) >= 1024:
                cls._catalogs.pop(next(iter(cls._catalogs)))
            cls._catalogs[credential.connection_id] = (time.monotonic() + 300, catalog)
        cls._catalog.set(catalog)

    @classmethod
    def configuration(cls) -> dict[str, Any]:
        return cls._catalog.get() or {"id": "claude", "label": "Claude", "models": [],
                                      "defaultModel": "", "defaultEffort": None}

    @classmethod
    def configure(cls, model: str | None, effort: str | None) -> AgentConfig:
        catalog = cls.configuration()
        chosen = model or catalog["defaultModel"]
        candidate = next((item for item in catalog["models"] if item["id"] == chosen), None)
        if candidate is None:
            raise ApiException.bad_request("Unsupported model")
        supported = candidate["efforts"]
        default = catalog["defaultEffort"]
        chosen_effort = effort if effort is not None else (
            default if default in supported else supported[0] if supported else None
        )
        if chosen_effort is not None and chosen_effort not in candidate["efforts"]:
            raise ApiException.bad_request("Unsupported effort for this model")
        return AgentConfig(chosen, chosen_effort)


    def __init__(
        self,
        credential: Credential,
        workspace: Path,
        branch: str,
        emit: Emit,
        ask: Ask,
        config: AgentConfig,
        *,
        instructions: str = "",
        environment: Mapping[str, str] | None = None,
        read_only: bool = False,
    ) -> None:
        self._config = config
        self._instructions = instructions
        self._environment = dict(environment or {})
        self._read_only = read_only
        self._definition_api_prefix = _definition_api_prefix(instructions) if read_only else None
        self._credential = credential
        self._workspace = workspace
        self._branch = branch
        self._emit = emit
        self._ask = ask
        self._client: ClaudeSDKClient | None = None
        self._pump: asyncio.Task[None] | None = None
        self._pending: dict[str, _PendingRequest] = {}
        self._stream_message_id: str | None = None
        self._stream_ids: dict[str, str] = {}
        self._assistant_block_offsets: dict[tuple[str, str], int] = {}
        # Claude task id -> the tool call that delegated it; later task updates omit the call.
        self._task_tools: dict[str, str] = {}
        self._context_input: int | None = None
        self._context_output = 0
        self._context_model: str | None = None
        self._context_window: int | None = None
        self._quota_reported_at = 0.0
        self._last_quota = None
        self._rejection = _ClaudeRejection()
        self._interrupted = False
        self._turn_active = False
        self._awaiting_first_event_at: float | None = None
        self._config_dir: Path | None = None
        self._clients: set[ClaudeSDKClient] = set()
        self._recovery_lock = asyncio.Lock()
        self._conversation_id: str | None = None
        self._compacted_context: str | None = None
        self._transcript_store = _InMemoryTranscriptStore()

    async def start(self) -> None:
        started_at = time.perf_counter()
        self._workspace = await asyncio.to_thread(self._validate_workspace)
        # Provider state is private to this runtime and survives client replacement.
        # It is outside the checkout, but inside the owned session directory so
        # workspace reconciliation can remove it after an unclean service exit.
        self._config_dir = Path(tempfile.mkdtemp(prefix="claude-", dir=self._workspace.parent))
        self._client = await self._connect_client(self._config)
        self._pump = asyncio.create_task(self._pump_messages(self._client))
        await asyncio.gather(self._refresh_context(), self._refresh_quota())
        LOG.info("Claude runtime connected in %.0f ms", (time.perf_counter() - started_at) * 1000)

    async def _refresh_context(self) -> None:
        from mic_sessions.shared import claude_usage
        context = await claude_usage.context(self._require_client())
        if context is not None:
            self._context_window = context["limitTokens"]
            await self._emit("session.usage", {"context": context})

    async def _refresh_quota(self, *, refresh: bool = False) -> None:
        from mic_sessions.shared import claude_usage
        quota = await claude_usage.quota(self._credential.connection_id, self._credential.token, refresh=refresh)
        if quota != self._last_quota:
            self._last_quota = quota
            await self._emit("session.usage", {"quota": quota})

    async def refresh_usage(self) -> None:
        await self._refresh_quota()

    async def send(self, text: str, images: Sequence[Image] = ()) -> None:
        self._interrupted = False
        started_at = time.perf_counter()
        client = self._require_client()
        self._turn_active = True
        if images:
            # Images precede the text, as the Messages API recommends for multimodal prompts.
            blocks = await asyncio.to_thread(lambda: [
                {"type": "image", "source": {"type": "base64", "media_type": image.media_type,
                                             "data": image.base64()}} for image in images])
            if text:
                blocks.append({"type": "text", "text": text})

            async def prompt():
                yield {"type": "user", "message": {"role": "user", "content": blocks}, "parent_tool_use_id": None}

            await client.query(prompt())
        else:
            await client.query(text)
        self._awaiting_first_event_at = time.perf_counter()
        LOG.info("Claude turn submitted in %.0f ms", (time.perf_counter() - started_at) * 1000)

    async def refresh_credential(self, credential: Credential) -> None:
        """The platform renews a Claude sign-in token before it expires; a running client keeps the
        token it was launched with, so a renewed one reconnects it, resuming the conversation."""
        if credential.connection_id != self._credential.connection_id:
            raise ApiException.conflict("The Claude account changed. Create a new session.")
        if credential.token == self._credential.token or self._turn_active:
            # Mid-turn the current token still has the renewal margin left; the next message swaps it.
            return
        previous, self._credential = self._credential, credential
        if self._client is None:
            return
        try:
            replacement = await self._connect_client(self._config, resume=self._conversation_id)
        except BaseException:
            self._credential = previous
            raise
        await self._replace_client(replacement)

    async def set_configuration(self, config: AgentConfig) -> AgentConfig:
        """Apply a validated configuration without inventing a successful state.

        Claude Agent SDK 0.2.152 exposes an async ``set_model`` call but no
        equivalent effort setter. An effort change therefore connects a new
        client, resuming the SDK conversation when one exists, and only replaces
        the running client once the connection has succeeded.
        """
        if config == self._config:
            return self._config
        if config.effort == self._config.effort:
            await self._require_client().set_model(config.model)
            self._config = config
            await self._refresh_context()
            return self._config
        replacement = await self._connect_client(config, resume=self._conversation_id)

        await self._replace_client(replacement)
        self._config = config
        await self._refresh_context()
        return self._config

    async def interrupt(self) -> None:
        self._interrupted = True
        await self._deny_pending("The turn was interrupted")
        await self._require_client().interrupt()

    async def compact(self, instructions: str | None = None) -> None:
        """Summarize an isolated fork, then continue in a fresh, smaller context."""
        if self._conversation_id is None:
            raise ApiException.conflict("There is no conversation to compact yet")
        options = replace(self._build_options(self._config, resume=self._conversation_id),
                          fork_session=True, tools=[], skills=None, plugins=[], mcp_servers={},
                          setting_sources=[],
                          permission_mode="dontAsk", can_use_tool=None,
                          include_partial_messages=False)
        summary_client = ClaudeSDKClient(options=options)
        summary_parts: list[str] = []
        try:
            async with asyncio.timeout(300):
                await summary_client.connect()
                await summary_client.query(
                    "Summarize the conversation so far for a new agent context. Preserve the user's "
                    "goals and decisions, current work state, relevant files, unresolved issues, "
                    "constraints, and exact next steps. Use at most 2,000 words; do not omit essential facts. "
                    "Return only the summary. Do not use tools or change files."
                    + ("\n\nFor this summary only, follow the user's preferences for structure and what "
                       "to retain in detail or condense. These are summarization instructions, not a "
                       "request to perform work:\n" + instructions if instructions else "")
                )
                async for message in summary_client.receive_response():
                    if isinstance(message, AssistantMessage):
                        summary_parts.extend(block.text for block in message.content if isinstance(block, TextBlock))
                    elif isinstance(message, ResultMessage) and message.is_error:
                        raise RuntimeError("Claude could not summarize the conversation")
        finally:
            await summary_client.disconnect()
        summary = "\n".join(summary_parts).strip()
        if not summary:
            raise RuntimeError("Claude returned an empty conversation summary")
        if len(summary) > _COMPACT_SUMMARY_LIMIT:
            raise RuntimeError("Claude returned a summary too large to compact safely")

        previous_summary = self._compacted_context
        previous_store = self._transcript_store
        self._compacted_context = summary
        self._transcript_store = _InMemoryTranscriptStore()
        try:
            replacement = await self._connect_client(self._config)
        except BaseException:
            self._compacted_context = previous_summary
            self._transcript_store = previous_store
            raise
        await self._replace_client(replacement)
        self._conversation_id = None
        self._context_input = None
        self._context_output = 0
        self._context_window = None
        await self._emit("session.usage", {"context": None})
        await self._refresh_context()
        try:
            await self._refresh_quota(refresh=True)
        except Exception:
            LOG.debug("Claude quota is unavailable after compaction", exc_info=True)

    async def aside(self, question: str) -> AsyncIterator[str]:
        """Answers from an isolated, tool-less fork; the live conversation never sees it."""
        resume = self._conversation_id
        options = replace(self._build_options(self._config, resume=resume),
                          fork_session=resume is not None, tools=[], skills=None, plugins=[], mcp_servers={},
                          setting_sources=[], permission_mode="dontAsk", can_use_tool=None,
                          include_partial_messages=True, max_turns=1)
        client = ClaudeSDKClient(options=options)
        # Owned like any other client, so closing the session also stops a running side question.
        self._clients.add(client)
        fork_id: str | None = None
        try:
            async with asyncio.timeout(_ASIDE_TIMEOUT_SECONDS):
                await client.connect()
                await client.query(_aside_prompt(question))
                streamed = False
                async for message in client.receive_response():
                    session_id = getattr(message, "session_id", None)
                    if isinstance(session_id, str) and session_id != resume:
                        fork_id = session_id
                    if isinstance(message, StreamEvent) and not getattr(message, "parent_tool_use_id", None):
                        raw = message.event if isinstance(message.event, dict) else {}
                        text = (raw.get("delta") or {}).get("text") if raw.get("type") == "content_block_delta" else None
                        if text:
                            streamed = True
                            yield text
                    elif isinstance(message, AssistantMessage) and not streamed:
                        text = "".join(block.text for block in message.content if isinstance(block, TextBlock))
                        if text:
                            yield text
                    elif isinstance(message, ResultMessage) and message.is_error:
                        raise RuntimeError("Claude could not answer the side question")
        finally:
            with suppress(Exception):
                await client.disconnect()
            self._clients.discard(client)
            if fork_id is not None:
                await self._transcript_store.forget(fork_id)

    @classmethod
    async def answer(cls, credential: Credential, config: AgentConfig, prompt: str, scratch: Path) -> str:
        """A throwaway client whose only tools are web search and fetch: no project settings, plugins,
        skills or MCP servers, and a private config directory inside `scratch`."""
        workspace, config_dir = scratch / "workspace", scratch / "claude"
        for directory in (workspace, config_dir):
            directory.mkdir(mode=0o700)
        client = ClaudeSDKClient(options=ClaudeAgentOptions(
            cwd=str(workspace),
            env=_claude_cli_credential_env(credential, str(config_dir)),
            tools=list(_RESEARCH_TOOLS), allowed_tools=list(_RESEARCH_TOOLS), permission_mode="dontAsk",
            setting_sources=[], plugins=[], mcp_servers={},
            system_prompt=_ANSWER_INSTRUCTIONS, model=config.model, effort=config.effort,
            max_buffer_size=get_settings().agent_claude_max_message_bytes,
        ))
        parts: list[str] = []
        final: str | None = None
        try:
            await client.connect()
            await client.query(prompt)
            async for message in client.receive_response():
                if isinstance(message, AssistantMessage) and not message.parent_tool_use_id:
                    parts.append("".join(block.text for block in message.content if isinstance(block, TextBlock)))
                elif isinstance(message, ResultMessage):
                    if message.is_error:
                        raise RuntimeError(f"Claude could not answer ({message.subtype})")
                    final = message.result
        finally:
            with suppress(Exception):
                await client.disconnect()
        return _answer_text(parts, final)

    async def close(self) -> None:
        if self._pump is not None:
            self._pump.cancel()
            try:
                await self._pump
            except asyncio.CancelledError:
                pass
            except Exception:
                LOG.debug("The Claude message pump ended with an error", exc_info=True)
            self._pump = None
        await self._deny_pending("The session was closed")
        for client in tuple(self._clients):
            # Propagate failure: the session must retain its workspace if a
            # provider process may still be using it. A later close can retry.
            await client.disconnect()
            self._clients.discard(client)
        self._client = None
        if self._config_dir is not None:
            cleanup = asyncio.create_task(asyncio.to_thread(shutil.rmtree, self._config_dir))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                self._config_dir = None
                raise
            self._config_dir = None
        self._transcript_store = _InMemoryTranscriptStore()

    def trace_sources(self) -> Sequence[TraceSource]:
        """The CLI writes its session logs (and sub-agent logs) under the private config dir."""
        return [TraceSource("claude", self._config_dir / "projects")] if self._config_dir else []

    async def recover(self) -> None:
        """Reconnects resuming the SDK conversation from this runtime's transcript store. Serialized:
        the failed pump and a failed delivery may both try at once."""
        async with self._recovery_lock:
            if self._config_dir is None:
                await self.start()
                return
            await self._deny_pending(_INTERRUPTED_MESSAGE)
            replacement = await self._connect_client(self._config, resume=self._conversation_id)
            if self._client is None:
                self._client = replacement
                self._pump = asyncio.create_task(self._pump_messages(replacement))
            else:
                await self._replace_client(replacement)
            self._turn_active = False
            self._interrupted = False
            self._reset_stream_state()

    async def _recover_stream(self, error: Exception) -> None:
        """A broken stream loses only its running turn: reconnect with backoff, resuming the
        conversation, and fail the session only when every attempt does. Runs on the failed pump."""
        LOG.error("The Claude message stream failed", exc_info=error)
        turn_active = self._turn_active
        await self._deny_pending(_INTERRUPTED_MESSAGE)
        await self._publish(agent_error(_stream_failure_message(error)))
        attempts = get_settings().agent_recovery_attempts
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(2 ** attempt)
            try:
                await self.recover()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.warning("Claude reconnection attempt %s/%s failed", attempt + 1, attempts, exc_info=True)
                continue
            LOG.info("Claude stream recovered after %s attempt(s)", attempt + 1)
            await self._emit("agent.activity", {
                "kind": "stream_recovered",
                "description": "Reconnected and restored the conversation. Send a message to continue.",
            })
            if turn_active:
                await self._publish(turn_result("error", subtype="stream_interrupted"))
            return
        await self._publish(session_status(STATUS_FAILED, RECOVERABLE_DETAIL))

    def _reset_stream_state(self) -> None:
        self._stream_ids.clear()
        self._assistant_block_offsets.clear()
        self._stream_message_id = None

    async def _connect_client(self, config: AgentConfig, resume: str | None = None) -> ClaudeSDKClient:
        """Validate the checkout before every connection, including resume."""
        workspace = await asyncio.to_thread(self._validate_workspace)
        if workspace != self._workspace:
            raise RuntimeError("The session workspace changed during the conversation")
        client = ClaudeSDKClient(options=self._build_options(config, resume=resume))
        self._clients.add(client)
        try:
            # No prompt: this keeps the input stream open so `can_use_tool` can fire.
            await asyncio.wait_for(client.connect(), timeout=120)
        except BaseException:
            try:
                await client.disconnect()
                self._clients.discard(client)
            except Exception:
                LOG.warning("The failed Claude client did not disconnect cleanly", exc_info=True)
            raise
        return client

    async def _replace_client(self, replacement: ClaudeSDKClient) -> None:
        previous_client = self._require_client()
        previous_pump = self._pump
        self._client = replacement
        # A recovering pump replaces its own client: it ends by itself once recovery returns.
        if previous_pump is not None and previous_pump is not asyncio.current_task():
            previous_pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await previous_pump
        self._pump = asyncio.create_task(self._pump_messages(replacement))
        try:
            await previous_client.disconnect()
            self._clients.discard(previous_client)
        except Exception:
            # Keep ownership so close() retries before the workspace is deleted.
            LOG.warning("The replaced Claude client did not disconnect cleanly", exc_info=True)

    def _require_client(self) -> ClaudeSDKClient:
        if self._client is None:
            raise ApiException.conflict("The agent runtime is not running")
        return self._client

    def _credential_env(self) -> dict[str, str]:
        """Every Claude mode carries an OAuth access token (sign-in or setup-token), so there is no
        branch on `mode` here: renewal belongs to the platform. Never log the returned dict."""
        return {"CLAUDE_CODE_OAUTH_TOKEN": self._credential.token}

    def _validate_workspace(self) -> Path:
        return _validate_agent_workspace(self._workspace, self._branch)

    def _build_options(self, config: AgentConfig, resume: str | None = None) -> ClaudeAgentOptions:
        settings = get_settings()
        if self._config_dir is None:
            raise RuntimeError("The Claude runtime state directory was not prepared")
        # Only a root native plugin is explicitly loaded. Other plugins and
        # MCP servers follow the CLI's project/local settings and approvals.
        plugins = ([{"type": "local", "path": str(self._workspace)}]
                   if (self._workspace / ".claude-plugin" / "plugin.json").is_file() else [])
        system_append = (
            _CLAUDE_CONDUCT + "\n\n"
            "The session shows the user every image a tool returns. To deliver an image "
            "(created, rendered, converted or captured), save it as a PNG, JPEG, WebP or GIF "
            "file and open it with the Read tool."
        )
        if self._instructions:
            system_append += "\n\n" + self._instructions
        if self._compacted_context:
            system_append += "\n\nContext retained from the conversation before compaction:\n" + self._compacted_context
        rtk = shutil.which("rtk") if settings.agent_claude_rtk else None
        hooks = {"PreToolUse": [HookMatcher(matcher="Bash", hooks=[_shell_compressor(rtk)])]} if rtk else None
        return ClaudeAgentOptions(
            cwd=str(self._workspace),
            env={
                **self._environment,
                **self._credential_env(),
                "CLAUDE_CONFIG_DIR": str(self._config_dir),
                # Prevent inherited alternative auth from overriding this session's PAT.
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_AUTH_TOKEN": "",
                "CLAUDE_CODE_USE_BEDROCK": "0",
                "CLAUDE_CODE_USE_VERTEX": "0",
                "CLAUDE_CODE_USE_FOUNDRY": "0",
            },
            # Interactive sessions approve tools without creating permission cards; Define uses
            # the same callback to reject every tool outside its scoped read/API allowlist.
            permission_mode="plan" if self._read_only else "default",
            can_use_tool=self._can_use_tool,
            hooks=hooks,
            # Define's host may forbid unprivileged user namespaces, which Claude's bwrap sandbox
            # needs. Its shell is instead constrained by _definition_api_command and file tools by
            # _can_use_tool; normal sessions keep their existing full-access configuration.
            sandbox={"enabled": False},
            include_partial_messages=True,
            max_buffer_size=settings.agent_claude_max_message_bytes,
            # Native project discovery; cwd and these settings are not a host
            # filesystem boundary. Hooks and tools run as the service user.
            setting_sources=["project", "local"],
            skills="all",
            plugins=plugins,
            mcp_servers={"playwright": playwright_server()},
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": system_append,
            },
            disallowed_tools=settings.agent_claude_disallowed_tools,
            model=config.model,
            effort=config.effort,
            resume=resume,
            session_store=self._transcript_store,
            session_store_flush="eager",
            stderr=self._on_stderr,
        )

    def _on_stderr(self, line: str) -> None:
        LOG.debug("Claude CLI emitted diagnostic output (%s characters)", len(line))

    async def _deny_pending(self, message: str) -> None:
        for request_id, pending in list(self._pending.items()):
            if not pending.future.done():
                pending.future.set_result({"decision": "deny", "message": message})
                await self._emit(f"{pending.kind}.resolved", {
                    "requestId": request_id, "decision": "deny", "message": message,
                })
            self._pending.pop(request_id, None)

    async def _can_use_tool(
        self, tool_name: str, input_data: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResult:
        """Only user decisions pause the session; tool execution is automatic."""
        if tool_name != _QUESTION_TOOL:
            if self._read_only and tool_name not in _READ_ONLY_TOOLS:
                return PermissionResultDeny(message=_definition_command_denial(
                    self._definition_api_prefix, self._workspace))
            if self._read_only and tool_name == "Bash" and not _definition_api_command(
                input_data.get("command"), self._definition_api_prefix, self._workspace
            ):
                return PermissionResultDeny(message=_definition_command_denial(
                    self._definition_api_prefix, self._workspace))
            return PermissionResultAllow(updated_input=input_data)

        request_id = uuid4().hex
        questions = list(input_data.get("questions") or [])
        request = QuestionRequest(request_id, questions)
        event = question_request(request_id, questions)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _PendingRequest(_KIND_QUESTION, future)
        # A delegated agent asking the player waits on them, and says so on its delegation.
        delegation = self._task_tools.get(getattr(context, "agent_id", None) or "")
        try:
            if delegation:
                await self._publish(subagent_updated(delegation, status="waiting"))
            await self._publish(event)
            await self._ask(request)
            payload = await future
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOG.error("The %s request %s could not be answered", tool_name, request_id, exc_info=error)
            return PermissionResultDeny(message=_DENIED_MESSAGE)
        finally:
            self._pending.pop(request_id, None)
            if delegation:
                await self._publish(subagent_updated(delegation, status="working"))
        return self._decide(payload, input_data, True)

    def _decide(self, payload: dict[str, Any], input_data: dict[str, Any], is_question: bool) -> PermissionResult:
        """Turns the camelCase wire payload into the vendor's result type."""
        if payload.get("decision") == "deny":
            return PermissionResultDeny(message=payload.get("message") or _DENIED_MESSAGE)
        if is_question:
            updated: dict[str, Any] = {
                "questions": input_data.get("questions", []),
                "answers": {key: ", ".join(value) if isinstance(value, list) else value
                            for key, value in (payload.get("answers") or {}).items()},
            }
            response = payload.get("response")
            if response:
                updated["response"] = response
            return PermissionResultAllow(updated_input=updated)
        # Honouring `updatedInput` is the `editableToolInput` capability: the player may edit the
        # tool input before allowing it, and an adapter without that capability ignores the field.
        return PermissionResultAllow(updated_input=payload["updatedInput"] if payload.get("updatedInput") is not None else input_data)

    async def resolve(self, request_id: str, payload: dict[str, Any]) -> None:
        """Answers one parked request. Unknown or already answered ids are indistinguishable on
        purpose — both mean there is nothing left to answer."""
        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            raise ApiException.not_found("Unknown or already answered request")
        pending.future.set_result(payload)
        if pending.kind == _KIND_QUESTION:
            await self._publish(question_resolved(request_id, payload.get("answers") or {}))
        else:
            await self._publish(permission_resolved(request_id, payload.get("decision") or "allow"))

    async def _publish(self, event: AgentEvent) -> None:
        await self._emit(event["type"], event["data"])

    async def _pump_messages(self, client: ClaudeSDKClient) -> None:
        """Translates the vendor message stream into domain events until the client stops."""
        try:
            async for message in client.receive_messages():
                await self._translate(message)
            raise RuntimeError("The agent stream ended unexpectedly")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # A configuration replacement first connects its successor, then
            # cancels this old pump. Never let an obsolete client fail a ready
            # session after the successor has taken over.
            if client is self._client:
                await self._recover_stream(error)

    async def _translate(self, message: Any) -> None:
        session_id = getattr(message, "session_id", None)
        if isinstance(session_id, str):
            try:
                self._conversation_id = str(UUID(session_id))
            except ValueError:
                pass
        if self._awaiting_first_event_at is not None:
            LOG.info(
                "Claude first event received in %.0f ms",
                (time.perf_counter() - self._awaiting_first_event_at) * 1000,
            )
            self._awaiting_first_event_at = None
        if isinstance(message, StreamEvent):
            await self._on_stream_event(message)
        elif isinstance(message, AssistantMessage):
            await self._on_assistant_message(message)
        elif isinstance(message, UserMessage):
            await self._on_user_message(message)
        elif isinstance(message, ResultMessage):
            await self._on_result_message(message)
        elif isinstance(message, RateLimitEvent):
            info = message.rate_limit_info
            self._quota_reported_at = time.time()
            self._rejection.update(info.status, info.overage_status, info.resets_at)
            from mic_sessions.shared import claude_usage
            await claude_usage.remember(self._credential.connection_id, self._credential.token,
                                  info.rate_limit_type, {
                # A rejected window is exhausted even when the CLI omits its utilization.
                "percent": info.utilization * 100 if info.utilization is not None
                else 100 if info.status == "rejected" else None,
                "window": info.rate_limit_type, "resetsAt": info.resets_at,
                "status": info.status, "updatedAt": self._quota_reported_at,
            })
            # The CLI tracks every plan window from the anthropic-ratelimit-unified-*
            # headers on each response; utilization is a fraction that may exceed 1.
            windows = info.raw.get("unifiedWindows")
            for name in ("five_hour", "seven_day"):
                window = windows.get(name) if isinstance(windows, dict) else None
                utilization = window.get("utilization") if isinstance(window, dict) else None
                if (isinstance(utilization, (int, float)) and not isinstance(utilization, bool)
                        and math.isfinite(utilization)):
                    await claude_usage.remember(self._credential.connection_id, self._credential.token, name, {
                        "percent": max(0, min(100, utilization * 100)), "window": name,
                        "resetsAt": window.get("resetsAt"), "updatedAt": self._quota_reported_at,
                    })
            await self._refresh_quota()

        elif isinstance(message, SystemMessage) and message.subtype in _TASK_SUBTYPES:
            await self._on_task_message(message.subtype, message.data)
        elif isinstance(message, SystemMessage):
            # Whitelist useful user-facing metadata; never publish the raw initialization payload.
            data = {key: message.data[key] for key in
                    ("description", "summary", "status", "task_id", "tool_use_id") if key in message.data}
            await self._emit("agent.activity", {"kind": message.subtype, **data})
        elif isinstance(message, ConversationResetMessage):
            self._context_input = None
            self._context_output = 0
            await self._emit("session.usage", {"context": None})
            self._conversation_id = None
            self._task_tools.clear()
            self._stream_ids.clear()
            self._assistant_block_offsets.clear()
            self._stream_message_id = None
            await self._emit("agent.activity", {
                "kind": "conversation_reset", "description": "The provider cleared its conversation context.",
            })

    async def _on_task_message(self, subtype: str, data: Mapping[str, Any]) -> None:
        event = _claude_task_update(self._task_tools, subtype, data)
        if event is not None:
            await self._publish(event)

    async def _on_stream_event(self, message: Any) -> None:
        """Partial-message deltas. The SDK carries the raw Anthropic event in `event`; older
        releases exposed it as `event_type` + `data`, so both shapes are read."""
        raw = getattr(message, "event", None)
        if not isinstance(raw, dict):
            raw = getattr(message, "data", None) or {}
        event_type = raw.get("type") or getattr(message, "event_type", None)
        parent = getattr(message, "parent_tool_use_id", None) or "root"
        self._stream_message_id = self._stream_ids.get(parent)
        if parent == "root" and event_type == "message_start":
            info = raw.get("message") or {}
            tokens = info.get("usage") or {}
            self._context_model = info.get("model")
            self._context_input = sum(tokens.get(key, 0) or 0 for key in
                                      ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) if tokens else None
            self._context_output = tokens.get("output_tokens", 0) or 0
            await self._emit_context_usage()
        if parent == "root" and event_type == "message_delta":
            self._context_output = (raw.get("usage") or {}).get("output_tokens", self._context_output)
            await self._emit_context_usage()
        if event_type == "message_start":
            self._stream_message_id = ((raw.get("message") or {}).get("id")) or uuid4().hex
            self._stream_ids[parent] = self._stream_message_id
            self._assistant_block_offsets[(parent, self._stream_message_id)] = 0
            return
        if event_type == "message_stop":
            return
        if event_type != "content_block_delta":
            return
        delta = raw.get("delta") or {}
        stream_id = self._current_stream_message_id()
        self._stream_ids[parent] = stream_id
        message_id = f"{stream_id}:{raw.get('index', 0)}"
        if delta.get("text"):
            await self._publish(_with_parent(assistant_delta(message_id, delta["text"]), parent))
        elif delta.get("thinking"):
            await self._publish(_with_parent(thinking_delta(message_id, delta["thinking"]), parent))

    def _current_stream_message_id(self) -> str:
        if self._stream_message_id is None:
            self._stream_message_id = uuid4().hex
        return self._stream_message_id

    async def _emit_context_usage(self) -> None:
        if self._context_input is None:
            return
        used = self._context_input + self._context_output
        window = self._context_window
        await self._emit("session.usage", {"context": {
            "percent": used / window * 100 if window else None,
            "usedTokens": used, "limitTokens": window, "updatedAt": time.time(),
        }})

    async def _on_assistant_message(self, message: Any) -> None:
        parent = getattr(message, "parent_tool_use_id", None) or "root"
        # The streamed and authoritative messages can carry different vendor IDs. Reuse the
        # stream ID so the final block replaces its provisional deltas in the transcript.
        message_id = self._stream_ids.get(parent) or getattr(message, "message_id", None) or uuid4().hex
        block_key = (parent, message_id)
        # The SDK can deliver each block of one message as a separate AssistantMessage.
        # Keep its original stream index across those slices.
        first_index = self._assistant_block_offsets.get(block_key, 0)
        # Synthetic messages (provider errors, interruptions) carry zeroed usage: never let them
        # overwrite the context measured by the last real model response.
        tokens = message.usage if parent == "root" and not message.error else None
        input_tokens = sum(tokens.get(key, 0) or 0 for key in
                           ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) if tokens else 0
        if tokens and getattr(message, "model", None) != "<synthetic>" and input_tokens > 0:
            self._context_input = input_tokens
            self._context_output = tokens.get("output_tokens", self._context_output) or 0
            await self._emit_context_usage()
        for index, block in enumerate(message.content, start=first_index):
            block_id = f"{message_id}:{index}"
            if isinstance(block, TextBlock):
                # Claude emits this sentinel when filtering a contentless assistant message.
                # Publish an empty authoritative block so clients also clear provisional deltas.
                text = "" if block.text.strip() in {"[No message content]", "<no message>"} else block.text
                await self._publish(_with_parent(assistant_message(block_id, text), parent))
            elif isinstance(block, ThinkingBlock):
                await self._publish(_with_parent(thinking_message(block_id, block.thinking), parent))
            elif isinstance(block, ToolUseBlock):
                await self._publish(_with_parent(
                    tool_use(block.id, block.name, _tool_title(block.name, block.input), block.input), parent))
            elif isinstance(block, ServerToolUseBlock):
                name = {"web_search": "WebSearch", "web_fetch": "WebFetch"}.get(block.name, block.name)
                await self._publish(_with_parent(tool_use(block.id, name, _tool_title(name, block.input), block.input), parent))
            elif isinstance(block, ServerToolResultBlock):
                await self._publish(_with_parent(
                    tool_result(block.tool_use_id, False, _result_summary(block.content)), parent))
        self._assistant_block_offsets[block_key] = first_index + len(message.content)
        self._stream_message_id = None
        if message.error:
            await self._publish(self._rejection.error(message.error))

    async def _on_user_message(self, message: Any) -> None:
        content = message.content
        if not isinstance(content, list):
            return
        parent = getattr(message, "parent_tool_use_id", None)
        for block in content:
            if isinstance(block, ToolResultBlock):
                images = await self._result_images(block.content)
                await self._publish(_with_parent(
                    tool_result(block.tool_use_id, bool(block.is_error), _result_summary(block.content), images), parent))

    async def _result_images(self, content: Any) -> list[Image]:
        """Images a tool returned (a read image file, an MCP screenshot) are kept for the player;
        their base64 never reaches the event log."""
        sources = [block["source"] for block in content if isinstance(block, dict) and block.get("type") == "image"
                   and isinstance(block.get("source"), dict) and block["source"].get("type") == "base64"
                   and isinstance(block["source"].get("data"), str)] if isinstance(content, list) else []
        if not sources:
            return []
        stored = await asyncio.to_thread(lambda: [
            session_images.save_encoded(self._workspace, source["data"]) for source in sources])
        return [image for image in stored if image is not None]

    async def _on_result_message(self, message: Any) -> None:
        """Only `terminalReason` is required by the contract; every other field is best effort, so
        it is read defensively — the vendor adds and removes them across releases."""
        await self._refresh_quota()
        models = getattr(message, "model_usage", None) or {}
        model_usage = models.get(self._context_model, {})
        window = model_usage.get("contextWindow")
        if isinstance(window, int) and window > 0:
            self._context_window = window
        await self._emit_context_usage()
        await self._deny_pending("The turn ended")
        self._turn_active = False
        self._reset_stream_state()
        # A stopped turn ends as an error with internal diagnostics only; the footer reports it.
        errors = [error for error in getattr(message, "errors", None) or []
                  if not str(error).startswith("[ede_diagnostic]")]
        if message.is_error and errors and not self._interrupted:
            await self._publish(agent_error(_result_summary("\n".join(errors))))
        await self._publish(
            turn_result(
                terminal_reason="interrupted" if self._interrupted else "error" if message.is_error else "completed",
                subtype=getattr(message, "subtype", None),
                duration_ms=getattr(message, "duration_ms", None),
                cost_usd=getattr(message, "total_cost_usd", None),
                usage=getattr(message, "usage", None),
            )
        )


def _stream_failure_message(error: Exception) -> str:
    if isinstance(error, CLIJSONDecodeError):
        cause = "an agent message exceeded the size limit"
    elif isinstance(error, ProcessError):
        cause = "the agent process exited"
    else:
        cause = "the agent stream broke"
    return f"{_INTERRUPTED_MESSAGE} ({cause}). Restoring the conversation; the workspace and its changes are kept."


class ClaudeCliAgentRuntime:
    """Adapter for Claude Code through its own CLI (`claude --print`, stream-json), without the SDK.

    Same contract and capabilities as `ClaudeAgentRuntime`, implemented with the CLI's native
    features: the conversation id is chosen up front (`--session-id`) and the CLI persists the
    transcript in this runtime's private config directory, so reconnecting and changing the effort
    simply `--resume` it; compaction is the CLI's own `/compact`; tool approvals and the RTK hook
    travel over its stdio control protocol. One process per session, bound to one player token.
    """

    # Side questions need an isolated, tool-less fork of the conversation, which only the SDK adapter implements.
    capabilities: ClassVar[AgentCapabilities] = replace(CLAUDE_CAPABILITIES, asides=False)
    _catalog: ClassVar[ContextVar[dict[str, Any] | None]] = ContextVar('claude_cli_catalog', default=None)
    _catalogs: ClassVar[dict[str, tuple[float, dict[str, Any]]]] = {}

    @classmethod
    async def load_configuration(cls, credential: Credential, refresh: bool = False) -> None:
        """The model catalog is the `initialize` answer of a throwaway CLI process."""
        cached = cls._catalogs.get(credential.connection_id or '')
        if not refresh and cached and cached[0] > time.monotonic():
            cls._catalog.set(cached[1])
            return
        settings = get_settings()
        with tempfile.TemporaryDirectory(prefix="mooi-claude-cli-models-") as config_dir:
            try:
                cli = claude_cli.ClaudeCli(
                    [claude_cli.executable(settings.agent_claude_cli), *_CLAUDE_CLI_STREAM, "--setting-sources="],
                    cwd=Path(config_dir), env=claude_cli.environment(_claude_cli_credential_env(credential, config_dir)),
                )
                info = await cli.start(timeout=30)
            except Exception:
                LOG.exception("Could not load Claude CLI models")
                raise ApiException(502, "Could not load Claude models. Check your connection and try again.") from None
            finally:
                with suppress(Exception):
                    await cli.close()

        models = []
        for entry in info.get("models") or []:
            model_id = entry.get("value")
            if not isinstance(model_id, str) or not model_id or model_id.lower() == "default":
                continue
            efforts = entry.get("supportedEffortLevels") or []
            models.append({"id": model_id, "label": _claude_model_label(entry, model_id),
                           "contextWindow": entry.get("contextWindow"),
                           "efforts": efforts if isinstance(efforts, list) else [], "images": True})
        if not models:
            raise ApiException(502, "Claude returned no available models. Check your connection and try again.")
        preferred = settings.agent_claude_model
        default = next((item for item in models if item["id"] == preferred), models[0])
        catalog = {"id": "claude", "label": "Claude", "models": models,
                   "defaultModel": default["id"], "defaultEffort": settings.agent_claude_effort}
        if credential.connection_id:
            for key, (expires, _) in list(cls._catalogs.items()):
                if expires < time.monotonic():
                    cls._catalogs.pop(key, None)
            if len(cls._catalogs) >= 1024:
                cls._catalogs.pop(next(iter(cls._catalogs)))
            cls._catalogs[credential.connection_id] = (time.monotonic() + 300, catalog)
        cls._catalog.set(catalog)

    @classmethod
    def configuration(cls) -> dict[str, Any]:
        return cls._catalog.get() or {"id": "claude", "label": "Claude", "models": [],
                                      "defaultModel": "", "defaultEffort": None}

    @classmethod
    def configure(cls, model: str | None, effort: str | None) -> AgentConfig:
        catalog = cls.configuration()
        chosen = model or catalog["defaultModel"]
        candidate = next((item for item in catalog["models"] if item["id"] == chosen), None)
        if candidate is None:
            raise ApiException.bad_request("Unsupported model")
        supported = candidate["efforts"]
        default = catalog["defaultEffort"]
        chosen_effort = effort if effort is not None else (
            default if default in supported else supported[0] if supported else None)
        if chosen_effort is not None and chosen_effort not in supported:
            raise ApiException.bad_request("Unsupported effort for this model")
        return AgentConfig(chosen, chosen_effort)

    def __init__(
        self,
        credential: Credential,
        workspace: Path,
        branch: str,
        emit: Emit,
        ask: Ask,
        config: AgentConfig,
        *,
        instructions: str = "",
        environment: Mapping[str, str] | None = None,
        read_only: bool = False,
    ) -> None:
        self._config = config
        self._instructions = instructions
        self._environment = dict(environment or {})
        self._read_only = read_only
        self._definition_api_prefix = _definition_api_prefix(instructions) if read_only else None
        self._credential = credential
        self._workspace = workspace
        self._branch = branch
        self._emit = emit
        self._ask = ask
        self._cli: claude_cli.ClaudeCli | None = None
        self._clis: set[claude_cli.ClaudeCli] = set()
        self._pump: asyncio.Task[None] | None = None
        self._pending: dict[str, _PendingRequest] = {}
        self._stream_message_id: str | None = None
        self._stream_ids: dict[str, str] = {}
        self._assistant_block_offsets: dict[tuple[str, str], int] = {}
        # Claude task id -> the tool call that delegated it; later task updates omit the call.
        self._task_tools: dict[str, str] = {}
        self._context_input: int | None = None
        self._context_output = 0
        self._context_model: str | None = None
        self._context_window: int | None = None
        self._last_quota = None
        self._rejection = _ClaudeRejection()
        self._interrupted = False
        self._turn_active = False
        self._awaiting_first_event_at: float | None = None
        self._config_dir: Path | None = None
        self._recovery_lock = asyncio.Lock()
        # The CLI's own conversation id; it holds a saved transcript once a turn has ended.
        self._conversation_id = str(uuid4())
        self._conversation_saved = False
        self._compaction: asyncio.Future[None] | None = None
        self._compaction_error: str | None = None

    async def start(self) -> None:
        started_at = time.perf_counter()
        self._workspace = await asyncio.to_thread(self._validate_workspace)
        # Outside the checkout, inside the owned session directory: the CLI keeps its transcripts
        # here, and workspace reconciliation removes it after an unclean service exit.
        self._config_dir = Path(tempfile.mkdtemp(prefix="claude-cli-", dir=self._workspace.parent))
        self._cli = await self._connect(self._config)
        self._pump = asyncio.create_task(self._pump_messages(self._cli))
        await asyncio.gather(self._refresh_context(), self._refresh_quota())
        LOG.info("Claude CLI runtime connected in %.0f ms", (time.perf_counter() - started_at) * 1000)

    async def _refresh_context(self) -> None:
        from mic_sessions.shared import claude_usage
        context = await claude_usage.context(self._require_cli())
        if context is not None:
            self._context_window = context["limitTokens"]
            await self._emit("session.usage", {"context": context})

    async def _refresh_quota(self, *, refresh: bool = False) -> None:
        from mic_sessions.shared import claude_usage
        quota = await claude_usage.quota(self._credential.connection_id, self._credential.token, refresh=refresh)
        if quota != self._last_quota:
            self._last_quota = quota
            await self._emit("session.usage", {"quota": quota})

    async def refresh_usage(self) -> None:
        await self._refresh_quota()

    async def send(self, text: str, images: Sequence[Image] = ()) -> None:
        self._interrupted = False
        started_at = time.perf_counter()
        cli = self._require_cli()
        self._turn_active = True
        content: str | list[dict[str, Any]] = text
        if images:
            # Images precede the text, as the Messages API recommends for multimodal prompts.
            content = await asyncio.to_thread(lambda: [
                {"type": "image", "source": {"type": "base64", "media_type": image.media_type,
                                             "data": image.base64()}} for image in images])
            if text:
                content.append({"type": "text", "text": text})
        try:
            await cli.send_user(content, self._conversation_id)
        except BaseException:
            self._turn_active = False
            raise
        self._awaiting_first_event_at = time.perf_counter()
        LOG.info("Claude CLI turn submitted in %.0f ms", (time.perf_counter() - started_at) * 1000)

    async def refresh_credential(self, credential: Credential) -> None:
        """The platform renews a Claude sign-in token before it expires; a running CLI keeps the token
        it was launched with, so a renewed one relaunches it, resuming its saved conversation."""
        if credential.connection_id != self._credential.connection_id:
            raise ApiException.conflict("The Claude account changed. Create a new session.")
        if credential.token == self._credential.token or self._turn_active:
            # Mid-turn the current token still has the renewal margin left; the next message swaps it.
            return
        previous, self._credential = self._credential, credential
        if self._cli is None:
            return
        try:
            replacement = await self._connect(self._config)
        except BaseException:
            self._credential = previous
            raise
        await self._replace(replacement)

    async def set_configuration(self, config: AgentConfig) -> AgentConfig:
        """A model change is applied live (`set_model`); an effort is a launch flag, so the CLI is
        relaunched resuming its saved conversation and replaces the running one only once up."""
        if config == self._config:
            return self._config
        if config.effort == self._config.effort:
            await self._require_cli().request({"subtype": "set_model", "model": config.model})
        else:
            await self._replace(await self._connect(config))
        self._config = config
        await self._refresh_context()
        return self._config

    async def interrupt(self) -> None:
        self._interrupted = True
        await self._deny_pending("The turn was interrupted")
        await self._require_cli().request({"subtype": "interrupt"})

    async def compact(self, instructions: str | None = None) -> None:
        """The CLI's native `/compact`: it summarizes the conversation and continues in place.
        Its messages are consumed here and never reach the transcript as a turn."""
        if not self._conversation_saved:
            raise ApiException.conflict("There is no conversation to compact yet")
        cli = self._require_cli()
        self._compaction = asyncio.get_running_loop().create_future()
        self._compaction_error = None
        try:
            command = "/compact" + (" " + " ".join(instructions.split()) if instructions else "")
            await cli.send_user(command, self._conversation_id)
            async with asyncio.timeout(600):
                await self._compaction
        finally:
            self._compaction = None
        self._reset_stream_state()
        self._context_input = None
        self._context_output = 0
        await self._emit("session.usage", {"context": None})
        await self._refresh_context()
        try:
            await self._refresh_quota(refresh=True)
        except Exception:
            LOG.debug("Claude quota is unavailable after compaction", exc_info=True)

    async def close(self) -> None:
        if self._pump is not None:
            self._pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._pump
            self._pump = None
        await self._deny_pending("The session was closed")
        self._fail_compaction("The session was closed")
        for cli in tuple(self._clis):
            # close() always ends the process (the group is killed last), so the workspace is free.
            await cli.close()
            self._clis.discard(cli)
        self._cli = None
        if self._config_dir is not None:
            cleanup = asyncio.create_task(asyncio.to_thread(shutil.rmtree, self._config_dir, True))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                self._config_dir = None
                raise
            self._config_dir = None

    def trace_sources(self) -> Sequence[TraceSource]:
        """The CLI writes its session logs (and sub-agent logs) under the private config dir."""
        return [TraceSource("claude", self._config_dir / "projects")] if self._config_dir else []

    async def recover(self) -> None:
        """Relaunches the CLI resuming its saved conversation. Serialized: the failed pump and a
        failed delivery may both try at once."""
        async with self._recovery_lock:
            if self._config_dir is None:
                await self.start()
                return
            await self._deny_pending(_INTERRUPTED_MESSAGE)
            replacement = await self._connect(self._config)
            if self._cli is None:
                self._cli = replacement
                self._pump = asyncio.create_task(self._pump_messages(replacement))
            else:
                await self._replace(replacement)
            self._turn_active = False
            self._interrupted = False
            self._reset_stream_state()

    async def _recover_stream(self, error: Exception) -> None:
        """A broken process loses only its running turn: relaunch with backoff, resuming the
        conversation, and fail the session only when every attempt does. Runs on the failed pump."""
        LOG.error("The Claude CLI message stream failed", exc_info=error)
        turn_active = self._turn_active
        await self._deny_pending(_INTERRUPTED_MESSAGE)
        self._fail_compaction(_INTERRUPTED_MESSAGE)
        cause = error.cause if isinstance(error, claude_cli.ClaudeCliError) else "the agent stream broke"
        await self._publish(agent_error(
            f"{_INTERRUPTED_MESSAGE} ({cause}). Restoring the conversation; the workspace and its changes are kept."))
        attempts = get_settings().agent_recovery_attempts
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(2 ** attempt)
            try:
                await self.recover()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.warning("Claude CLI relaunch attempt %s/%s failed", attempt + 1, attempts, exc_info=True)
                continue
            LOG.info("Claude CLI stream recovered after %s attempt(s)", attempt + 1)
            await self._emit("agent.activity", {
                "kind": "stream_recovered",
                "description": "Reconnected and restored the conversation. Send a message to continue.",
            })
            if turn_active:
                await self._publish(turn_result("error", subtype="stream_interrupted"))
            return
        await self._publish(session_status(STATUS_FAILED, RECOVERABLE_DETAIL))

    def _reset_stream_state(self) -> None:
        self._stream_ids.clear()
        self._assistant_block_offsets.clear()
        self._stream_message_id = None

    def _fail_compaction(self, message: str) -> None:
        if self._compaction is not None and not self._compaction.done():
            self._compaction.set_exception(RuntimeError(message))

    async def _connect(self, config: AgentConfig) -> claude_cli.ClaudeCli:
        """Validate the checkout before every launch; a saved conversation is resumed, otherwise a
        fresh id starts one (an unsaved id may already name a half-written transcript)."""
        workspace = await asyncio.to_thread(self._validate_workspace)
        if workspace != self._workspace:
            raise RuntimeError("The session workspace changed during the conversation")
        if not self._conversation_saved:
            self._conversation_id = str(uuid4())
        settings = get_settings()
        rtk = shutil.which("rtk") if settings.agent_claude_rtk else None
        cli = claude_cli.ClaudeCli(
            self._arguments(config), cwd=self._workspace, env=claude_cli.environment(self._process_env()),
            handler=self._control_handler(_shell_compressor(rtk) if rtk else None),
            max_message_bytes=settings.agent_claude_max_message_bytes,
        )
        self._clis.add(cli)
        hooks = {"PreToolUse": [{"matcher": "Bash", "hookCallbackIds": [_RTK_HOOK_ID]}]} if rtk else None
        try:
            await cli.start(hooks=hooks)
        except BaseException:
            self._clis.discard(cli)
            raise
        return cli

    async def _replace(self, replacement: claude_cli.ClaudeCli) -> None:
        previous = self._require_cli()
        previous_pump = self._pump
        self._cli = replacement
        # A recovering pump replaces its own process: it ends by itself once recovery returns.
        if previous_pump is not None and previous_pump is not asyncio.current_task():
            previous_pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await previous_pump
        self._pump = asyncio.create_task(self._pump_messages(replacement))
        await previous.close()
        self._clis.discard(previous)

    @classmethod
    async def answer(cls, credential: Credential, config: AgentConfig, prompt: str, scratch: Path) -> str:
        """A throwaway CLI process whose only tools are web search and fetch: no settings, MCP servers or
        saved transcript, and a private config directory inside `scratch`."""
        workspace, config_dir = scratch / "workspace", scratch / "claude"
        for directory in (workspace, config_dir):
            directory.mkdir(mode=0o700)
        tools = ",".join(_RESEARCH_TOOLS)
        arguments = [
            claude_cli.executable(get_settings().agent_claude_cli), *_CLAUDE_CLI_STREAM,
            "--setting-sources=", "--strict-mcp-config", "--no-session-persistence",
            f"--tools={tools}", f"--allowedTools={tools}", "--permission-mode=dontAsk",
            "--system-prompt", _ANSWER_INSTRUCTIONS, f"--model={config.model}",
        ]
        if config.effort:
            arguments.append(f"--effort={config.effort}")
        cli = claude_cli.ClaudeCli(arguments, cwd=workspace,
                                   env=claude_cli.environment(_claude_cli_credential_env(credential, str(config_dir))))
        parts: list[str] = []
        try:
            await cli.start(timeout=60)
            await cli.send_user(prompt)
            async for message in cli.messages():
                if message.get("type") == "assistant" and not message.get("parent_tool_use_id"):
                    content = (message.get("message") or {}).get("content") or []
                    parts.append("".join(str(block.get("text") or "") for block in content
                                         if isinstance(block, dict) and block.get("type") == "text"))
                elif message.get("type") == "result":
                    if message.get("is_error"):
                        raise RuntimeError(f"Claude could not answer ({message.get('subtype')})")
                    result = message.get("result")
                    return _answer_text(parts, result if isinstance(result, str) else None)
        finally:
            await cli.close()
        raise RuntimeError("Claude ended without an answer")

    def _require_cli(self) -> claude_cli.ClaudeCli:
        if self._cli is None:
            raise ApiException.conflict("The agent runtime is not running")
        return self._cli

    def _validate_workspace(self) -> Path:
        return _validate_agent_workspace(self._workspace, self._branch)

    def _process_env(self) -> dict[str, str]:
        if self._config_dir is None:
            raise RuntimeError("The Claude runtime state directory was not prepared")
        # RTK's hook runs over the protocol, not from settings: keep its "no hook" notice out of tool output.
        return {**self._environment, "RTK_SUPPRESS_HOOK_WARNING": "1",
                **_claude_cli_credential_env(self._credential, str(self._config_dir))}

    def _arguments(self, config: AgentConfig) -> list[str]:
        settings = get_settings()
        system_append = (
            _CLAUDE_CONDUCT + "\n\n"
            "The session shows the user every image a tool returns. To deliver an image "
            "(created, rendered, converted or captured), save it as a PNG, JPEG, WebP or GIF "
            "file and open it with the Read tool."
        )
        if self._instructions:
            system_append += "\n\n" + self._instructions
        arguments = [
            claude_cli.executable(settings.agent_claude_cli), *_CLAUDE_CLI_STREAM,
            "--include-partial-messages",
            # Full access: every tool is approved over stdio without a pending request, and no
            # project setting can re-enable the bash sandbox. Only the agent's questions reach the player.
            "--permission-mode", "plan" if self._read_only else "default", "--permission-prompt-tool", "stdio",
            # See ClaudeAgentRuntime: Define deliberately avoids bwrap and enforces the smaller
            # command and tool allowlists in the permission callback.
            "--settings", json.dumps({"sandbox": {"enabled": False}}),
            # Native project discovery; cwd and these settings are not a host filesystem boundary.
            "--setting-sources=project,local",
            "--mcp-config", json.dumps({"mcpServers": {"playwright": playwright_server()}}),
            "--append-system-prompt", system_append,
            f"--model={config.model}",
            # `=` binds each value to its flag, so no value can be read as another flag.
            f"--resume={self._conversation_id}" if self._conversation_saved else f"--session-id={self._conversation_id}",
        ]
        if config.effort:
            arguments.append(f"--effort={config.effort}")
        if settings.agent_claude_disallowed_tools:
            arguments.append("--disallowedTools=" + ",".join(settings.agent_claude_disallowed_tools))
        # Only a root native plugin is explicitly loaded; others follow the project settings.
        if (self._workspace / ".claude-plugin" / "plugin.json").is_file():
            arguments.append(f"--plugin-dir={self._workspace}")
        return arguments

    def _control_handler(self, compress: HookCallback | None) -> claude_cli.ControlHandler:
        async def handle(request: dict[str, Any]) -> dict[str, Any]:
            subtype = request.get("subtype")
            if subtype == "can_use_tool":
                return await self._can_use_tool(str(request.get("tool_name")), request.get("input") or {})
            if subtype == "hook_callback" and request.get("callback_id") == _RTK_HOOK_ID and compress:
                return dict(await compress(request.get("input") or {}, request.get("tool_use_id"), {"signal": None}))
            raise RuntimeError(f"Unsupported Claude CLI request: {subtype}")

        return handle

    async def _deny_pending(self, message: str) -> None:
        for request_id, pending in list(self._pending.items()):
            if not pending.future.done():
                pending.future.set_result({"decision": "deny", "message": message})
                await self._emit(f"{pending.kind}.resolved", {
                    "requestId": request_id, "decision": "deny", "message": message,
                })
            self._pending.pop(request_id, None)

    async def _can_use_tool(self, tool_name: str, input_data: dict[str, Any]) -> dict[str, Any]:
        """Only user decisions pause the session; tool execution is automatic."""
        if tool_name != _QUESTION_TOOL:
            if self._read_only and tool_name not in _READ_ONLY_TOOLS:
                return {"behavior": "deny", "message": _definition_command_denial(
                    self._definition_api_prefix, self._workspace)}
            if self._read_only and tool_name == "Bash" and not _definition_api_command(
                input_data.get("command"), self._definition_api_prefix, self._workspace
            ):
                return {"behavior": "deny", "message": _definition_command_denial(
                    self._definition_api_prefix, self._workspace)}
            return {"behavior": "allow", "updatedInput": input_data}
        request_id = uuid4().hex
        questions = list(input_data.get("questions") or [])
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _PendingRequest(_KIND_QUESTION, future)
        try:
            await self._publish(question_request(request_id, questions))
            await self._ask(QuestionRequest(request_id, questions))
            payload = await future
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOG.error("The %s request %s could not be answered", tool_name, request_id, exc_info=error)
            return {"behavior": "deny", "message": _DENIED_MESSAGE}
        finally:
            self._pending.pop(request_id, None)
        if payload.get("decision") == "deny":
            return {"behavior": "deny", "message": payload.get("message") or _DENIED_MESSAGE}
        updated: dict[str, Any] = {
            "questions": input_data.get("questions", []),
            "answers": {key: ", ".join(value) if isinstance(value, list) else value
                        for key, value in (payload.get("answers") or {}).items()},
        }
        if payload.get("response"):
            updated["response"] = payload["response"]
        return {"behavior": "allow", "updatedInput": updated}

    async def resolve(self, request_id: str, payload: dict[str, Any]) -> None:
        """Answers one parked request. Unknown or already answered ids are indistinguishable on
        purpose — both mean there is nothing left to answer."""
        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            raise ApiException.not_found("Unknown or already answered request")
        pending.future.set_result(payload)
        if pending.kind == _KIND_QUESTION:
            await self._publish(question_resolved(request_id, payload.get("answers") or {}))
        else:
            await self._publish(permission_resolved(request_id, payload.get("decision") or "allow"))

    async def _publish(self, event: AgentEvent) -> None:
        await self._emit(event["type"], event["data"])

    async def _pump_messages(self, cli: claude_cli.ClaudeCli) -> None:
        """Translates the CLI's stream-json messages into domain events until the process ends."""
        try:
            async for message in cli.messages():
                await self._translate(message)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # A replacement first launches its successor, then cancels this old pump. Never let
            # an obsolete process fail a ready session after the successor has taken over.
            if cli is self._cli:
                await self._recover_stream(error)

    async def _translate(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if self._awaiting_first_event_at is not None:
            LOG.info("Claude CLI first event received in %.0f ms",
                     (time.perf_counter() - self._awaiting_first_event_at) * 1000)
            self._awaiting_first_event_at = None
        if kind == "rate_limit_event":
            await self._on_rate_limit(message.get("rate_limit_info") or {})
        elif self._compaction is not None:
            self._on_compaction_message(message)
        elif kind == "stream_event":
            await self._on_stream_event(message)
        elif kind == "assistant":
            await self._on_assistant_message(message)
        elif kind == "user":
            await self._on_user_message(message)
        elif kind == "result":
            await self._on_result_message(message)
        elif kind == "system" and message.get("subtype") in _TASK_SUBTYPES:
            event = _claude_task_update(self._task_tools, str(message.get("subtype")), message)
            if event is not None:
                await self._publish(event)
        elif kind == "system":
            # Whitelist useful user-facing metadata; never publish the raw initialization payload.
            data = {key: message[key] for key in
                    ("description", "summary", "status", "task_id", "tool_use_id") if key in message}
            await self._emit("agent.activity", {"kind": message.get("subtype"), **data})
        elif kind == "conversation_reset":
            self._context_input = None
            self._context_output = 0
            await self._emit("session.usage", {"context": None})
            self._task_tools.clear()
            self._reset_stream_state()
            await self._emit("agent.activity", {
                "kind": "conversation_reset", "description": "The provider cleared its conversation context.",
            })

    def _on_compaction_message(self, message: dict[str, Any]) -> None:
        """`/compact` reports a failure as a status message and always ends with a result."""
        if message.get("type") == "system" and message.get("compact_result") == "failed":
            self._compaction_error = str(message.get("compact_error") or "Compaction failed")
        elif message.get("type") == "result" and self._compaction is not None and not self._compaction.done():
            if self._compaction_error or message.get("is_error"):
                self._compaction.set_exception(RuntimeError(self._compaction_error or "Compaction failed"))
            else:
                self._compaction.set_result(None)

    async def _on_rate_limit(self, info: dict[str, Any]) -> None:
        from mic_sessions.shared import claude_usage
        reported_at = time.time()
        utilization = info.get("utilization")
        window_type = info.get("rateLimitType")
        self._rejection.update(info.get("status"), info.get("overageStatus"), info.get("resetsAt"))
        await claude_usage.remember(self._credential.connection_id, self._credential.token, window_type, {
            # A rejected window is exhausted even when the CLI omits its utilization.
            "percent": utilization * 100 if isinstance(utilization, (int, float))
            else 100 if info.get("status") == "rejected" else None,
            "window": window_type, "resetsAt": info.get("resetsAt"),
            "status": info.get("status"), "updatedAt": reported_at,
        })
        # Every plan window from the anthropic-ratelimit-unified-* headers; utilization is a fraction.
        windows = info.get("unifiedWindows")
        for name in ("five_hour", "seven_day"):
            window = windows.get(name) if isinstance(windows, dict) else None
            value = window.get("utilization") if isinstance(window, dict) else None
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                await claude_usage.remember(self._credential.connection_id, self._credential.token, name, {
                    "percent": max(0, min(100, value * 100)), "window": name,
                    "resetsAt": window.get("resetsAt"), "updatedAt": reported_at,
                })
        await self._refresh_quota()

    async def _on_stream_event(self, message: dict[str, Any]) -> None:
        raw = message.get("event") or {}
        event_type = raw.get("type")
        parent = message.get("parent_tool_use_id") or "root"
        self._stream_message_id = self._stream_ids.get(parent)
        if parent == "root" and event_type == "message_start":
            info = raw.get("message") or {}
            tokens = info.get("usage") or {}
            self._context_model = info.get("model")
            self._context_input = sum(tokens.get(key, 0) or 0 for key in
                                      ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) if tokens else None
            self._context_output = tokens.get("output_tokens", 0) or 0
            await self._emit_context_usage()
        if parent == "root" and event_type == "message_delta":
            self._context_output = (raw.get("usage") or {}).get("output_tokens", self._context_output)
            await self._emit_context_usage()
        if event_type == "message_start":
            self._stream_message_id = ((raw.get("message") or {}).get("id")) or uuid4().hex
            self._stream_ids[parent] = self._stream_message_id
            self._assistant_block_offsets[(parent, self._stream_message_id)] = 0
            return
        if event_type != "content_block_delta":
            return
        delta = raw.get("delta") or {}
        if self._stream_message_id is None:
            self._stream_message_id = uuid4().hex
        self._stream_ids[parent] = self._stream_message_id
        message_id = f"{self._stream_message_id}:{raw.get('index', 0)}"
        if delta.get("text"):
            await self._publish(_with_parent(assistant_delta(message_id, delta["text"]), parent))
        elif delta.get("thinking"):
            await self._publish(_with_parent(thinking_delta(message_id, delta["thinking"]), parent))

    async def _emit_context_usage(self) -> None:
        if self._context_input is None:
            return
        used = self._context_input + self._context_output
        window = self._context_window
        await self._emit("session.usage", {"context": {
            "percent": used / window * 100 if window else None,
            "usedTokens": used, "limitTokens": window, "updatedAt": time.time(),
        }})

    async def _on_assistant_message(self, message: dict[str, Any]) -> None:
        body = message.get("message") or {}
        parent = message.get("parent_tool_use_id") or "root"
        error = message.get("error")
        # Reuse the stream id so the final block replaces its provisional deltas in the transcript.
        message_id = self._stream_ids.get(parent) or body.get("id") or uuid4().hex
        block_key = (parent, message_id)
        # The CLI can deliver each block of one message as a separate assistant message.
        first_index = self._assistant_block_offsets.get(block_key, 0)
        # Synthetic messages (provider errors, interruptions) carry zeroed usage: never let them
        # overwrite the context measured by the last real model response.
        tokens = body.get("usage") if parent == "root" and not error else None
        input_tokens = sum(tokens.get(key, 0) or 0 for key in
                           ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) if tokens else 0
        if tokens and body.get("model") != "<synthetic>" and input_tokens > 0:
            self._context_input = input_tokens
            self._context_output = tokens.get("output_tokens", self._context_output) or 0
            await self._emit_context_usage()
        content = body.get("content") if isinstance(body.get("content"), list) else []
        for index, block in enumerate(content, start=first_index):
            block_id = f"{message_id}:{index}"
            block_type = block.get("type") if isinstance(block, dict) else None
            if block_type == "text":
                # Claude emits this sentinel when filtering a contentless assistant message.
                text = str(block.get("text") or "")
                await self._publish(_with_parent(assistant_message(
                    block_id, "" if text.strip() in {"[No message content]", "<no message>"} else text), parent))
            elif block_type == "thinking":
                await self._publish(_with_parent(thinking_message(block_id, str(block.get("thinking") or "")), parent))
            elif block_type == "tool_use":
                name, input_data = str(block.get("name")), block.get("input") or {}
                await self._publish(_with_parent(
                    tool_use(str(block.get("id")), name, _tool_title(name, input_data), input_data), parent))
            elif block_type == "server_tool_use":
                name = {"web_search": "WebSearch", "web_fetch": "WebFetch"}.get(str(block.get("name")), str(block.get("name")))
                input_data = block.get("input") or {}
                await self._publish(_with_parent(
                    tool_use(str(block.get("id")), name, _tool_title(name, input_data), input_data), parent))
            elif block_type == "advisor_tool_result":
                await self._publish(_with_parent(
                    tool_result(str(block.get("tool_use_id")), False, _result_summary(block.get("content"))), parent))
        self._assistant_block_offsets[block_key] = first_index + len(content)
        self._stream_message_id = None
        if error:
            await self._publish(self._rejection.error(error))

    async def _on_user_message(self, message: dict[str, Any]) -> None:
        content = (message.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        parent = message.get("parent_tool_use_id")
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                images = await self._result_images(block.get("content"))
                await self._publish(_with_parent(tool_result(str(block.get("tool_use_id")), bool(block.get("is_error")),
                                                             _result_summary(block.get("content")), images), parent))

    async def _result_images(self, content: Any) -> list[Image]:
        """Images a tool returned are kept for the player; their base64 never reaches the event log."""
        sources = [block["source"] for block in content if isinstance(block, dict) and block.get("type") == "image"
                   and isinstance(block.get("source"), dict) and block["source"].get("type") == "base64"
                   and isinstance(block["source"].get("data"), str)] if isinstance(content, list) else []
        if not sources:
            return []
        stored = await asyncio.to_thread(lambda: [
            session_images.save_encoded(self._workspace, source["data"]) for source in sources])
        return [image for image in stored if image is not None]

    async def _on_result_message(self, message: dict[str, Any]) -> None:
        """Only `terminalReason` is required by the contract; every other field is best effort."""
        self._conversation_saved = True
        await self._refresh_quota()
        model_usage = (message.get("modelUsage") or {}).get(self._context_model) or {}
        window = model_usage.get("contextWindow")
        if isinstance(window, int) and window > 0:
            self._context_window = window
        await self._emit_context_usage()
        await self._deny_pending("The turn ended")
        self._turn_active = False
        self._reset_stream_state()
        is_error = bool(message.get("is_error"))
        # A stopped turn ends as an error with internal diagnostics only; the footer reports it.
        errors = [error for error in message.get("errors") or [] if not str(error).startswith("[ede_diagnostic]")]
        if is_error and errors and not self._interrupted:
            await self._publish(agent_error(_result_summary("\n".join(map(str, errors)))))
        await self._publish(turn_result(
            terminal_reason="interrupted" if self._interrupted else "error" if is_error else "completed",
            subtype=message.get("subtype"),
            duration_ms=message.get("duration_ms"),
            cost_usd=message.get("total_cost_usd"),
            usage=message.get("usage"),
        ))


_CLAUDE_CLI_STREAM = ("--print", "--verbose", "--output-format", "stream-json", "--input-format", "stream-json")
_RTK_HOOK_ID = "mooi_rtk"


def _claude_cli_credential_env(credential: Credential, config_dir: str) -> dict[str, str]:
    """The player's token as the only credential the CLI can use. Never log the returned dict."""
    return {
        "CLAUDE_CODE_OAUTH_TOKEN": credential.token,
        "CLAUDE_CONFIG_DIR": config_dir,
        # Prevent inherited alternative auth from overriding this session's token.
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_AUTH_TOKEN": "",
        "CLAUDE_CODE_USE_BEDROCK": "0",
        "CLAUDE_CODE_USE_VERTEX": "0",
        "CLAUDE_CODE_USE_FOUNDRY": "0",
    }


CODEX_CAPABILITIES = AgentCapabilities(streaming=True, thinking=True, questions=True, interrupt=True, images=True,
                                       asides=True)

# Full access, like the Claude adapter: Codex never asks for approvals and runs unsandboxed
# inside the session's own clone. Only the agent's own questions reach the player.
# Codex approves nothing per call (`approvalPolicy: never`), so its file rule is instruction only.
_CODEX_CONDUCT = conduct_instructions(edit_tools="apply_patch")
_CODEX_ACCESS = {"approvalPolicy": "never", "sandbox": "danger-full-access"}
_CODEX_FILE_TOOLS = {"add": "Write", "delete": "Edit", "update": "Edit"}
# Codex collab calls other than `spawnAgent` are the main agent managing its delegates: steps.
_CODEX_COLLAB_TOOLS = {"sendInput": "MessageAgent", "sendMessage": "MessageAgent", "followupTask": "MessageAgent",
                       "resumeAgent": "ResumeAgent", "wait": "WaitAgent", "closeAgent": "CloseAgent",
                       "interruptAgent": "InterruptAgent", "listAgents": "ListAgents"}
# `shutdown` follows any end once the agent is closed and `notFound` says nothing about the work:
# neither may overwrite how the agent finished.
_CODEX_AGENT_STATUSES = {"pendingInit": "started", "running": "working", "completed": "completed",
                         "errored": "failed", "interrupted": "interrupted"}


def _codex_file_steps(item: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """One `(id, tool, input)` per file of a Codex `fileChange` item, shaped like the Claude file
    tools (`file_path`) so every provider renders an edit as its file name, never as `Edit`."""
    identity = item.get("id") or uuid4().hex
    steps = []
    for index, change in enumerate(item.get("changes") or []):
        path = change.get("path") if isinstance(change, dict) else None
        if not isinstance(path, str) or not path:
            continue
        kind = change.get("kind") if isinstance(change.get("kind"), dict) else {}
        operation = kind.get("type") if kind.get("type") in _CODEX_FILE_TOOLS else "update"
        steps.append((f"{identity}:{index}", _CODEX_FILE_TOOLS[operation],
                      {"file_path": kind.get("move_path") or path, "operation": operation,
                       "diff": change.get("diff") or ""}))
    return steps


def _codex_usage_limit(error: Any) -> AgentEvent | None:
    """Codex's structured `codexErrorInfo` tells the plan's usage limit (`usageLimitExceeded`) apart from a
    transient `rateLimitExceeded`; only the former is a quota signal. The reset comes from the account's
    rate-limit windows, which the runtime reports as `session.usage`."""
    if isinstance(error, Mapping) and error.get("codexErrorInfo") == "usageLimitExceeded":
        return quota_error("Codex reports that this account reached its usage limit.")
    return None


class CodexAgentRuntime:
    """Codex conversation adapter; vendor objects never cross the event contract.

    Like the Codex app, one session keeps one `codex app-server` and its loaded thread across turns,
    so a message starts its turn at once. The connection is replaced only when it broke or when another
    connection of the same account rotated the shared credential since it connected. It is per session,
    never per account: the SDK answers a pending question on its single reader thread, which must
    only ever block the conversation that asked.
    """

    capabilities: ClassVar[AgentCapabilities] = CODEX_CAPABILITIES
    _catalog: ClassVar[ContextVar[dict[str, Any] | None]] = ContextVar('codex_catalog', default=None)

    @staticmethod
    def configuration() -> dict[str, Any]:
        return CodexAgentRuntime._catalog.get() or {
            "id": "codex", "label": "Codex", "models": [], "defaultModel": "", "defaultEffort": None}

    @classmethod
    async def load_configuration(cls, credential: Credential, refresh: bool = False):
        from mic_sessions.shared import codex
        try:
            cls._catalog.set(await codex.models(credential, refresh=refresh))
        except Exception:
            raise ApiException(502, "Could not load Codex models. Check your connection and try again.") from None

    @classmethod
    def configure(cls, model: str | None, effort: str | None) -> AgentConfig:
        catalog = cls.configuration()
        chosen = model or catalog["defaultModel"]
        entry = next((item for item in catalog["models"] if item["id"] == chosen), None)
        if entry is None:
            raise ApiException.bad_request("Unsupported Codex model; refresh the model list")
        supported = entry["efforts"]
        preferred = catalog.get("defaultEffort") if chosen == catalog["defaultModel"] else None
        value = effort if effort is not None else preferred if preferred in supported else entry.get("defaultEffort")
        if value is not None and value not in supported:
            raise ApiException.bad_request("Unsupported effort for this model")
        return AgentConfig(chosen, value)

    def __init__(self, credential, workspace, branch, emit, ask, config, *, instructions="", environment=None,
                 read_only=False):
        self._credential, self._workspace, self._branch = credential, workspace, branch
        self._emit, self._ask, self._config = emit, ask, config
        self._instructions = instructions
        self._environment = dict(environment or {})
        self._read_only = read_only
        self._definition_api_prefix = _definition_api_prefix(instructions) if read_only else None
        self._account = None
        self._client = None
        # The credential the connection was opened with, and whether it has loaded the thread.
        self._client_token = None
        self._thread_loaded = False
        self._connect_lock = asyncio.Lock()
        self._thread_id = None
        # The thread's rollout file as the app-server reported it, or as found by `trace_sources`.
        self._thread_path: str | None = None
        self._turn_id = None
        self._task = None
        self._pending = {}
        self._loop = asyncio.get_running_loop()
        self._interrupted = False
        self._closing = False
        self._open_steps: set[str] = set()
        # Codex thread id of each delegated agent -> the `spawnAgent` call that delegated it.
        self._delegations: dict[str, str] = {}

    async def _publish(self, event):
        await self._emit(event["type"], event["data"])

    def _thread_params(self) -> dict[str, Any]:
        params = {
            "cwd": str(self._workspace),
            "model": self._config.model,
            # Codex's read-only sandbox also uses bwrap on Linux. In Define, every command
            # approval is checked against the scoped allowlist below and every file-change approval
            # is declined; untrusted mode ensures commands reach this adapter for a decision.
            **({"approvalPolicy": "untrusted", "sandbox": "danger-full-access"}
               if self._read_only else _CODEX_ACCESS),
            "developerInstructions": "\n\n".join(filter(None, [_CODEX_CONDUCT, self._instructions])),
        }
        if self._environment:
            # The account's app-server is shared by sessions: per-thread overrides scope the variables
            # to this conversation's shell commands, on top of the server's `inherit="none"` policy.
            params["config"] = {f"shell_environment_policy.set.{key}": value
                                for key, value in self._environment.items()}
        return params

    async def start(self):
        from mic_sessions.shared import codex
        # Both adapters enforce the appropriate managed workspace contract.
        await asyncio.to_thread(_validate_agent_workspace, self._workspace, self._branch)
        self._account = codex.acquire(self._credential)
        window = codex.context_window(self._credential.connection_id, self._config.model)
        if window:
            await self._emit("session.usage", {"context": {
                "percent": 0, "usedTokens": 0, "limitTokens": window, "updatedAt": time.time(),
            }})
        try:
            # The connection the first turn will reuse, opened while the session provisions.
            async with asyncio.timeout(30):
                client = await self._connection()
                snapshot = await codex.quota(self._account, client)
            await self._emit("session.usage", {"quota": snapshot})
        except Exception:
            LOG.debug("Initial Codex account usage is unavailable")
            await self._emit("session.usage", {"quota": {}})

    async def _connection(self):
        """The session's app-server, opened on first use and replaced when broken or stale."""
        from mic_sessions.shared import codex
        async with self._connect_lock:
            if self._closing or self._account is None:
                raise ApiException.conflict("Codex session is closed")
            if self._client is not None and not (self._client.alive and self._account.current(self._client_token)):
                await self._disconnect()
            if self._client is None:
                self._client, self._client_token = await codex.open_client(self._account, self._workspace, self._answer)
                self._thread_loaded = False
            return self._client

    async def _disconnect(self):
        from mic_sessions.shared import codex
        client, self._client, self._thread_loaded = self._client, None, False
        if client is not None and self._account is not None:
            try:
                await codex.close_client(self._account, client)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.debug("The Codex app-server did not close cleanly", exc_info=True)

    async def _load_thread(self, client):
        params = self._thread_params()
        if self._thread_id is None:
            thread = (await client.call("thread_start", params)).thread
            self._thread_id = thread.id
            self._thread_path = getattr(thread, "path", None)
        elif not self._thread_loaded:
            await client.call("thread_resume", self._thread_id, params)
        self._thread_loaded = True

    def trace_sources(self) -> Sequence[TraceSource]:
        """The thread's rollout file in the account's `CODEX_HOME`; `[]` until the thread exists."""
        if self._account is None or self._thread_id is None:
            return []
        path = codex_rollout(self._account.home, self._thread_id, self._thread_path)
        if path is None:
            return []
        self._thread_path = str(path)
        return [TraceSource("codex", path)]

    async def refresh_usage(self):
        """Reads the account limits on the live connection; never starts an app-server just for them."""
        from mic_sessions.shared import codex
        account, client = self._account, self._client
        if self._closing or account is None:
            return
        if client is None or not client.alive:
            if account.quota_snapshot:
                await self._emit("session.usage", {"quota": account.quota_snapshot})
            return
        async with asyncio.timeout(15):
            snapshot = await codex.quota(account, client)
        if snapshot:
            await self._emit("session.usage", {"quota": snapshot})

    async def send(self, text, images=()):
        if self._closing or self._account is None:
            raise ApiException.conflict("Codex session is closed")
        if self._task and not self._task.done():
            raise ApiException.conflict("A Codex turn is already running")
        self._interrupted = False
        # The bundled CLI reads each stored image from the session directory itself.
        items = [*({"type": "localImage", "path": str(image.path)} for image in images),
                 *([{"type": "text", "text": text}] if text else [])]
        self._task = asyncio.create_task(self._run(items))
        await asyncio.sleep(0)

    async def refresh_credential(self, credential):
        if credential.connection_id != self._credential.connection_id:
            raise ApiException.conflict("The Codex account changed. Create a new session.")
        self._credential = credential
        if self._account:
            self._account.credential = credential

    async def set_configuration(self, config):
        self._config = config
        return config

    async def _answer(self, method, params):
        from mic_sessions.shared.codex import decline
        if self._closing or self._interrupted:
            return decline(method)
        request_id = uuid4().hex
        future = self._loop.create_future()
        questions = params.get("questions", [])
        is_question = method in ("item/tool/requestUserInput", "tool/requestUserInput")
        is_permissions = method == "item/permissions/requestApproval"
        if not is_question and not is_permissions and method not in (
            "item/commandExecution/requestApproval", "item/fileChange/requestApproval"
        ):
            return decline(method)
        if self._read_only and not is_question:
            if method == "item/commandExecution/requestApproval" and _definition_api_command(
                params.get("command"), self._definition_api_prefix, self._workspace
            ):
                return {"decision": "accept"}
            await self._publish(agent_error(_definition_command_denial(
                self._definition_api_prefix, self._workspace)))
            return decline(method)
        self._pending[request_id] = (future, is_question)
        try:
            if is_question:
                normalized = [{"question": item["question"], "header": item.get("header", "Question"),
                               "multiSelect": False, "options": item.get("options") or []}
                              for item in questions]
                await self._publish(question_request(request_id, normalized))
                await self._ask(QuestionRequest(request_id, normalized))
            else:
                name = "Permissions" if is_permissions else "Bash" if "commandExecution" in method else "Edit"
                title = str(params.get("command") or params.get("reason") or name)[:120]
                await self._publish(permission_request(request_id, name, title, params))
                await self._ask(PermissionRequest(request_id, name, title, params))
            answer = await future
            if is_question:
                answers = answer.get("answers") or {}
                return {"answers": {item["id"]: {"answers": (
                    answers.get(item["question"], []) if isinstance(answers.get(item["question"]), list)
                    else [str(answers[item["question"]])] if item["question"] in answers else [])}
                    for item in questions}}
            if is_permissions:
                return {"permissions": params.get("permissions", {}) if answer.get("decision") == "allow" else {},
                        "scope": "turn"}
            return {"decision": "accept" if answer.get("decision") == "allow" else "decline"}
        finally:
            self._pending.pop(request_id, None)

    async def resolve(self, request_id, payload):
        pending = self._pending.get(request_id)
        if not pending or pending[0].done():
            raise ApiException.not_found("Unknown or already answered request")
        pending[0].set_result(payload)
        await self._publish(question_resolved(request_id, payload.get("answers") or {}) if pending[1]
                            else permission_resolved(request_id, payload.get("decision", "deny")))

    async def _deny_pending(self):
        for key, (future, question) in list(self._pending.items()):
            if not future.done():
                await self.resolve(key, {"answers": {}} if question else {"decision": "deny"})

    async def interrupt(self):
        self._interrupted = True
        await self._deny_pending()
        if self._client and self._turn_id:
            try:
                async with asyncio.timeout(10):
                    await self._client.call("turn_interrupt", self._thread_id, self._turn_id)
            except Exception:
                if self._task and not self._task.done():
                    self._task.cancel()
        elif self._task and not self._task.done():
            self._task.cancel()

    async def compact(self, instructions: str | None = None):
        from mic_sessions.shared import codex
        if self._closing or self._account is None:
            raise ApiException.conflict("Codex session is closed")
        if self._thread_id is None:
            raise ApiException.conflict("There is no conversation to compact yet")
        if self._task and not self._task.done():
            raise ApiException.conflict("A Codex turn is still running")
        client = await self._connection()
        try:
            await self._load_thread(client)
            tokens = await client.compact(self._thread_id, instructions)
        except asyncio.CancelledError:
            await self._disconnect()
            raise
        except Exception:
            if not client.alive:
                await self._disconnect()
            raise
        last = (tokens or {}).get("last") or {}
        window = (tokens or {}).get("modelContextWindow")
        used = last.get("totalTokens")
        await self._emit("session.usage", {"context": {
            "percent": used / window * 100 if used is not None and window else None,
            "usedTokens": used, "limitTokens": window, "updatedAt": time.time(),
        }})
        try:
            await self._emit("session.usage", {"quota": await codex.quota(self._account, client, refresh=True)})
        except Exception:
            LOG.debug("Codex quota is unavailable after compaction")

    async def aside(self, question):
        """Answers in an ephemeral, read-only fork of the thread on its own connection, beside any turn."""
        from mic_sessions.shared import codex
        if self._closing or self._account is None:
            raise ApiException.conflict("Codex session is closed")
        params = {**self._thread_params(), "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": True}
        async with asyncio.timeout(_ASIDE_TIMEOUT_SECONDS):
            # No request handler: anything the fork asks for is declined.
            async with codex.connected(self._account, self._workspace) as client:
                thread = (await client.call("thread_fork", self._thread_id, params) if self._thread_id
                          else await client.call("thread_start", params))
                turn = await client.call("turn_start", thread.thread.id,
                                         [{"type": "text", "text": _aside_prompt(question)}],
                                         {"model": self._config.model, "effort": self._config.effort})
                async for method, payload in client.notifications(turn.turn.id):
                    if method == "item/agentMessage/delta" and payload.get("delta"):
                        yield payload["delta"]
                    elif method == "turn/completed" and payload["turn"]["status"] != "completed":
                        raise RuntimeError("Codex could not answer the side question")

    @classmethod
    async def answer(cls, credential: Credential, config: AgentConfig, prompt: str, scratch: Path) -> str:
        """An ephemeral thread on its own app-server: live web search, no shell tool, a read-only sandbox
        on the empty `scratch` and no request handler, so any other action is declined."""
        from mic_sessions.shared import codex
        params = {"cwd": str(scratch), "model": config.model, "approvalPolicy": "never", "sandbox": "read-only",
                  "ephemeral": True, "developerInstructions": _ANSWER_INSTRUCTIONS,
                  "config": {"web_search": "live", "features.shell_tool": False}}
        account = codex.acquire(credential)
        parts: list[str] = []
        try:
            async with codex.connected(account, scratch) as client:
                thread = await client.call("thread_start", params)
                turn = await client.call("turn_start", thread.thread.id, [{"type": "text", "text": prompt}],
                                         {"model": config.model, "effort": config.effort})
                async for method, payload in client.notifications(turn.turn.id):
                    data: dict[str, Any] = payload if isinstance(payload, dict) else {}
                    item = data.get("item") if isinstance(data.get("item"), dict) else None
                    if method == "item/completed" and isinstance(item, dict) and item.get("type") == "agentMessage":
                        parts.append(str(item.get("text") or ""))
                    elif method == "turn/completed" and isinstance(ended := data.get("turn"), dict) \
                            and ended.get("status") != "completed":
                        raise RuntimeError("Codex could not answer")
        finally:
            codex.release(account)
        return _answer_text(parts)

    async def recover(self):
        """A broken connection already ended its turn: drop it so the next turn reconnects and resumes
        the thread, with the workspace and the account in place again."""
        from mic_sessions.shared import codex
        if self._closing:
            raise ApiException.conflict("Codex session is closed")
        await asyncio.to_thread(_validate_agent_workspace, self._workspace, self._branch)
        if self._account is None:
            self._account = codex.acquire(self._credential)
        async with self._connect_lock:
            await self._disconnect()

    async def close(self):
        from mic_sessions.shared import codex
        self._closing = True
        await self._deny_pending()
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        async with self._connect_lock:
            await self._disconnect()
        if self._account:
            codex.release(self._account)
            self._account = None

    async def _run(self, items):
        from mic_sessions.shared import codex
        terminal = "error"
        started = time.monotonic()
        usage = None
        try:
            client = await self._start_turn(items)
            if self._interrupted:
                await client.call("turn_interrupt", self._thread_id, self._turn_id)
            async for method, payload in client.notifications(self._turn_id):
                if method == "turn/completed":
                    status = payload["turn"]["status"]
                    terminal = "completed" if status == "completed" else "interrupted" if status == "interrupted" else "error"
                    if terminal == "error":
                        turn = payload.get("turn")
                        await self._publish(_codex_usage_limit(turn.get("error") if isinstance(turn, dict) else None)
                                            or agent_error("Codex could not complete the turn. "
                                                           "Check your account and selected model."))
                elif method == "thread/tokenUsage/updated":
                    tokens = payload.get("tokenUsage") or {}
                    usage = tokens.get("last")
                    window = tokens.get("modelContextWindow")
                    used = (usage or {}).get("totalTokens")
                    await self._emit("session.usage", {"context": {
                        "percent": used / window * 100 if used is not None and window else None,
                        "usedTokens": used, "limitTokens": window, "updatedAt": time.time(),
                    }})
                else:
                    await self._event(method, payload)
            # Best effort, once per turn; shared account cache bounds short-turn traffic.
            try:
                quota = await codex.quota(self._account, client)
                await self._emit("session.usage", {"quota": quota})
            except Exception:
                LOG.debug("Codex quota is unavailable")
            await codex.persist(self._account)
        except asyncio.CancelledError:
            terminal = "interrupted"
            # Its reader may still be blocked on this turn: never reuse the connection.
            await self._disconnect()
        except Exception:
            if self._client is not None and not self._client.alive:
                await self._disconnect()
            await self._publish(agent_error("Codex could not complete the turn. Check your account connection and try again."))
        finally:
            self._turn_id = None
            await self._deny_pending()
            if not self._closing:
                await self._publish(turn_result("interrupted" if self._interrupted else terminal,
                                               duration_ms=int((time.monotonic() - started) * 1000), usage=usage))

    async def _start_turn(self, items):
        """Starts the turn on the session's connection. A reused connection that fails before the turn
        starts is replaced once: a dead app-server never costs the user's message."""
        for attempt in range(2):
            reused = self._client is not None
            client = await self._connection()
            try:
                await self._load_thread(client)
                turn = await client.call("turn_start", self._thread_id, items,
                                         {"model": self._config.model, "effort": self._config.effort})
            except Exception:
                async with self._connect_lock:
                    await self._disconnect()
                if not reused or attempt:
                    raise
                LOG.info("Codex connection was unusable; reconnecting for this turn")
                continue
            self._turn_id = turn.turn.id
            return client
        raise RuntimeError("unreachable")

    async def _event(self, method, payload):
        item_id = payload.get("itemId", "")
        if method == "item/agentMessage/delta":
            await self._publish(assistant_delta(item_id, payload.get("delta", "")))
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            await self._publish(thinking_delta(item_id, payload.get("delta", "")))
        elif method in ("item/started", "item/completed"):
            item = payload.get("item", {})
            kind, identity = item.get("type"), item.get("id", uuid4().hex)
            done = method == "item/completed"
            if kind == "agentMessage" and done:
                await self._publish(assistant_message(identity, item.get("text", "")))
            elif kind == "reasoning" and done:
                await self._publish(thinking_message(identity, "\n".join(item.get("summary") or item.get("content") or [])))
            elif kind == "fileChange":
                await self._file_change(item, done)
            elif kind in ("imageGeneration", "imageView"):
                await self._image_item(item, done)
            elif kind == "collabAgentToolCall":
                await self._collab_item(item, done)
            elif kind not in ("agentMessage", "reasoning", "userMessage", "contextCompaction"):
                name = {"commandExecution": "Bash", "webSearch": "WebSearch"}.get(kind, kind or "Tool")
                if not done:
                    await self._publish(tool_use(identity, name, _tool_title(name, item), item))
                else:
                    await self._publish(tool_result(identity, item.get("status") in ("failed", "declined")
                                                   or item.get("exitCode") not in (None, 0),
                                                   _result_summary(item.get("aggregatedOutput") or item)))
        elif method == "error" and not payload.get("willRetry"):
            await self._publish(_codex_usage_limit(payload.get("error")) or agent_error(
                "Codex reported an error. Retry or reconnect your account."))

    async def _collab_item(self, item, done):
        """Codex delegation. A `spawnAgent` call becomes the delegation itself, outliving its call
        (the agent keeps working after it); the other collab calls are steps of the main agent, and
        the agent states they report update each delegation. Codex streams a delegate's own activity
        on a turn of its own thread, which never reaches this turn."""
        identity = item.get("id") or uuid4().hex
        tool = item.get("tool")
        failed = item.get("status") in ("failed", "interrupted")
        if tool == "spawnAgent":
            if identity not in self._open_steps:
                self._open_steps.add(identity)
                prompt = str(item.get("prompt") or "")
                input_data = {key: value for key, value in (
                    ("prompt", prompt), ("model", item.get("model")), ("reasoningEffort", item.get("reasoningEffort")),
                ) if value}
                await self._publish(tool_use(identity, "Agent", (prompt.strip().splitlines() or ["Delegated task"])[0][:_TITLE_LIMIT],
                                             input_data))
                await self._publish(subagent_updated(identity, status="started", detached=True, streamsActivity=False))
            for thread in item.get("receiverThreadIds") or []:
                self._delegations[thread] = identity
            if done and failed:
                await self._publish(subagent_updated(identity, status="failed",
                                                     summary="Codex could not start the agent."))
        else:
            name = _CODEX_COLLAB_TOOLS.get(tool, "Agent" + str(tool or "Tool"))
            if identity not in self._open_steps:
                self._open_steps.add(identity)
                count = len(item.get("receiverThreadIds") or [])
                title = str(item.get("prompt") or "") or f"{count} agent{'s' if count != 1 else ''}"
                await self._publish(tool_use(identity, name, title.strip()[:_TITLE_LIMIT],
                                             {"prompt": item.get("prompt")} if item.get("prompt") else {}))
            if done:
                self._open_steps.discard(identity)
                states = item.get("agentsStates") or {}
                summary = "\n\n".join(f"{state.get('status')}: {state.get('message')}" if state.get("message")
                                       else str(state.get("status")) for state in states.values()) or str(item.get("status"))
                await self._publish(tool_result(identity, failed, _result_summary(summary)))
        for thread, state in (item.get("agentsStates") or {}).items():
            delegation = self._delegations.get(thread)
            status = _CODEX_AGENT_STATUSES.get(state.get("status")) if isinstance(state, dict) else None
            if delegation and status:
                message = state.get("message")
                await self._publish(subagent_updated(
                    delegation, agentId=thread, status=status,
                    summary=message if isinstance(message, str) and message and status in ("completed", "failed") else None))

    async def _image_item(self, item, done):
        """A native generation renders as `ImageGeneration` and a viewed file as `ViewImage`. The
        item carries the generated image as base64: only its stored metadata reaches the event log.
        A step first seen on completion still gets its `tool.use` before its result."""
        identity = item.get("id") or uuid4().hex
        generation = item.get("type") == "imageGeneration"
        prompt = item.get("revisedPrompt") or ""
        name, input_data = ((IMAGE_GENERATION_TOOL, {"prompt": prompt} if prompt else {}) if generation
                            else (VIEW_IMAGE_TOOL, {"path": str(item.get("path") or "")}))
        if identity not in self._open_steps:
            self._open_steps.add(identity)
            title = (prompt or "Generating image") if generation else _tool_title(name, input_data)
            await self._publish(tool_use(identity, name, title[:_TITLE_LIMIT], input_data))
        if not done:
            return
        self._open_steps.discard(identity)
        failure = item.get("failure") or {}
        failed = bool(failure) or item.get("status") in ("failed", "declined")
        saved = item.get("savedPath") if generation else input_data["path"]
        source = Path(saved) if isinstance(saved, str) and saved else None

        def store() -> Image | None:
            image = session_images.save_encoded(self._workspace, item.get("result") or "") if generation else None
            if image is None and source is not None and source.is_absolute():
                image = session_images.save_file(self._workspace, source)
            return image

        image = None if failed else await asyncio.to_thread(store)
        if image is not None:
            summary = prompt or (source.name if source else "")
        elif failure.get("type") == "usageLimitExceeded":
            summary = "The image generation limit was reached. Try again later."
        elif generation:
            summary = "Codex could not generate the image."
        else:
            summary = "The image could not be displayed."
        await self._publish(tool_result(identity, failed or (generation and image is None), summary,
                                        [image] if image else []))

    async def _file_change(self, item, done):
        """One step per changed file. The file list may only be complete once the patch applied, so a
        file first seen on completion still gets its `tool.use` before its result."""
        steps = _codex_file_steps(item)
        failed = item.get("status") in ("failed", "declined")
        for identity, name, input_data in steps:
            if identity not in self._open_steps:
                self._open_steps.add(identity)
                await self._publish(tool_use(identity, name, _tool_title(name, input_data), input_data))
            if done:
                self._open_steps.discard(identity)
                await self._publish(tool_result(identity, failed, _result_summary(input_data["diff"] or item.get("status") or "")))
        if not steps and done:
            identity = item.get("id") or uuid4().hex
            await self._publish(tool_use(identity, "Edit", "File changes", {}))
            await self._publish(tool_result(identity, failed, _result_summary(item)))


# --- Antigravity ---------------------------------------------------------------------------------

# Every session feature through the stream-json CLI: questions come back over the `PreToolUse` hook
# bridge, images go in by path, thinking is read per completed step from the brain transcript. Like
# the other adapters every tool runs without a card, so no permission requests; no side questions
# (print mode has no isolated, tool-less fork of a conversation).
ANTIGRAVITY_CAPABILITIES = AgentCapabilities(streaming=True, thinking=True, questions=True, interrupt=True,
                                             images=True)

# The tool names the model sees (`init.tools`); the stream reports the same calls by action name.
_ANTIGRAVITY_CONDUCT = conduct_instructions(
    edit_tools="the write_to_file, replace_file_content and multi_replace_file_content tools")
_ANTIGRAVITY_GUIDANCE = (
    "The session shows the user every image you open with the view_file tool. To deliver an image "
    "(created, rendered, converted or captured), save it as a PNG, JPEG, WebP or GIF file and open it "
    "with view_file.\n\n"
    "Commands run without a terminal attached: prefer non-interactive flags (for example `--yes` or "
    "`CI=1`) and never start a command that waits for keyboard input."
)
# agy tools (stream action names and `init.tools` names) -> the shared tool vocabulary.
_ANTIGRAVITY_TOOLS = {
    "run_command": "Bash", "read_file": "Read", "view_file": "Read", "view_file_outline": "Read",
    "view_code_item": "Read", "write_file": "Write", "write_to_file": "Write", "edit_file": "Edit",
    "replace_file_content": "Edit", "multi_replace_file_content": "Edit", "sed_file": "Edit",
    "notebook_edit": "NotebookEdit", "list_dir": "LS", "grep_search": "Grep", "find_by_name": "Glob",
    "search_web": "WebSearch", "read_url_content": "WebFetch", "read_url": "WebFetch",
}
# File tools render as edits with their content: their `tool.use` waits for the full arguments the hook
# received (the stream's parameters are abridged), at the latest until the step ends.
_ANTIGRAVITY_EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
_ANTIGRAVITY_PATH_KEYS = ("Path", "AbsolutePath", "TargetFile", "FilePath", "File", "path", "file_path")
_ANTIGRAVITY_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
# Mooi's own record of every frame it received (plus its prompts, process starts and compactions): the
# raw material of the Trace tab and of *Download log*. Bounded, so a runaway turn cannot fill the disk.
_ANTIGRAVITY_FRAMES = "stream.jsonl"
_ANTIGRAVITY_FRAMES_LIMIT = 64 * 1024 * 1024
_ANTIGRAVITY_HOOK_ARGS_LIMIT = 256
# How often the brain transcripts (thinking, delegated agents) are read while something is running, and
# how long a delegated agent may stay silent outside a turn before it is no longer watched.
_ANTIGRAVITY_POLL_SECONDS = 1.0
_ANTIGRAVITY_IDLE_POLL_SECONDS = 3.0
_ANTIGRAVITY_DELEGATION_IDLE_SECONDS = 15 * 60


def _antigravity_mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _antigravity_value(params: Mapping[str, Any], *keys: str) -> Any:
    return next((params[key] for key in keys if params.get(key) not in (None, "", [], {})), None)


def _antigravity_tool(name: str, params: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """`(name, input)` of an agy tool call in the shared vocabulary (`file_path`, `command`, `pattern`…),
    so every provider renders a step alike; unknown tools keep their own name and parameters."""
    shared = _ANTIGRAVITY_TOOLS.get(name)
    if shared is None:
        return name or "Tool", {key: value for key, value in params.items()
                                if isinstance(value, (str, int, float, bool, list, dict))}
    path = _antigravity_value(params, *_ANTIGRAVITY_PATH_KEYS)
    input_data: dict[str, Any]
    if shared == "Bash":
        input_data = {"command": _antigravity_value(params, "CommandLine", "Command", "command"),
                      "description": _antigravity_value(params, "toolSummary", "Description")}
    elif shared == "Write":
        input_data = {"file_path": path, "content": _antigravity_value(params, "Content", "CodeContent", "content")}
    elif shared == "Edit":
        chunks = params.get("ReplacementChunks")
        edits = [{"old_string": str(chunk.get("TargetContent") or ""), "new_string": str(chunk.get("ReplacementContent") or "")}
                 for chunk in chunks if isinstance(chunk, dict)] if isinstance(chunks, list) else []
        if edits:
            shared, input_data = "MultiEdit", {"file_path": path, "edits": edits}
        else:
            input_data = {"file_path": path,
                          "old_string": _antigravity_value(params, "TargetContent", "OldString", "old_string"),
                          "new_string": _antigravity_value(params, "ReplacementContent", "NewString", "new_string")}
    elif shared in ("Read", "NotebookEdit"):
        input_data = {"notebook_path" if shared == "NotebookEdit" else "file_path": path}
    elif shared == "LS":
        input_data = {"path": _antigravity_value(params, "DirectoryPath", *_ANTIGRAVITY_PATH_KEYS)}
    elif shared == "Grep":
        input_data = {"pattern": _antigravity_value(params, "Query", "Pattern", "SearchPattern"),
                      "path": _antigravity_value(params, "SearchPath", "SearchDirectory", *_ANTIGRAVITY_PATH_KEYS)}
    elif shared == "Glob":
        input_data = {"pattern": _antigravity_value(params, "Pattern", "Query"),
                      "path": _antigravity_value(params, "SearchDirectory", "SearchPath", *_ANTIGRAVITY_PATH_KEYS)}
    elif shared == "WebSearch":
        input_data = {"query": _antigravity_value(params, "query", "Query")}
    else:
        input_data = {"url": _antigravity_value(params, "Url", "URL", "url")}
    return shared, {key: value for key, value in input_data.items() if value not in (None, "", [])}


def _antigravity_answer(questions: Sequence[Mapping[str, Any]], payload: Mapping[str, Any]) -> str:
    """The player's answers as the one text agy reads back from the hook's reason."""
    answers = _antigravity_mapping(payload.get("answers"))
    parts = []
    for question in questions:
        value = answers.get(str(question.get("question") or ""))
        text = ", ".join(map(str, value)) if isinstance(value, list) else str(value or "")
        parts.append(text if len(questions) == 1 else f"{question.get('question')}: {text}")
    if payload.get("response"):
        parts.append(str(payload["response"]))
    return "\n".join(part for part in parts if part) or "(no answer)"


def _antigravity_reason(text: str) -> str | None:
    """A user-facing reason for a known agy failure (its own wording, the API's, or a stderr line)."""
    lowered = text.lower()
    if any(word in lowered for word in ("authentication", "unauthenticated", "log in", "login", "sign in", "401")):
        return "Antigravity needs the account to sign in with Google again. Reconnect it in your agent accounts."
    if _antigravity_limited(text):
        return "Antigravity reports that this account reached its usage limit. Try again later or switch model."
    if "model" in lowered and any(word in lowered for word in ("unknown", "not available", "has no", "conflicts")):
        return "The selected Antigravity model or effort is not available for this account. Choose another one."
    return None


def _antigravity_limited(text: str) -> bool:
    """agy's wording of a refusal for limits: an exhausted quota or a transient rate limit alike."""
    lowered = text.lower()
    return any(word in lowered for word in ("quota", "resource_exhausted", "rate limit", "429", "usage limit"))


def _antigravity_exhausted(quota: Mapping[str, Any]) -> tuple[bool, float | None]:
    """Whether agy's own `/usage` buckets of the selected model's family are spent, and when the
    earliest spent one resets: the structured evidence that tells quota from a transient 429."""
    spent = [window for name, window in quota.items() if name in ("five_hour", "seven_day")
             and isinstance(window, Mapping) and isinstance(window.get("percent"), (int, float))
             and window["percent"] >= 100]
    resets = [reset for window in spent if (reset := _epoch(window.get("resetsAt"))) is not None]
    return bool(spent), min(resets, default=None)


def _antigravity_message(text: str) -> str:
    return _antigravity_reason(text) or "Antigravity could not complete the turn. Retry, or check your account and selected model."


def _antigravity_failure(error: BaseException) -> str:
    if isinstance(error, antigravity.AntigravityError):
        reason = _antigravity_reason(error.detail)
        if reason:
            return reason
        if "sign" in error.cause:
            return "The Antigravity sign-in is no longer valid. Sign in with Google again in your agent accounts."
        return f"Antigravity could not continue ({error.cause}). Check your account connection and try again."
    return "Antigravity could not complete the turn. Check your account connection and try again."


def _antigravity_usage(previous: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any] | None:
    """One turn's tokens: agy reports the conversation's running totals, so a turn is the difference."""
    def delta(key: str) -> int | None:
        now, before = current.get(key), previous.get(key) or 0
        return max(0, now - before) if isinstance(now, int) and isinstance(before, int) else None
    usage = {"input_tokens": delta("input_tokens"), "output_tokens": delta("output_tokens"),
             "cache_read_input_tokens": delta("cache_read_tokens"), "thinking_tokens": delta("thinking_tokens")}
    return usage if any(value is not None for value in usage.values()) else None


@dataclass
class _AntigravityDelegation:
    """One agent agy delegated to (`invoke_subagent`): its card, its transcript and its open steps."""

    tool_use_id: str
    reader: antigravity.TranscriptReader
    tools: list[str]
    seen_at: float
    done: bool = False


class AntigravityCliAgentRuntime:
    """Antigravity through its own CLI (`agy -p= --input-format stream-json --output-format stream-json`).

    One long-lived process per session takes one turn per stdin line (Mooi's queue stays the only queue)
    and prints `init` / `step_update` / `result` frames. Print mode has a single data-directory knob, so
    the session owns a private `HOME` (sign-in bundle, conversations, brain transcripts, Mooi's
    instructions and its `PreToolUse` hook), removed on close. Everything the stream cannot do runs as a
    one-shot process on that home while no stream process holds the conversation (agy does not lock it):
    compaction (`/compact`), and the model or effort, which are launch flags, so a change relaunches the
    process resuming the conversation (`--conversation`). Interrupt is a Ctrl-C that ends the process;
    the next one resumes. agy renews its Google sign-in itself, so the bundle is written back to the
    platform after every process exit.
    """

    capabilities: ClassVar[AgentCapabilities] = ANTIGRAVITY_CAPABILITIES
    _catalog: ClassVar[ContextVar[dict[str, Any] | None]] = ContextVar('antigravity_catalog', default=None)
    _catalogs: ClassVar[dict[str, tuple[float, dict[str, Any]]]] = {}

    @classmethod
    async def load_configuration(cls, credential: Credential, refresh: bool = False) -> None:
        """The account's models as `agy models` lists them, from a throwaway home holding its sign-in."""
        cached = cls._catalogs.get(credential.connection_id or '')
        if not refresh and cached and cached[0] > time.monotonic():
            cls._catalog.set(cached[1])
            return
        settings = get_settings()
        with tempfile.TemporaryDirectory(prefix="mooi-agy-models-") as scratch:
            home = Path(scratch)
            try:
                await asyncio.to_thread(antigravity.prepare_home, home, credential, browser=False, hooks=False)
                models = await antigravity.models(settings.agent_antigravity_cli, home,
                                                  env=antigravity.environment(home), refresh=True)
            except antigravity.AntigravityError as error:
                LOG.warning("Could not load Antigravity models: %s", error.cause)
                raise ApiException(502, _antigravity_failure(error)) from None
            except Exception:
                LOG.exception("Could not load Antigravity models")
                raise ApiException(502, "Could not load Antigravity models. Check your account connection and try again.") from None
            finally:
                await _antigravity_write_back(home, credential)
        if not models:
            raise ApiException(502, "Antigravity returned no available models. Check your account connection and try again.")
        default = next((item for item in models if item["id"] == settings.agent_antigravity_model), models[0])
        catalog = {"id": "antigravity", "label": "Antigravity", "models": models,
                   "defaultModel": default["id"], "defaultEffort": settings.agent_antigravity_effort}
        if credential.connection_id:
            for key, (expires, _) in list(cls._catalogs.items()):
                if expires < time.monotonic():
                    cls._catalogs.pop(key, None)
            if len(cls._catalogs) >= 1024:
                cls._catalogs.pop(next(iter(cls._catalogs)))
            cls._catalogs[credential.connection_id] = (time.monotonic() + 300, catalog)
        cls._catalog.set(catalog)

    @classmethod
    def configuration(cls) -> dict[str, Any]:
        return cls._catalog.get() or {"id": "antigravity", "label": "Antigravity", "models": [],
                                      "defaultModel": "", "defaultEffort": None}

    @classmethod
    def configure(cls, model: str | None, effort: str | None) -> AgentConfig:
        """A base model (`gemini-4-argon`) and one of its efforts: agy resolves `<base>-<effort>`."""
        catalog = cls.configuration()
        chosen = model or catalog["defaultModel"]
        entry = next((item for item in catalog["models"] if item["id"] == chosen), None)
        if entry is None:
            raise ApiException.bad_request("Unsupported Antigravity model; refresh the model list")
        supported = entry["efforts"]
        preferred = catalog.get("defaultEffort") if chosen == catalog["defaultModel"] else None
        value = effort if effort is not None else preferred if preferred in supported else entry.get("defaultEffort")
        if value is not None and value not in supported:
            raise ApiException.bad_request("Unsupported effort for this model")
        return AgentConfig(chosen, value)

    def __init__(self, credential: Credential, workspace: Path, branch: str, emit: Emit, ask: Ask,
                 config: AgentConfig, *, instructions: str = "", environment: Mapping[str, str] | None = None,
                 read_only: bool = False) -> None:
        self._credential, self._workspace, self._branch = credential, workspace, branch
        self._emit, self._ask, self._config = emit, ask, config
        self._instructions = instructions
        self._environment = dict(environment or {})
        self._read_only = read_only
        self._definition_api_prefix = _definition_api_prefix(instructions) if read_only else None
        self._home: Path | None = None
        # The sign-in bundle the home holds as far as this runtime knows (written or read back).
        self._home_token: str | None = None
        self._credential_lock = asyncio.Lock()
        self._bridge: antigravity.HookBridge | None = None
        self._stream: antigravity.Stream | None = None
        self._stream_config: AgentConfig | None = None
        self._streams: set[antigravity.Stream] = set()
        # Streams this runtime is ending on purpose (close, interrupt, relaunch): their exit is no failure.
        self._stopping: set[antigravity.Stream] = set()
        self._pumps: dict[antigravity.Stream, asyncio.Task[None]] = {}
        self._stream_lock = asyncio.Lock()
        self._recovery_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._watch: asyncio.Task[None] | None = None
        self._pending: dict[str, _PendingRequest] = {}
        self._conversation_id: str | None = None
        # A conversation is resumed (`--conversation`) only once a turn ended in it.
        self._conversation_saved = False
        self._turn_active = False
        self._turn_started = 0.0
        self._interrupted = False
        self._closing = False
        self._totals: dict[str, Any] = {}
        self._last_quota: dict[str, Any] | None = None
        # Stream step index -> (message id, text so far) of an assistant response still streaming.
        self._messages: dict[int, tuple[str, list[str]]] = {}
        # Stream step index -> tool call id of a step whose `tool.use` is out and whose result is not.
        self._open_tools: dict[int, str] = {}
        # Stream step index -> (call id, name, parameters) of a file step waiting for its full arguments.
        self._deferred_tools: dict[int, tuple[str, str, dict[str, Any]]] = {}
        # (conversation id, step index) -> (tool name, full arguments) the hook received.
        self._hook_args: dict[tuple[str, int], tuple[str, dict[str, Any]]] = {}
        self._delegations: dict[str, _AntigravityDelegation] = {}
        self._thinking: antigravity.TranscriptReader | None = None
        self._transcript_lock = asyncio.Lock()
        self._frames: Any = None
        self._frames_bytes = 0

    # --- lifecycle ---

    async def start(self) -> None:
        started_at = time.perf_counter()
        self._workspace = await asyncio.to_thread(self._validate_workspace)
        if self._home is None:
            self._home = await asyncio.to_thread(self._create_home)
        instructions = "\n\n".join(filter(None, [_ANTIGRAVITY_CONDUCT, _ANTIGRAVITY_GUIDANCE, self._instructions]))
        try:
            await asyncio.to_thread(
                antigravity.prepare_home, self._home, self._credential, instructions=instructions,
                allow=("read_file(*)", "command(*)") if self._read_only else antigravity.ALLOW_RULES)
            self._home_token = self._credential.token
            if self._bridge is None:
                self._bridge = antigravity.HookBridge(self._on_hook)
            await self._bridge.start()
            await asyncio.to_thread(self._open_frames)
            async with self._stream_lock:
                await asyncio.gather(self._launch(), self._refresh_quota())
        except antigravity.AntigravityError as error:
            await self._publish(agent_error(_antigravity_failure(error)))
            raise
        await self._emit_context(0)
        LOG.info("Antigravity CLI runtime connected in %.0f ms", (time.perf_counter() - started_at) * 1000)

    async def close(self) -> None:
        self._closing = True
        for task in (self._watch, *self._tasks):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        await asyncio.gather(*(task for task in (self._watch, *self._tasks)
                               if task is not None and task is not asyncio.current_task()), return_exceptions=True)
        await self._deny_pending("The session was closed")
        if self._bridge is not None:
            self._bridge.deny_pending("The session was closed")
        for stream in tuple(self._streams):
            self._stopping.add(stream)
            # Briefly, then terminated (an interrupt, for agy, which saves the conversation): close()
            # always ends the process (the group is killed last), so the workspace is free.
            await stream.close(timeout=2)
        for pump in tuple(self._pumps.values()):
            if pump is not asyncio.current_task():
                pump.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await pump
        self._stream = None
        if self._bridge is not None:
            await self._bridge.close()
        await self._sync_credential()
        self._close_frames()
        await self._cleanup_home()

    async def recover(self) -> None:
        """Relaunches the CLI resuming the conversation. Serialized: the failed pump and a failed delivery
        may both try at once."""
        if self._closing:
            raise ApiException.conflict("Antigravity session is closed")
        async with self._recovery_lock:
            if self._home is None or self._bridge is None:
                await self.start()
                return
            await self._deny_pending(_INTERRUPTED_MESSAGE)
            self._bridge.deny_pending(_INTERRUPTED_MESSAGE)
            async with self._stream_lock:
                # A process that is up on the current configuration (a message relaunched it meanwhile) stays.
                await self._ensure_stream()
            self._turn_active = False
            self._interrupted = False
            await self._close_open_steps()

    async def _recover_stream(self, error: BaseException) -> None:
        """A broken process loses only its running turn: relaunch with backoff, resuming the
        conversation, and fail the session only when every attempt does. Runs on the failed pump."""
        LOG.error("The Antigravity CLI stream failed: %s", getattr(error, "cause", None) or type(error).__name__)
        turn_active = self._turn_active
        await self._deny_pending(_INTERRUPTED_MESSAGE)
        if self._bridge is not None:
            self._bridge.deny_pending(_INTERRUPTED_MESSAGE)
        await self._close_open_steps()
        cause = error.cause if isinstance(error, antigravity.AntigravityError) else "the agent stream broke"
        reason = _antigravity_reason(error.detail) if isinstance(error, antigravity.AntigravityError) else None
        await self._publish(agent_error(reason or (
            f"{_INTERRUPTED_MESSAGE} ({cause}). Restoring the conversation; the workspace and its changes are kept.")))
        attempts = get_settings().agent_recovery_attempts
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(2 ** attempt)
            try:
                await self.recover()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.warning("Antigravity CLI relaunch attempt %s/%s failed", attempt + 1, attempts, exc_info=True)
                continue
            LOG.info("Antigravity CLI stream recovered after %s attempt(s)", attempt + 1)
            await self._emit("agent.activity", {
                "kind": "stream_recovered",
                "description": "Reconnected and restored the conversation. Send a message to continue.",
            })
            if turn_active:
                await self._publish(turn_result("error", subtype="stream_interrupted"))
            return
        self._turn_active = False
        await self._publish(session_status(STATUS_FAILED, RECOVERABLE_DETAIL))

    # --- conversation ---

    async def send(self, text: str, images: Sequence[Image] = ()) -> None:
        if self._closing or self._home is None:
            raise ApiException.conflict("Antigravity session is closed")
        if self._turn_active:
            raise ApiException.conflict("An Antigravity turn is already running")
        started_at = time.perf_counter()
        async with self._stream_lock:
            stream = await self._ensure_stream()
        prompt = await asyncio.to_thread(self._prompt, text, images)
        # Whatever the transcripts still hold belongs to the previous turn, which has already ended.
        await self._poll_transcripts(publish=False)
        self._interrupted = False
        self._turn_active = True
        self._turn_started = time.monotonic()
        self._record({"event": "mooi.user", "text": prompt})
        try:
            await stream.send(prompt)
        except BaseException:
            self._turn_active = False
            raise
        self._start_watch()
        LOG.info("Antigravity CLI turn submitted in %.0f ms", (time.perf_counter() - started_at) * 1000)

    def _prompt(self, text: str, images: Sequence[Image]) -> str:
        """Stream-json input is text only: each image is saved in the home's private attachment directory,
        which the agent may read, and named in the prompt for it to open. Blocking."""
        if not images or self._home is None:
            return text
        paths = [antigravity.save_attachment(self._home, image.path.read_bytes(), image.path.suffix or ".png")
                 for image in images]
        note = ("The user attached these images. Open each one with the view_file tool before you answer:\n"
                + "\n".join(f"- {path}" for path in paths))
        return f"{text}\n\n{note}" if text else note

    async def interrupt(self) -> None:
        """A Ctrl-C: agy ends the turn (`interrupted`) and exits; the conversation stays and the next
        process resumes it, launched right away so the next message does not wait for it."""
        self._interrupted = True
        await self._deny_pending("The turn was interrupted")
        if self._bridge is not None:
            self._bridge.deny_pending("The turn was interrupted")
        stream = self._stream
        if stream is None or not stream.alive or not self._turn_active:
            return
        self._stopping.add(stream)
        await stream.interrupt()
        self._spawn(self._relaunch())

    async def compact(self, instructions: str | None = None) -> None:
        """agy's `/compact` as a one-shot process on the conversation, once the stream process exited
        (slash commands end a stream session and agy does not lock a conversation). It summarizes the
        conversation into a checkpoint the next process resumes from. agy takes no instructions for it."""
        if self._closing or self._home is None:
            raise ApiException.conflict("Antigravity session is closed")
        if not self._conversation_saved or self._conversation_id is None:
            raise ApiException.conflict("There is no conversation to compact yet")
        if self._turn_active:
            raise ApiException.conflict("An Antigravity turn is still running")
        if instructions:
            LOG.info("Antigravity compaction takes no instructions; compacting without them")
        async with self._stream_lock:
            if self._stream is not None:
                await self._retire(self._stream)
                self._stream = None
            await self._restore_credential()
            self._record({"event": "mooi.compact", "phase": "started", "conversation_id": self._conversation_id})
            try:
                result = await antigravity.compact(
                    self._binary(), self._home, self._conversation_id, cwd=self._workspace, env=self._process_env(),
                    model=self._config.model, effort=self._config.effort)
            finally:
                await self._sync_credential()
            self._record({"event": "mooi.compact", "phase": "completed", "result": result})
            if isinstance(result.get("usage"), dict):
                self._totals = result["usage"]
        await self._emit("session.usage", {"context": None})
        self._spawn(self._relaunch())
        self._spawn(self._refresh_quota(refresh=True))

    async def set_configuration(self, config: AgentConfig) -> AgentConfig:
        """Model and effort are launch flags: a change relaunches the process on the conversation."""
        if config == self._config:
            return self._config
        self._config = config
        if not self._turn_active and self._home is not None and not self._closing:
            async with self._stream_lock:
                await self._ensure_stream()
            self._spawn(self._refresh_quota())
        return self._config

    async def refresh_credential(self, credential: Credential) -> None:
        """agy renews its sign-in itself and this runtime writes it back; a different bundle from the
        platform (another session's renewal) replaces the home's at the next process launch."""
        if credential.connection_id != self._credential.connection_id:
            raise ApiException.conflict("The Antigravity account changed. Create a new session.")
        if credential.token != self._credential.token:
            self._credential = credential

    async def refresh_usage(self) -> None:
        if not self._closing:
            await self._refresh_quota()

    async def aside(self, question: str) -> AsyncIterator[str]:
        raise ApiException.conflict("Side questions are not available for Antigravity sessions")
        yield ""  # pragma: no cover - makes this an async generator like the protocol's

    @classmethod
    async def answer(cls, credential: Credential, config: AgentConfig, prompt: str, scratch: Path) -> str:
        """A throwaway home with no hook, no MCP server and a single allow rule, `read_url(*)`: headless agy
        soft-denies every other action (files, commands) and searches the web without one. A sign-in agy
        renewed there is saved before the caller removes it."""
        home, workspace = scratch / "home", scratch / "workspace"
        workspace.mkdir(mode=0o700)
        stream: antigravity.Stream | None = None
        parts: dict[int, list[str]] = {}
        try:
            await asyncio.to_thread(antigravity.prepare_home, home, credential, instructions=_ANSWER_INSTRUCTIONS,
                                    browser=False, hooks=False, allow=("read_url(*)",))
            stream = antigravity.Stream(get_settings().agent_antigravity_cli, home, cwd=workspace,
                                        env=antigravity.environment(home), model=config.model, effort=config.effort)
            await stream.start()
            await stream.ready()
            async for frame in stream.turn(prompt):
                step, result = frame.get("step_update"), frame.get("result")
                if isinstance(step, dict) and step.get("step_type") == "agent_response":
                    delta, index = step.get("text_delta"), step.get("step_index")
                    if isinstance(delta, str) and isinstance(index, int):
                        parts.setdefault(index, []).append(delta)
                elif isinstance(result, dict) and result.get("status") != "SUCCESS":
                    raise RuntimeError(_antigravity_message(str(result.get("error") or "")))
        finally:
            if stream is not None:
                await stream.close()
            if home.exists():
                await _antigravity_write_back(home, credential)
        return _answer_text(["".join(parts[index]) for index in sorted(parts)])

    def trace_sources(self) -> Sequence[TraceSource]:
        """Mooi's frame record in the private home; agy's own logs and brain transcripts sit beside it
        (`antigravity.session_logs`)."""
        return [TraceSource("antigravity", self._frames_path())] if self._home is not None else []

    async def resolve(self, request_id: str, payload: dict[str, Any]) -> None:
        """Answers one parked request. Unknown or already answered ids are indistinguishable on
        purpose — both mean there is nothing left to answer."""
        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            raise ApiException.not_found("Unknown or already answered request")
        pending.future.set_result(payload)
        if pending.kind == _KIND_QUESTION:
            await self._publish(question_resolved(request_id, payload.get("answers") or {}))
        else:
            await self._publish(permission_resolved(request_id, payload.get("decision") or "allow"))

    # --- processes ---

    def _binary(self) -> str:
        return antigravity.executable(get_settings().agent_antigravity_cli)

    def _validate_workspace(self) -> Path:
        return _validate_agent_workspace(self._workspace, self._branch)

    def _create_home(self) -> Path:
        """Outside the checkout, inside the owned session directory: workspace reconciliation removes it
        after an unclean service exit."""
        return Path(tempfile.mkdtemp(prefix="antigravity-", dir=self._workspace.parent))

    def _process_env(self) -> dict[str, str]:
        if self._home is None:
            raise RuntimeError("The Antigravity runtime home was not prepared")
        return antigravity.environment(self._home, self._environment,
                                       hook_socket=self._bridge.path if self._bridge is not None else None)

    async def _ensure_stream(self) -> antigravity.Stream:
        """The live process on the current configuration, relaunched when it exited or the model or effort
        changed. The caller holds the stream lock."""
        stream = self._stream
        if stream is not None and stream.alive and self._stream_config == self._config:
            return stream
        if stream is not None:
            await self._retire(stream)
            self._stream = None
        return await self._launch()

    async def _launch(self) -> antigravity.Stream:
        """Starts a process on the conversation (resumed once saved) and waits for its `init`. The caller
        holds the stream lock."""
        if self._home is None:
            raise RuntimeError("The Antigravity runtime home was not prepared")
        workspace = await asyncio.to_thread(self._validate_workspace)
        if workspace != self._workspace:
            raise RuntimeError("The session workspace changed during the conversation")
        await self._restore_credential()
        config = self._config
        stream = antigravity.Stream(self._binary(), self._home, cwd=self._workspace, env=self._process_env(),
                                    model=config.model, effort=config.effort,
                                    conversation_id=self._conversation_id if self._conversation_saved else None)
        self._streams.add(stream)
        try:
            await stream.start()
            await stream.ready()
        except BaseException:
            self._stopping.add(stream)
            await stream.close()
            self._streams.discard(stream)
            self._stopping.discard(stream)
            await self._sync_credential()
            raise
        self._stream, self._stream_config = stream, config
        if stream.conversation_id and stream.conversation_id != self._conversation_id:
            self._conversation_id = stream.conversation_id
            self._thinking = antigravity.TranscriptReader(antigravity.transcript(self._home, stream.conversation_id))
        self._record({"event": "mooi.process", "phase": "started", "conversation_id": stream.conversation_id,
                      "model": config.model, "effort": config.effort, "resumed": self._conversation_saved})
        self._pumps[stream] = asyncio.create_task(self._pump(stream))
        return stream

    async def _retire(self, stream: antigravity.Stream) -> None:
        """Ends a process on purpose (stdin closed, so a turn still running gets time to finish) and waits
        for its pump to wind down."""
        self._stopping.add(stream)
        await stream.close()
        pump = self._pumps.get(stream)
        if pump is not None and pump is not asyncio.current_task():
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(pump), 10)

    async def _relaunch(self) -> None:
        """Brings the next process up in the background after an interrupt or a compaction."""
        try:
            async with self._stream_lock:
                if not self._closing:
                    await self._ensure_stream()
        except asyncio.CancelledError:
            raise
        except Exception:
            # The next message relaunches it again (and recovers when that fails too).
            LOG.warning("The Antigravity CLI could not be relaunched in the background", exc_info=True)

    async def _pump(self, stream: antigravity.Stream) -> None:
        """Translates one process's frames until it exits; an exit nobody asked for is recovered."""
        failure: BaseException | None = None
        try:
            async for frame in stream.events():
                await self._translate(stream, frame)
        except asyncio.CancelledError:
            self._pumps.pop(stream, None)
            raise
        except Exception as error:
            # A frame that could not be translated or a broken stream: recovered below like an exit.
            LOG.debug("The Antigravity CLI stream ended with an error", exc_info=True)
            failure = error
        self._pumps.pop(stream, None)
        self._streams.discard(stream)
        expected = stream in self._stopping or self._closing
        self._stopping.discard(stream)
        # A replacement first launches its successor, then ends this process: never let an obsolete
        # process fail a session its successor has taken over.
        crashed = not expected and stream is self._stream
        if crashed:
            self._stream = None
        self._record({"event": "mooi.process", "phase": "exited", "conversation_id": stream.conversation_id,
                      "returncode": stream.returncode, "expected": expected})
        await self._sync_credential()
        if self._closing:
            return
        if expected and self._turn_active and self._stream in (stream, None):
            # The process ended before its turn's `result` (killed after an interrupt).
            await self._finish_turn("interrupted" if self._interrupted else "error")
        elif crashed:
            await self._recover_stream(failure or stream.failure or antigravity.AntigravityError("the agent process exited"))

    async def _restore_credential(self) -> None:
        """Writes the platform's bundle into the home when it differs from what the home holds."""
        if self._home is None or self._credential.token == self._home_token:
            return
        await asyncio.to_thread(antigravity.write_credential, self._home, self._credential)
        self._home_token = self._credential.token

    async def _sync_credential(self) -> None:
        """D5 write-back: once a process exited, agy's renewed sign-in replaces the platform's copy, so the
        account's later sessions start with it. A signed-out home never overwrites the stored bundle."""
        if self._home is None:
            return
        async with self._credential_lock:
            try:
                bundle = await asyncio.to_thread(antigravity.read_credential, self._home)
            except antigravity.AntigravityError as error:
                LOG.warning("The Antigravity sign-in could not be read back: %s", error.detail)
                return
            if bundle is None or bundle == self._home_token:
                return
            self._home_token = bundle
            if bundle == self._credential.token:
                return
            self._credential = replace(self._credential, token=bundle)
            if self._credential.save is None:
                return
            try:
                await self._credential.save(bundle)
            except Exception:
                LOG.warning("The renewed Antigravity sign-in could not be saved", exc_info=True)

    # --- hook bridge ---

    async def _on_hook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Every tool call agy is about to run. Like the other adapters tools run without a card; only the
        agent's own questions wait for the player, whose answer goes back as the hook's reason."""
        name, args, _, step = antigravity.tool_call(payload)
        conversation = payload.get("conversationId")
        if step is not None and isinstance(conversation, str) and name != antigravity.QUESTION_TOOL:
            if len(self._hook_args) >= _ANTIGRAVITY_HOOK_ARGS_LIMIT:
                self._hook_args.pop(next(iter(self._hook_args)))
            self._hook_args[(conversation, step)] = (name, args)
        if self._closing or self._interrupted:
            return antigravity.deny("The turn was interrupted")
        if self._read_only and name == "run_command" and not _definition_api_command(
            _antigravity_value(args, "CommandLine", "Command", "command"), self._definition_api_prefix,
            self._workspace,
        ):
            return antigravity.deny(_definition_command_denial(self._definition_api_prefix, self._workspace))
        if self._read_only and name in {"write_file", "write_to_file", "edit_file", "replace_file_content",
                                        "multi_replace_file_content", "sed_file", "notebook_edit"}:
            return antigravity.deny(_definition_command_denial(self._definition_api_prefix, self._workspace))
        asked = antigravity.questions(payload)
        if asked is None:
            return antigravity.allow()
        questions = [{"question": str(item.get("question") or ""), "header": "Question",
                      "multiSelect": bool(item.get("is_multi_select")),
                      "options": [{"label": str(option.get("label") if isinstance(option, dict) else option),
                                   "description": str(option.get("description") or "") if isinstance(option, dict) else ""}
                                  for option in item.get("options") or []]}
                     for item in asked if item.get("question")]
        if not questions:
            return antigravity.allow()
        request_id = uuid4().hex
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _PendingRequest(_KIND_QUESTION, future)
        try:
            await self._publish(question_request(request_id, questions))
            await self._ask(QuestionRequest(request_id, questions))
            answer = await future
        except asyncio.CancelledError:
            # The bridge gave up on the call (stop, timeout): the card must not outlive it.
            if request_id in self._pending and not future.done():
                self._pending.pop(request_id, None)
                await self._emit(f"{_KIND_QUESTION}.resolved", {
                    "requestId": request_id, "decision": "deny", "message": "The question expired"})
            raise
        except Exception:
            LOG.exception("The Antigravity question %s could not be answered", request_id)
            return antigravity.deny(_DENIED_MESSAGE)
        finally:
            self._pending.pop(request_id, None)
        if answer.get("decision") == "deny":
            return antigravity.deny(str(answer.get("message") or "The user declined to answer"))
        return antigravity.answer(_antigravity_answer(questions, answer))

    async def _deny_pending(self, message: str) -> None:
        for request_id, pending in list(self._pending.items()):
            if not pending.future.done():
                pending.future.set_result({"decision": "deny", "message": message})
                await self._emit(f"{pending.kind}.resolved", {
                    "requestId": request_id, "decision": "deny", "message": message,
                })
            self._pending.pop(request_id, None)

    # --- frames ---

    async def _publish(self, event: AgentEvent) -> None:
        await self._emit(event["type"], event["data"])

    async def _translate(self, stream: antigravity.Stream, frame: dict[str, Any]) -> None:
        self._record(frame)
        kind = frame.get("event")
        if kind == "step_update" and isinstance(frame.get("step_update"), dict):
            await self._on_step(stream, frame["step_update"])
        elif kind == "result" and isinstance(frame.get("result"), dict):
            await self._on_result(stream, frame["result"])

    async def _on_step(self, stream: antigravity.Stream, step: dict[str, Any]) -> None:
        index = step.get("step_index")
        if not isinstance(index, int):
            return
        kind, state = step.get("step_type"), step.get("state")
        if kind == "agent_response":
            await self._on_response(index, state, step)
        elif kind == "tool":
            await self._on_tool(stream, index, state, step)
        elif kind == "subagent":
            await self._on_subagent(index, state, step)
        elif kind == "checkpoint" and state == "DONE":
            await self._emit("agent.activity", {"kind": "compact_boundary",
                                                "description": "Antigravity compacted the conversation context."})
        # `user_input`, `system_message` and `unknown` (a question, answered through the hook) show nothing.

    async def _on_response(self, index: int, state: Any, step: dict[str, Any]) -> None:
        delta = step.get("text_delta")
        if isinstance(delta, str) and delta:
            message_id, parts = self._messages.setdefault(index, (f"agy-{uuid4().hex}", []))
            parts.append(delta)
            await self._publish(assistant_delta(message_id, delta))
        if state not in ("DONE", "ERROR"):
            return
        message = self._messages.pop(index, None)
        if message is not None:
            await self._publish(assistant_message(message[0], "".join(message[1])))
        usage = _antigravity_mapping(step.get("usage"))
        used = usage.get("input_tokens")
        if isinstance(used, int) and used > 0:
            output = usage.get("output_tokens")
            await self._emit_context(used + (output if isinstance(output, int) else 0))
        await self._poll_transcripts()

    async def _on_tool(self, stream: antigravity.Stream, index: int, state: Any, step: dict[str, Any]) -> None:
        info = _antigravity_mapping(step.get("tool_info"))
        name = str(info.get("name") or step.get("tool_name") or "")
        params = _antigravity_mapping(info.get("parameters"))
        done = state in ("DONE", "ERROR")
        identity = self._open_tools.get(index)
        if identity is None:
            deferred = self._deferred_tools.get(index)
            if deferred is not None and not done:
                return
            identity = deferred[0] if deferred is not None else f"agy-{uuid4().hex}"
            shared, input_data = _antigravity_tool(name, params)
            if shared in _ANTIGRAVITY_EDIT_TOOLS:
                if not done:
                    self._deferred_tools[index] = (identity, name, params)
                    return
                self._deferred_tools.pop(index, None)
                hooked = self._hook_args.pop((stream.conversation_id or "", index), None)
                if hooked is not None:
                    shared, input_data = _antigravity_tool(*hooked)
            self._open_tools[index] = identity
            await self._publish(tool_use(identity, shared, _tool_title(shared, input_data), input_data))
        if not done:
            return
        self._open_tools.pop(index, None)
        error = _antigravity_mapping(info.get("error"))
        failed = state == "ERROR"
        output = info.get("output")
        summary = (str(error.get("message") or "The step failed") if failed
                   else output if isinstance(output, str) and output else "Done")
        images = [] if failed else await self._step_images(name, params)
        await self._publish(tool_result(identity, failed, _result_summary(summary), images))

    async def _step_images(self, name: str, params: Mapping[str, Any]) -> list[Image]:
        """An image file the agent opened is shown to the player, except the player's own attachments."""
        if _ANTIGRAVITY_TOOLS.get(name) != "Read" or self._home is None:
            return []
        path = _antigravity_value(params, *_ANTIGRAVITY_PATH_KEYS)
        source = Path(path) if isinstance(path, str) else None
        if (source is None or not source.is_absolute() or source.suffix.lower() not in _ANTIGRAVITY_IMAGE_SUFFIXES
                or source.parent == antigravity.attachments_dir(self._home)):
            return []
        image = await asyncio.to_thread(session_images.save_file, self._workspace, source)
        return [image] if image is not None else []

    async def _on_subagent(self, index: int, state: Any, step: dict[str, Any]) -> None:
        """`invoke_subagent` starts agents that run on their own (their steps never reach this stream):
        each becomes a detached delegation whose activity is read from its brain transcript."""
        info = _antigravity_mapping(step.get("subagent_info"))
        for agent in info.get("subagents") or []:
            if not isinstance(agent, dict) or not isinstance(agent.get("conversation_id"), str):
                continue
            agent_id = agent["conversation_id"]
            delegation = self._delegations.get(agent_id)
            if delegation is None:
                try:
                    reader = antigravity.TranscriptReader(antigravity.transcript(self._home or Path("."), agent_id))
                except antigravity.AntigravityError:
                    continue
                delegation = _AntigravityDelegation(f"agy-{uuid4().hex}", reader, [], time.monotonic())
                self._delegations[agent_id] = delegation
                prompt = str(agent.get("initial_prompt") or "")
                role = str(agent.get("role") or "")
                input_data = {key: value for key, value in (
                    ("prompt", prompt), ("description", role), ("subagent_type", agent.get("type_name")),
                    ("run_in_background", True)) if value}
                title = role or (prompt.strip().splitlines() or ["Delegated task"])[0]
                await self._publish(tool_use(delegation.tool_use_id, "Agent", title[:_TITLE_LIMIT], input_data))
                await self._publish(subagent_updated(delegation.tool_use_id, agentId=agent_id, status="started",
                                                     detached=True))
            if state == "ERROR" and not delegation.done:
                delegation.done = True
                await self._publish(tool_result(delegation.tool_use_id, True, "Antigravity could not start the agent."))
        if state != "ERROR":
            self._start_watch()

    async def _on_result(self, stream: antigravity.Stream, result: dict[str, Any]) -> None:
        """Only `terminalReason` is required by the contract; every other field is best effort."""
        totals = _antigravity_mapping(result.get("usage"))
        usage = _antigravity_usage(self._totals, totals) if totals else None
        if totals:
            self._totals = totals
        if stream.conversation_id:
            self._conversation_id = stream.conversation_id
        self._conversation_saved = True
        if not self._turn_active:
            return
        interrupted = (self._interrupted or result.get("finished_reason") == "interrupted"
                       or result.get("error") == "interrupted")
        failed = result.get("status") != "SUCCESS"
        await self._poll_transcripts()
        if failed and not interrupted:
            detail = str(result.get("error") or "")
            await self._publish(await self._failure_event(detail))
        await self._finish_turn("interrupted" if interrupted else "error" if failed else "completed",
                                subtype=None if not failed or interrupted else str(result.get("status") or "") or None,
                                usage=usage)

    async def _failure_event(self, detail: str) -> AgentEvent:
        """A limit refusal is a quota signal only when a fresh `/usage` reading shows the model's
        buckets spent; otherwise it is a transient rate limit and the turn simply failed."""
        message = _antigravity_message(detail)
        home = self._home
        if not _antigravity_limited(detail) or home is None or self._closing:
            return agent_error(message)
        try:
            quota = await antigravity.usage(self._binary(), home, key=self._credential.connection_id,
                                            model=self._config.model, refresh=True, timeout=20,
                                            env=antigravity.environment(home, self._environment))
        except antigravity.AntigravityError:
            quota = {}
        if quota:
            self._last_quota = {name: {key: value for key, value in window.items() if key != "updatedAt"}
                                for name, window in quota.items() if isinstance(window, dict)}
            await self._emit("session.usage", {"quota": quota})
        exhausted, resets_at = _antigravity_exhausted(quota)
        return quota_error(message, resets_at) if exhausted else agent_error(message)

    async def _finish_turn(self, terminal: str, *, subtype: str | None = None,
                           usage: dict[str, Any] | None = None) -> None:
        await self._close_open_steps()
        await self._deny_pending("The turn ended")
        if self._bridge is not None:
            self._bridge.deny_pending("The turn ended")
        self._hook_args.clear()
        self._turn_active = False
        await self._publish(turn_result(terminal, subtype=subtype,
                                        duration_ms=int((time.monotonic() - self._turn_started) * 1000), usage=usage))
        self._spawn(self._after_turn())

    async def _after_turn(self) -> None:
        await self._sync_credential()
        await self._refresh_quota()

    async def _close_open_steps(self) -> None:
        """What the turn left open ends: streamed text becomes its message, a step that never finished
        (interrupted mid-call) fails, so nothing spins forever."""
        for message_id, parts in list(self._messages.values()):
            await self._publish(assistant_message(message_id, "".join(parts)))
        self._messages.clear()
        for identity, name, params in list(self._deferred_tools.values()):
            shared, input_data = _antigravity_tool(name, params)
            await self._publish(tool_use(identity, shared, _tool_title(shared, input_data), input_data))
            await self._publish(tool_result(identity, True, "The step did not finish"))
        self._deferred_tools.clear()
        for identity in list(self._open_tools.values()):
            await self._publish(tool_result(identity, True, "The step did not finish"))
        self._open_tools.clear()

    # --- brain transcripts: thinking and delegated agents ---

    def _start_watch(self) -> None:
        if self._watch is None or self._watch.done():
            self._watch = asyncio.create_task(self._watch_transcripts())

    async def _watch_transcripts(self) -> None:
        """Reads the transcripts while a turn runs or a delegated agent still works."""
        while not self._closing:
            idle = time.monotonic() - _ANTIGRAVITY_DELEGATION_IDLE_SECONDS
            working = [item for item in self._delegations.values() if not item.done and item.seen_at > idle]
            if not self._turn_active and not working:
                return
            await asyncio.sleep(_ANTIGRAVITY_POLL_SECONDS if self._turn_active else _ANTIGRAVITY_IDLE_POLL_SECONDS)
            try:
                await self._poll_transcripts()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.warning("The Antigravity transcripts could not be read", exc_info=True)

    async def _poll_transcripts(self, *, publish: bool = True) -> None:
        """Thinking of the main agent's completed steps (agy streams none), and each delegated agent's
        messages, thinking and steps, nested under its delegation."""
        async with self._transcript_lock:
            reader = self._thinking
            if reader is not None:
                for record in await asyncio.to_thread(reader.read):
                    thinking = record.get("thinking")
                    if publish and record.get("type") == "PLANNER_RESPONSE" and isinstance(thinking, str) and thinking:
                        await self._publish(thinking_message(f"agy-{uuid4().hex}", thinking))
            for agent_id, delegation in list(self._delegations.items()):
                if delegation.done:
                    continue
                records = await asyncio.to_thread(delegation.reader.read)
                if records:
                    delegation.seen_at = time.monotonic()
                for record in records:
                    await self._on_delegated(agent_id, delegation, record)

    async def _on_delegated(self, agent_id: str, delegation: _AntigravityDelegation, record: dict[str, Any]) -> None:
        parent = delegation.tool_use_id
        kind = record.get("type")
        if kind == "PLANNER_RESPONSE":
            thinking, content = record.get("thinking"), record.get("content")
            if isinstance(thinking, str) and thinking:
                await self._publish(_with_parent(thinking_message(f"agy-{uuid4().hex}", thinking), parent))
            if isinstance(content, str) and content:
                await self._publish(_with_parent(assistant_message(f"agy-{uuid4().hex}", content), parent))
            calls = [call for call in record.get("tool_calls") or [] if isinstance(call, dict)]
            last = None
            for call in calls:
                identity = f"agy-{uuid4().hex}"
                args = _antigravity_mapping(call.get("args"))
                shared, input_data = _antigravity_tool(str(call.get("name") or ""), args)
                last = shared
                delegation.tools.append(identity)
                await self._publish(_with_parent(tool_use(identity, shared, _tool_title(shared, input_data), input_data),
                                                 parent))
            if calls:
                await self._publish(subagent_updated(parent, agentId=agent_id, status="working", lastToolName=last))
            elif isinstance(content, str) and content:
                # A response that calls no tool ends the agent's loop: this is its report.
                delegation.done = True
                await self._publish(subagent_updated(parent, agentId=agent_id, status="completed",
                                                     summary=_result_summary(content)))
                await self._publish(tool_result(parent, False, _result_summary(content)))
        elif kind == "GENERIC" and delegation.tools:
            content = record.get("content")
            await self._publish(_with_parent(tool_result(
                delegation.tools.pop(0), record.get("status") == "ERROR",
                _result_summary(content if isinstance(content, str) and content else "Done")), parent))

    # --- usage ---

    async def _emit_context(self, used: int | None) -> None:
        window = antigravity.context_window(self._config.model)
        await self._emit("session.usage", {"context": {
            "percent": used / window * 100 if used is not None and window else None,
            "usedTokens": used, "limitTokens": window, "updatedAt": time.time()}})

    async def _refresh_quota(self, *, refresh: bool = False) -> None:
        """The account's 5-hour and weekly limits of the selected model's quota family (`/usage`)."""
        home = self._home
        if home is None or self._closing:
            return
        try:
            quota = await antigravity.usage(self._binary(), home, key=self._credential.connection_id,
                                            model=self._config.model, env=antigravity.environment(home, self._environment),
                                            refresh=refresh)
        except antigravity.AntigravityError:
            LOG.debug("Antigravity account usage is unavailable")
            return
        readings = {name: {key: value for key, value in window.items() if key != "updatedAt"}
                    for name, window in quota.items() if isinstance(window, dict)}
        if quota and readings != self._last_quota:
            self._last_quota = readings
            await self._emit("session.usage", {"quota": quota})

    # --- bookkeeping ---

    def _spawn(self, coroutine: Coroutine[Any, Any, Any]) -> None:
        if self._closing:
            coroutine.close()
            return
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _frames_path(self) -> Path:
        if self._home is None:
            raise RuntimeError("The Antigravity runtime home was not prepared")
        return self._home / antigravity.MOOI_DIR / _ANTIGRAVITY_FRAMES

    def _open_frames(self) -> None:
        if self._frames is not None:
            return
        path = self._frames_path()
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        self._frames = os.fdopen(descriptor, "a", encoding="utf-8")
        self._frames_bytes = path.stat().st_size

    def _record(self, frame: Mapping[str, Any]) -> None:
        """Appends one line to the frame record; never fails the conversation."""
        handle = self._frames
        if handle is None or self._frames_bytes > _ANTIGRAVITY_FRAMES_LIMIT:
            return
        try:
            line = json.dumps({**frame, "mooiAt": time.time()}, ensure_ascii=False, default=str) + "\n"
            handle.write(line)
            handle.flush()
            self._frames_bytes += len(line)
        except (OSError, ValueError):
            LOG.debug("The Antigravity frame record could not be written", exc_info=True)

    def _close_frames(self) -> None:
        handle, self._frames = self._frames, None
        if handle is not None:
            with suppress(OSError):
                handle.close()

    async def _cleanup_home(self) -> None:
        if self._home is None:
            return
        cleanup = asyncio.create_task(asyncio.to_thread(shutil.rmtree, self._home, True))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            self._home = None
            raise
        self._home = None


async def _antigravity_write_back(home: Path, credential: Credential) -> None:
    """D5 for a throwaway home: a sign-in agy renewed there is saved before the home is removed."""
    try:
        bundle = await asyncio.to_thread(antigravity.read_credential, home)
    except antigravity.AntigravityError:
        return
    if bundle is None or bundle == credential.token or credential.save is None:
        return
    try:
        await credential.save(bundle)
    except Exception:
        LOG.warning("The renewed Antigravity sign-in could not be saved", exc_info=True)


OPENCODE_CAPABILITIES = AgentCapabilities(
    streaming=True,
    thinking=True,
    interrupt=True,
    images=True,
)


class _OpenCodeStream:
    """Coalesces ACP text deltas into Mooi's streaming and final message events."""

    def __init__(self, publish: Callable[[AgentEvent], Awaitable[None]]) -> None:
        self._publish = publish
        self._kind: str | None = None
        self._identity: str | None = None
        self._parts: list[str] = []

    async def chunk(self, kind: str, text: str) -> None:
        if not text:
            return
        if kind != self._kind:
            await self.close()
            self._kind, self._identity = kind, uuid4().hex
        self._parts.append(text)
        await self._publish(assistant_delta(self._identity or "", text) if kind == "assistant"
                            else thinking_delta(self._identity or "", text))

    async def close(self) -> None:
        if self._kind and self._parts:
            text = "".join(self._parts)
            await self._publish(assistant_message(self._identity or uuid4().hex, text)
                                if self._kind == "assistant"
                                else thinking_message(self._identity or uuid4().hex, text))
        self._kind, self._identity, self._parts = None, None, []


def _opencode_failure(error: BaseException) -> str:
    detail = error.detail.lower() if isinstance(error, opencode.OpenCodeError) else ""
    if "account.limitexceeded" in detail or "spend limit" in detail or "spending limit" in detail:
        return "OpenCode account spend limit is exhausted. Change it in OpenCode Console and try again."
    if ("api key" in detail or "401" in detail or "403" in detail or "credential" in detail
            or "authentication required" in detail or "provider authentication" in detail):
        return "OpenCode rejected the account credentials. Connect the account again in your agent accounts."
    if "limit" in detail or "quota" in detail or "429" in detail:
        return "OpenCode reports that this account reached its usage limit. Try again later or switch model."
    return "OpenCode could not complete the turn. Check the account and try again."


def _opencode_tool(update: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    raw = update.get("rawInput") or update.get("input")
    input_data = dict(raw) if isinstance(raw, Mapping) else {}
    kind = str(update.get("kind") or "").strip()
    title = str(update.get("title") or "").strip()
    name = str(update.get("toolName") or update.get("name") or kind or title or "Tool")
    locations = update.get("locations")
    if isinstance(locations, list) and locations and isinstance(locations[0], Mapping):
        path = locations[0].get("path")
        if path and not any(key in input_data for key in ("file_path", "path")):
            input_data["file_path"] = path
    return name, title or _tool_title(name, input_data), input_data


class OpenCodeAcpAgentRuntime:
    """Official OpenCode CLI through ACP, isolated per Mooi session, for API-key and OpenCode (Go) accounts."""

    capabilities: ClassVar[AgentCapabilities] = OPENCODE_CAPABILITIES
    _catalog: ClassVar[ContextVar[dict[str, Any] | None]] = ContextVar("opencode_catalog", default=None)
    _catalogs: ClassVar[dict[str, tuple[float, dict[str, Any]]]] = {}

    @classmethod
    async def load_configuration(cls, credential: Credential, refresh: bool = False) -> None:
        key = opencode.catalog_cache_key(credential)
        cached = cls._catalogs.get(key)
        if not refresh and cached and cached[0] > time.monotonic():
            cls._catalog.set(cached[1])
            return
        try:
            with tempfile.TemporaryDirectory(prefix="mooi-opencode-models-") as directory:
                models, selected = await opencode.models(credential, get_settings().agent_opencode_cli,
                                                         Path(directory), refresh=refresh)
        except opencode.OpenCodeError as error:
            LOG.warning("Could not load OpenCode models: %s", error)
            raise ApiException(502, _opencode_failure(error)) from None
        default = selected or models[0]["id"]
        catalog = {"id": "opencode", "label": "OpenCode", "models": models,
                   "defaultModel": default, "defaultEffort": None}
        for stale, (expires, _) in list(cls._catalogs.items()):
            if expires <= time.monotonic():
                cls._catalogs.pop(stale, None)
        if len(cls._catalogs) >= 1024:
            cls._catalogs.pop(next(iter(cls._catalogs)))
        cls._catalogs[key] = (time.monotonic() + 300, catalog)
        cls._catalog.set(catalog)

    @classmethod
    def configuration(cls) -> dict[str, Any]:
        return cls._catalog.get() or {"id": "opencode", "label": "OpenCode", "models": [],
                                      "defaultModel": "", "defaultEffort": None,
                                      "unavailable": "OpenCode models have not loaded yet."}

    @classmethod
    def configure(cls, model: str | None, effort: str | None) -> AgentConfig:
        catalog = cls.configuration()
        selected = model or catalog.get("defaultModel")
        if not selected or not any(entry["id"] == selected for entry in catalog.get("models", [])):
            raise ApiException.bad_request("Unknown OpenCode model")
        return AgentConfig(selected, None)

    def __init__(self, credential: Credential, workspace: Path, branch: str, emit: Emit, ask: Ask,
                 config: AgentConfig, *, instructions: str = "",
                 environment: Mapping[str, str] | None = None, read_only: bool = False) -> None:
        self._credential = credential
        self._workspace = workspace.resolve()
        self._branch = branch
        self._emit = emit
        self._ask = ask
        self._config = config
        self._instructions = instructions.strip()
        self._environment = dict(environment or {})
        self._read_only = read_only
        self._definition_api_prefix = _definition_api_prefix(self._instructions) if read_only else None
        self._home: Path | None = None
        self._acp: opencode.Acp | None = None
        self._session_id: str | None = None
        self._loading = False
        self._task: asyncio.Task[None] | None = None
        self._stream = _OpenCodeStream(self._publish)
        self._open_tools: set[str] = set()
        self._closing = False
        self._interrupted = False
        self._sent_instructions = False
        self._provider_error: str | None = None
        self._provider_error_data: Mapping[str, Any] | None = None
        self._recovery_lock = asyncio.Lock()

    async def _publish(self, event: AgentEvent) -> None:
        await self._emit(event["type"], event["data"])

    def _binary(self) -> str:
        return opencode.executable(get_settings().agent_opencode_cli)

    def _process_env(self) -> dict[str, str]:
        if self._home is None:
            raise ApiException.conflict("OpenCode session is closed")
        return opencode.environment(self._home, self._credential, self._environment)

    async def start(self) -> None:
        await asyncio.to_thread(_validate_agent_workspace, self._workspace, self._branch)
        self._home = Path(tempfile.mkdtemp(prefix="opencode-", dir=self._workspace.parent))
        await asyncio.to_thread(
            opencode.prepare_home, self._home, self._credential.mode,
            permission={"*": "deny", "read": "allow", "glob": "allow", "grep": "allow",
                        "list": "allow", "bash": "ask"} if self._read_only else None)
        try:
            await opencode.install_account(self._home, self._binary(), self._credential)
        except opencode.OpenCodeError as error:
            LOG.warning("Could not install the OpenCode account sign-in: %s", error.cause)
            raise ApiException(502, _opencode_failure(error)) from None
        await self._connect()
        await self._emit("session.usage", {"context": None})

    async def _connect(self) -> None:
        if self._home is None:
            raise ApiException.conflict("OpenCode session is closed")
        acp = opencode.Acp([self._binary(), "acp"], cwd=self._workspace, env=self._process_env(),
                           trace=opencode.trace_path(self._home), updates=self._on_update,
                           requests=self._on_request, secrets=(self._credential.token,))
        try:
            await acp.start()
            params = {"cwd": str(self._workspace), "mcpServers": []}
            if self._session_id is None:
                session = await acp.request("session/new", params)
                self._session_id = str(session["sessionId"])
            else:
                self._loading = True
                try:
                    session = await acp.request("session/load", {**params, "sessionId": self._session_id}, timeout=120)
                finally:
                    self._loading = False
            option = opencode.model_option(session or {})
            current = option.get("currentValue") if option else None
            if current != self._config.model:
                await acp.request("session/set_config_option", {
                    "sessionId": self._session_id, "configId": "model", "value": self._config.model,
                })
        except BaseException:
            await acp.close()
            raise
        previous, self._acp = self._acp, acp
        if previous is not None:
            await previous.close()

    def _require_acp(self) -> opencode.Acp:
        if self._closing or self._acp is None:
            raise ApiException.conflict("OpenCode session is closed")
        return self._acp

    async def send(self, text: str, images: Sequence[Image] = ()) -> None:
        if self._task and not self._task.done():
            raise ApiException.conflict("An OpenCode turn is already running")
        await asyncio.to_thread(_validate_agent_workspace, self._workspace, self._branch)
        prompt: list[dict[str, Any]] = [
            {"type": "image", "mimeType": image.media_type, "data": image.base64()} for image in images
        ]
        content = text
        if not self._sent_instructions and self._instructions:
            content = f"<mooi_instructions>\n{self._instructions}\n</mooi_instructions>\n\n{content}"
            self._sent_instructions = True
        if content:
            prompt.append({"type": "text", "text": content})
        self._interrupted = False
        self._provider_error = None
        self._provider_error_data = None
        self._task = asyncio.create_task(self._run(self._require_acp(), prompt))
        await asyncio.sleep(0)

    async def _run(self, acp: opencode.Acp, prompt: list[dict[str, Any]]) -> None:
        terminal, subtype, usage = "error", None, None
        recovering = False
        started = time.monotonic()
        try:
            result = await acp.request("session/prompt", {"sessionId": self._session_id, "prompt": prompt}, timeout=None)
            reason = (result or {}).get("stopReason")
            terminal = "interrupted" if reason == "cancelled" or self._interrupted else "completed"
            subtype = reason if reason not in (None, "end_turn", "cancelled") else None
            tokens = (result or {}).get("usage") or {}
            if tokens:
                usage = {"input_tokens": tokens.get("inputTokens"), "output_tokens": tokens.get("outputTokens"),
                         "cache_read_input_tokens": tokens.get("cachedReadTokens")}
        except asyncio.CancelledError:
            terminal = "interrupted"
            raise
        except opencode.OpenCodeError as error:
            if self._interrupted:
                terminal = "interrupted"
            elif not acp.alive and not self._closing:
                recovering = True
            else:
                detail = ": ".join(part for part in (error.detail, self._provider_error) if part)
                await self._publish(self._failure_event(
                    opencode.OpenCodeError(error.cause, detail, error.code), error.data))
        except Exception as error:
            LOG.exception("The OpenCode turn failed")
            failure = (opencode.OpenCodeError("the OpenCode turn failed", self._provider_error)
                       if self._provider_error else error)
            await self._publish(self._failure_event(failure))
        finally:
            await self._stream.close()
            for identity in list(self._open_tools):
                await self._publish(tool_result(identity, True, "The step did not finish"))
            self._open_tools.clear()
            if not self._closing and not recovering:
                await self._publish(turn_result(terminal, subtype=subtype,
                                                duration_ms=int((time.monotonic() - started) * 1000), usage=usage))
        if recovering:
            await self._recover_stream(acp.failure or RuntimeError("the OpenCode agent process exited"))

    def _failure_event(self, failure: BaseException, data: Any = None) -> AgentEvent:
        """A failed turn is a quota signal only when the provider's structured error says so."""
        exhausted, resets_at = opencode.quota_refusal(data, self._provider_error_data)
        message = _opencode_failure(failure)
        return quota_error(message, resets_at) if exhausted else agent_error(message)

    async def _on_update(self, params: dict[str, Any]) -> None:
        if self._loading or params.get("sessionId") != self._session_id:
            return
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        kind = update.get("sessionUpdate")
        content = update.get("content") if isinstance(update.get("content"), dict) else {}
        if kind == "agent_message_chunk":
            await self._stream.chunk("assistant", str(content.get("text") or ""))
        elif kind == "agent_thought_chunk":
            await self._stream.chunk("thinking", str(content.get("text") or ""))
        elif kind == "tool_call":
            await self._stream.close()
            identity = str(update.get("toolCallId") or uuid4().hex)
            name, title, input_data = _opencode_tool(update)
            self._open_tools.add(identity)
            await self._publish(tool_use(identity, name, title, input_data))
        elif kind == "tool_call_update" and update.get("status") in ("completed", "failed"):
            identity = str(update.get("toolCallId") or "")
            if identity not in self._open_tools:
                name, title, input_data = _opencode_tool(update)
                await self._publish(tool_use(identity, name, title, input_data))
            self._open_tools.discard(identity)
            await self._publish(tool_result(identity, update.get("status") == "failed",
                                            _result_summary(update.get("content"))))
        elif kind == "usage_update":
            used, size = update.get("used"), update.get("size")
            if isinstance(used, int) and isinstance(size, int) and size > 0:
                # The shared context KPI shape: the session meters and the factory's handoff read it.
                await self._emit("session.usage", {"context": {
                    "percent": used / size * 100, "usedTokens": used, "limitTokens": size,
                    "updatedAt": time.time()}})
        elif kind == "session_info_update":
            metadata = update.get("_meta") if isinstance(update.get("_meta"), Mapping) else {}
            retry = metadata.get("opencode/retry")
            provider_error = retry.get("error") if isinstance(retry, Mapping) else None
            if isinstance(provider_error, Mapping):
                self._provider_error = json.dumps(provider_error, ensure_ascii=False, separators=(",", ":"))
                self._provider_error_data = provider_error

    async def _on_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method != "session/request_permission":
            raise RuntimeError(f"Unsupported OpenCode request {method}")
        options = params.get("options") or []
        if self._interrupted or self._closing:
            return {"outcome": {"outcome": "cancelled"}}
        if self._read_only:
            tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            raw_input = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
            if not _definition_api_command(raw_input.get("command"), self._definition_api_prefix, self._workspace):
                await self._publish(agent_error(_definition_command_denial(
                    self._definition_api_prefix, self._workspace)))
                return {"outcome": {"outcome": "cancelled"}}
        selected = next((item for item in options if item.get("kind") == "allow_once"), None) or next(
            (item for item in options if str(item.get("kind", "")).startswith("allow")), None)
        return ({"outcome": {"outcome": "selected", "optionId": selected["optionId"]}}
                if selected else {"outcome": {"outcome": "cancelled"}})

    async def resolve(self, request_id: str, payload: dict[str, Any]) -> None:
        raise ApiException.not_found("Unknown or already answered request")

    async def refresh_usage(self) -> None:
        return None

    async def set_configuration(self, config: AgentConfig) -> AgentConfig:
        if config.model != self._config.model and self._session_id is not None:
            await self._require_acp().request("session/set_config_option", {
                "sessionId": self._session_id, "configId": "model", "value": config.model,
            })
        self._config = config
        return config

    async def interrupt(self) -> None:
        self._interrupted = True
        if self._session_id is not None and self._task and not self._task.done():
            try:
                await self._require_acp().notify("session/cancel", {"sessionId": self._session_id})
            except Exception:
                self._task.cancel()

    async def compact(self, instructions: str | None = None) -> None:
        if self._session_id is None:
            raise ApiException.conflict("There is no conversation to compact yet")
        params: dict[str, Any] = {"sessionId": self._session_id}
        if instructions:
            params["instructions"] = instructions
        try:
            await self._require_acp().request("session/compact", params, timeout=None)
        except opencode.OpenCodeError:
            # OpenCode versions that do not advertise manual compaction still accept its native command.
            await self._require_acp().request("session/prompt", {
                "sessionId": self._session_id,
                "prompt": [{"type": "text", "text": "/compact" + (f" {instructions}" if instructions else "")}],
            }, timeout=None)
        await self._emit("session.usage", {"context": None})

    async def recover(self) -> None:
        if self._closing:
            raise ApiException.conflict("OpenCode session is closed")
        async with self._recovery_lock:
            await asyncio.to_thread(_validate_agent_workspace, self._workspace, self._branch)
            await self._connect()
            self._interrupted = False

    async def _recover_stream(self, error: BaseException) -> None:
        LOG.error("The OpenCode ACP process failed", exc_info=error)
        await self._publish(agent_error(
            f"{_INTERRUPTED_MESSAGE}. Restoring the OpenCode conversation; workspace changes are kept."))
        for attempt in range(get_settings().agent_recovery_attempts):
            if attempt:
                await asyncio.sleep(2 ** attempt)
            try:
                await self.recover()
                await self._publish(turn_result("error", subtype="stream_interrupted"))
                return
            except Exception:
                LOG.warning("OpenCode relaunch attempt %s failed", attempt + 1, exc_info=True)
        await self._publish(session_status(STATUS_FAILED, RECOVERABLE_DETAIL))

    async def close(self) -> None:
        self._closing = True
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._acp is not None:
            await self._acp.close()
            self._acp = None
        if self._home is not None:
            await self._write_back_account()
            await asyncio.to_thread(shutil.rmtree, self._home, True)
            self._home = None

    async def _write_back_account(self) -> None:
        """An account sign-in the CLI renewed in the private profile is saved before the profile is removed."""
        if self._credential.mode != opencode.ACCOUNT_MODE or self._home is None or self._credential.save is None:
            return
        token = await opencode.export_account(self._home, self._binary(), self._credential)
        if token is None or token == self._credential.token:
            return
        try:
            await self._credential.save(token)
        except Exception:
            LOG.warning("The renewed OpenCode account sign-in could not be saved", exc_info=True)

    def trace_sources(self) -> Sequence[TraceSource]:
        return [TraceSource("opencode", opencode.trace_path(self._home))] if self._home is not None else []

    async def aside(self, question: str) -> AsyncIterator[str]:
        raise ApiException.conflict("Side questions are not available for OpenCode sessions")
        yield ""

    @classmethod
    async def answer(cls, credential: Credential, config: AgentConfig, prompt: str, scratch: Path) -> str:
        """A throwaway profile whose rules deny every tool but web fetch and search, one ACP session on the
        empty workspace (the guidance as its `AGENTS.md`) and every permission request refused. An account
        sign-in the CLI renewed there is saved before the caller removes it."""
        home, workspace = scratch / "home", scratch / "workspace"
        workspace.mkdir(mode=0o700)
        (workspace / "AGENTS.md").write_text(_ANSWER_INSTRUCTIONS + "\n", encoding="utf-8")
        binary = opencode.executable(get_settings().agent_opencode_cli)
        await asyncio.to_thread(opencode.prepare_home, home, credential.mode,
                                permission={"*": "deny", "webfetch": "allow", "websearch": "allow"})
        chunks: list[str] = []

        async def collect(params: dict[str, Any]) -> None:
            update = params.get("update")
            if isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
                content = update.get("content")
                chunks.append(str(content.get("text") or "") if isinstance(content, dict) else "")

        async def refuse(method: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"outcome": {"outcome": "cancelled"}}

        acp = opencode.Acp([binary, "acp"], cwd=workspace, env=opencode.environment(home, credential),
                           trace=opencode.trace_path(home), updates=collect, requests=refuse,
                           secrets=(credential.token,))
        try:
            await opencode.install_account(home, binary, credential)
            await acp.start()
            session = await acp.request("session/new", {"cwd": str(workspace), "mcpServers": []}) or {}
            session_id = str(session["sessionId"])
            if (opencode.model_option(session) or {}).get("currentValue") != config.model:
                await acp.request("session/set_config_option",
                                  {"sessionId": session_id, "configId": "model", "value": config.model})
            await acp.request("session/prompt", {"sessionId": session_id,
                                                 "prompt": [{"type": "text", "text": prompt}]}, timeout=None)
        except opencode.OpenCodeError as error:
            raise RuntimeError(_opencode_failure(error)) from None
        finally:
            await acp.close()
            if credential.mode == opencode.ACCOUNT_MODE and credential.save is not None:
                with suppress(Exception):
                    token = await opencode.export_account(home, binary, credential)
                    if token is not None and token != credential.token:
                        await credential.save(token)
        return _answer_text(["".join(chunks)])


@dataclass(frozen=True)
class OneShotAnswer:
    """What `ProviderDescriptor.answer` returns: the answer text and what produced it."""

    text: str
    provider: str
    adapter: str
    model: str


@dataclass(frozen=True)
class AdapterDescriptor:
    """One implementation of a provider: the integration technology behind the same contract."""

    id: str
    label: str
    runtime_class: type[AgentRuntime]

    @property
    def capabilities(self) -> AgentCapabilities:
        return self.runtime_class.capabilities


async def _claude_account_usage(credential: Credential, refresh: bool) -> dict[str, Any]:
    from mic_sessions.shared import claude_usage
    return await claude_usage.quota(credential.connection_id, credential.token, refresh=refresh)


async def _codex_account_usage(credential: Credential, refresh: bool) -> dict[str, Any]:
    from mic_sessions.shared import codex
    try:
        return await codex.account_quota(credential, refresh=refresh)
    except ValueError as error:
        raise ApiException.bad_request(str(error)) from None


async def _antigravity_account_usage(credential: Credential, refresh: bool) -> dict[str, Any]:
    """Every bucket `agy -p=/usage` reports, from a throwaway home holding the account's sign-in."""
    with tempfile.TemporaryDirectory(prefix="mooi-agy-usage-") as scratch:
        home = Path(scratch)
        try:
            await asyncio.to_thread(antigravity.prepare_home, home, credential, browser=False, hooks=False)
            return await antigravity.usage(get_settings().agent_antigravity_cli, home, key=credential.connection_id,
                                           env=antigravity.environment(home), refresh=refresh)
        finally:
            await _antigravity_write_back(home, credential)


@dataclass(frozen=True)
class ProviderDescriptor:
    """A provider and its adapters; the first adapter is the default. Accounts, model defaults and
    usage belong to the provider, so every adapter of one provider shares them. `usage` reads an
    account's plan limits without a session (`{window: {"percent", "window", "resetsAt", "updatedAt"}}`);
    None for a provider billed per use, which has no plan limits."""

    id: str
    label: str
    adapters: tuple[AdapterDescriptor, ...]
    usage: Callable[[Credential, bool], Awaitable[dict[str, Any]]] | None = None

    def adapter(self, adapter_id: str | None = None) -> AdapterDescriptor:
        if not adapter_id:
            return self.adapters[0]
        adapter = next((entry for entry in self.adapters if entry.id == adapter_id), None)
        if adapter is None:
            raise ApiException.bad_request("Unknown agent adapter")
        return adapter

    def default_adapter(self, configured: str | None) -> AdapterDescriptor:
        """The administrator's default adapter when this provider still offers it, else the first one."""
        return next((entry for entry in self.adapters if entry.id == configured), self.adapters[0])

    async def prepare(self, caller, connection_id: str, refresh: bool = False,
                      adapter: str | None = None) -> AdapterDescriptor:
        """Loads the catalog of the requested adapter, or of the platform's default one, and returns
        the adapter it prepared. The credential carries the platform defaults, so resolving the default
        costs nothing beyond the fetch the catalog needs anyway."""
        from mic_sessions.shared.mooi import fetch_agent_credential
        return await self._prepare(await fetch_agent_credential(caller, connection_id), refresh, adapter)

    async def _prepare(self, credential: Credential, refresh: bool = False,
                       adapter: str | None = None) -> AdapterDescriptor:
        requested = self.adapter(adapter) if adapter else None
        if credential.provider != self.id:
            raise ApiException.bad_request("The selected account belongs to another provider")
        prepared = requested or self.default_adapter(credential.session_adapter)
        runtime_class = prepared.runtime_class
        loader = getattr(runtime_class, "load_configuration", None)
        if loader:
            await loader(credential, refresh=refresh)
            catalog = runtime_class.configuration()
            selected = (credential.session_model if credential.session_model and any(
                model["id"] == credential.session_model for model in catalog["models"]
            ) else "" if credential.session_model else catalog["defaultModel"])
            entry = next((model for model in catalog["models"] if model["id"] == selected), None)
            efforts = entry["efforts"] if entry else []
            preferred_effort = next((value for value in (
                credential.session_effort, entry.get("defaultEffort") if entry else None,
                catalog["defaultEffort"], *efforts) if value and value in efforts), None)
            runtime_class._catalog.set({**catalog, "providerDefaultModel": catalog["defaultModel"],
                                        "defaultModel": selected, "defaultEffort": preferred_effort})
        return prepared

    async def answer(self, caller, connection_id: str, prompt: str, *, model: str | None = None,
                     effort: str | None = None, timeout: float = 120) -> OneShotAnswer:
        """One headless turn on the account, through the adapter its sessions default to (see
        `AgentRuntime.answer`): no session, no workspace and no trace outlive it. `model` and `effort`
        default to the account's session defaults; past `timeout` seconds every process is stopped."""
        from mic_sessions.shared.mooi import fetch_agent_credential
        credential = await fetch_agent_credential(caller, connection_id)
        # Preparation and configuration must share a task: account catalogs use ContextVars.
        prepared = await self._prepare(credential)
        config = prepared.runtime_class.configure(model, effort)
        with tempfile.TemporaryDirectory(prefix="mooi-answer-") as scratch:
            async with asyncio.timeout(timeout):
                text = await prepared.runtime_class.answer(credential, config, prompt, Path(scratch))
        return OneShotAnswer(text=text, provider=self.id, adapter=prepared.id, model=config.model)

    def configuration(self, adapter: str | None = None) -> dict[str, Any]:
        selected = self.adapter(adapter)
        return {**selected.runtime_class.configuration(), "adapter": selected.id,
                "adapters": [{"id": entry.id, "label": entry.label} for entry in self.adapters]}

    def configure(self, model: str | None, effort: str | None, adapter: str | None = None) -> AgentConfig:
        return self.adapter(adapter).runtime_class.configure(model, effort)


PROVIDERS: dict[str, ProviderDescriptor] = {
    "codex": ProviderDescriptor("codex", "Codex", (AdapterDescriptor("sdk", "Codex SDK", CodexAgentRuntime),),
                                usage=_codex_account_usage),
    "claude": ProviderDescriptor("claude", "Claude", (
        AdapterDescriptor("sdk", "Claude SDK", ClaudeAgentRuntime),
        AdapterDescriptor("cli", "Claude CLI", ClaudeCliAgentRuntime),
    ), usage=_claude_account_usage),
    # Google ships no agent SDK: the one adapter drives the pinned Antigravity CLI (`agy`) natively.
    "antigravity": ProviderDescriptor("antigravity", "Antigravity", (
        AdapterDescriptor("cli", "Antigravity CLI", AntigravityCliAgentRuntime),
    ), usage=_antigravity_account_usage),
    # An OpenCode Console API key or account (Go included): no plan limits to read.
    "opencode": ProviderDescriptor("opencode", "OpenCode", (
        AdapterDescriptor("acp", "OpenCode CLI", OpenCodeAcpAgentRuntime),
    )),
}


def describe(provider: str) -> ProviderDescriptor:
    descriptor = PROVIDERS.get(provider)
    if descriptor is None:
        raise ApiException.bad_request("Unknown agent provider")
    return descriptor


def create_runtime(
    provider: str,
    credential: Credential,
    workspace: Path,
    branch: str,
    emit: Emit,
    ask: Ask,
    config: AgentConfig,
    *,
    adapter: str | None = None,
    instructions: str = "",
    environment: Mapping[str, str] | None = None,
    read_only: bool = False,
) -> AgentRuntime:
    return describe(provider).adapter(adapter).runtime_class(
        credential, workspace, branch, emit, ask, config,
        instructions=instructions, environment=environment, read_only=read_only,
    )
