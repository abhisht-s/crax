from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from agent import ledger as default_ledger
from agent.chatgpt_ax_capture import COMPLETED_WITHOUT_PROMPT_REASON_CODE
from agent.chatgpt_target import (
    CHATGPT_TARGET_CLASSIC,
    get_run_chatgpt_target,
    record_run_chatgpt_target,
    resolve_chatgpt_target,
    services_for_target,
)
from agent.chatgpt_desktop_mutex import ChatGPTDesktopMutex
from agent.codex_invocation import (
    STATUS_COMPLETE,
    STATUS_LIVE,
    STATUS_UNCERTAIN,
    latest_open_invocation,
)
from agent.coding_agent_services import reconcile_coding_agent_invocation as reconcile_codex_invocation
from agent.codex_terminal import codex_cancellation_scope
from agent.coding_agents import (
    cancel_coding_agent_run as terminate_codex_run, provider_for_events, ProviderResolutionError,
)
from agent.codex_resume_services import codex_session_details, execute_coding_agent_resume_service as execute_codex_resume_service
from agent.initial_codex_run_services import execute_initial_direct_codex_run_service
from agent.run_services import (
    ALLOWED_CODEX_MODEL_SELECTIONS,
    CHATGPT_UI_LEASE_ACQUIRE_DENIED_EVENT_TYPE,
    CODEX_DEFAULT_SELECTION,
    DEFAULT_CODING_AGENT,
    SELECTABLE_CODING_AGENTS,
    allowed_model_selections,
    allowed_reasoning_effort_selections,
    coding_agent_label,
    model_effort_compatible,
    DestinationBindingLookupStatus,
    ExecutionProfileLookupStatus,
    RunDestinationBinding,
    RunExecutionProfile,
    bind_run_destination,
    create_run_service,
    get_run_destination_binding,
    get_run_execution_profile,
    select_run_execution_profile,
)
from agent.run_state import RunStatus
from agent.supervise import SuperviseAction, SupervisePlan, detect_next_supervise_action
from agent.supervision_services import run_supervision_step as run_supervision_step_service
from agent.supervision_services import send_plan_auto_safe
from agent.supervision_services import CHATGPT_WAIT_REASON_CODES


LOCAL_CONTROLLER_ALLOWED_SANDBOXES = (
    "read-only",
    "workspace-write",
    "danger-full-access",
)
LOCAL_CONTROLLER_DEFAULT_SANDBOX = "read-only"
LOCAL_CONTROLLER_RUN_STARTED_EVENT_TYPE = "local_controller_run_started"
LOCAL_CONTROLLER_RUN_STARTED_MESSAGE = "Local controller run initialized."
LOCAL_CONTROLLER_RUN_START_FAILED_EVENT_TYPE = "local_controller_run_start_failed"
LOCAL_CONTROLLER_RUN_START_FAILED_MESSAGE = "Local controller run failed to initialize."
LOCAL_CONTROLLER_METADATA_VERSION = "local_controller_v1"
LOCAL_CONTROLLER_SOURCE = "local_controller"
LOCAL_CONTROLLER_MODE = "browser_v1"
LOCAL_CONTROLLER_INITIAL_STATE = "idle"
LOCAL_CONTROLLER_STATE_IDLE = "idle"
LOCAL_CONTROLLER_STATE_STARTING_INITIAL_CODEX = "starting_initial_codex"
LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION = "running_routine_action"
LOCAL_CONTROLLER_STATE_WAITING_FOR_APPROVAL = "waiting_for_approval"
LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY = "waiting_for_retry"
LOCAL_CONTROLLER_STATE_BLOCKED = "blocked"
LOCAL_CONTROLLER_STATE_FAILED = "failed"
LOCAL_CONTROLLER_STATE_COMPLETED = "completed"
LOCAL_CONTROLLER_TERMINAL_STATES = (
    LOCAL_CONTROLLER_STATE_BLOCKED,
    LOCAL_CONTROLLER_STATE_FAILED,
    LOCAL_CONTROLLER_STATE_COMPLETED,
)
LOCAL_CONTROLLER_INITIAL_CODEX_TIMEOUT_SECONDS: float | None = None
LOCAL_CONTROLLER_ACTION_FAILED_EVENT_TYPE = "local_controller_action_failed"
LOCAL_CONTROLLER_ACTION_FAILED_MESSAGE = "Controller action paused after failure."
LOCAL_CONTROLLER_RETRY_REQUESTED_EVENT_TYPE = "local_controller_retry_requested"
LOCAL_CONTROLLER_RETRY_REQUESTED_MESSAGE = "Manual retry requested for failed controller action."
LOCAL_CONTROLLER_FAILURE_RESOLVED_EVENT_TYPE = "local_controller_failure_resolved"
LOCAL_CONTROLLER_FAILURE_RESOLVED_MESSAGE = "Failed controller action succeeded after manual retry."
LOCAL_CONTROLLER_RETRY_STATUS_RESTORED_EVENT_TYPE = "local_controller_retry_status_restored"
LOCAL_CONTROLLER_RETRY_SCHEMA_VERSION = 1
LOCAL_CONTROLLER_CANCEL_REQUESTED_EVENT_TYPE = "local_controller_cancel_requested"
LOCAL_CONTROLLER_CANCEL_REQUESTED_MESSAGE = "Operator requested cancellation."
DEFAULT_MAX_ACTIVE_SESSIONS = 1
# Product ceiling for concurrently live sessions. The configured
# max_active_sessions is clamped to this value so a misconfigured cap can
# never exceed the proven capability target of four.
MAX_ACTIVE_SESSIONS_HARD_CAP = 4
CHATGPT_WAIT_INITIAL_SECONDS = 0.5
CHATGPT_WAIT_MAX_SECONDS = 8.0
LOCAL_CONTROLLER_SNAPSHOT_SCHEMA_VERSION = 2
REPLACEABLE_RUN_STATUSES = frozenset(
    {
        RunStatus.COMPLETED.value,
        RunStatus.FAILED.value,
        RunStatus.NEEDS_REVIEW.value,
        RunStatus.REJECTED.value,
    }
)
# Stage 6: restore-time absorbing run statuses. failed/rejected runs never
# advance automatically, so restore never registers a runtime for them. An
# explicit Force continue request can recover their runtime. completed is
# deliberately NOT here: it is the normal mid-loop status between planner
# steps; restore distinguishes a finished loop from a mid-loop session through
# the planner (read model `completed`), not the run status alone.
RESTORE_ABSORBING_RUN_STATUSES = frozenset(
    {
        RunStatus.FAILED.value,
        RunStatus.REJECTED.value,
    }
)
LOCAL_CONTROLLER_RESTORE_RESUME_ACTION_KIND = "restore_resume"
CONVERSATION_CLAIM_CONFLICT_REASON_CODE = "conversation_claim_conflict"
LEDGER_DURABILITY_BLOCKED_REASON_CODE = "ledger_durability_blocked"
SESSION_OPERATOR_STATUS_LABELS = {
    "codex_working": "Codex working",
    "waiting_for_chatgpt": "Waiting for ChatGPT",
    "using_chatgpt": "Using ChatGPT",
    "waiting_for_approval": "Waiting for approval",
    "retrying": "Retrying",
    "reconciliation_needed": "Reconciliation needed",
    "conversation_claim_conflict": "Conversation owned by another session",
    "retry_after_fix": "Fix required before retry",
    "review_required": "Manual review required",
    "stopped": "Stopped",
    "failed": "Failed",
    "finished": "Finished",
    "blocked": "Blocked",
    "working": "Working",
    "idle": "Idle",
}
CODEX_RUNNING_ACTION_KINDS = frozenset(
    {
        "initial_codex",
        "codex_continue",
        "approval_run_prompt",
        LOCAL_CONTROLLER_RESTORE_RESUME_ACTION_KIND,
    }
)
# Side effects that must never be auto-retried after restore: the action may
# already have mutated ChatGPT/Codex/identity state.
RESTORE_RECONCILE_REASON_CODES = frozenset(
    {
        "chatgpt_submission_ambiguous",
        "chatgpt_submission_not_verified",
        "chatgpt_submission_uncertain",
        "extracted_prompt_run_incomplete",
        "extracted_codex_prompt_run_failed",
        "retry_planner_action_changed",
        "codex_invocation_uncertain",
        CONVERSATION_CLAIM_CONFLICT_REASON_CODE,
        "captured_response_integrity_failed",
        "invalid_extracted_prompt",
        "selected_prompt_sha_validation_failed",
        "extracted_prompt_changed_after_approval",
    }
)
# Planner actions whose execution mutates external state (paste/submit/capture
# in the bound ChatGPT conversation, or a new Codex process). A resumed or
# advancing session must own its conversation claim before any of these run.
CONVERSATION_OWNERSHIP_REQUIRED_ACTIONS = frozenset(
    {
        "ask_send_to_gpt",
        "capture_gpt_response",
        "ask_run_prompt",
    }
)
# Correctness-critical durable writes: losing one of these means CRAX could
# not reconstruct an external side effect (or the intent for one) after a
# crash. A failure on any of these activates the global durability block.
CRITICAL_LEDGER_WRITE_METHODS = frozenset(
    {
        "create_run",
        "add_event",
        "update_run_status",
        "enqueue_chatgpt_handoff",
        "claim_chatgpt_handoff_for_run",
        "claim_next_chatgpt_handoff",
        "complete_chatgpt_handoff",
        "block_chatgpt_handoff",
        "acquire_chatgpt_ui_lease",
        "release_chatgpt_ui_lease",
        "manual_release_stale_chatgpt_ui_lease",
        "claim_chatgpt_conversation",
        "release_chatgpt_conversation_claim",
        "bind_run_destination",
        "bind_run_execution_profile",
    }
)
# Telemetry/read-model writes: failure is surfaced but does not by itself
# imply an unrecorded external action. Codex progress events are UI telemetry
# (Stage 1 execution evidence lives in codex_exec_started/finished events and
# durable invocation artifacts); the controller snapshot is a convenience
# read model reconstructable from the event ledger.
NONCRITICAL_LEDGER_WRITE_METHODS = frozenset(
    {
        "add_codex_progress_event",
        "save_local_controller_snapshot",
    }
)
_OPERATIONAL_FAILURE_STATUS_VALUE = "operational_failure"


class LedgerDurabilityGuard:
    """Process-global durability safety state (Stage 6).

    When a correctness-critical ledger write fails, the guard blocks every
    new external side effect (Codex start, ChatGPT paste/submit) across all
    sessions until a deliberate safe write proves the ledger is healthy
    again. Sessions keep their logical state while blocked; nothing becomes
    terminal merely because persistence is temporarily unavailable.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._blocked = False
        self._reason_code: str | None = None
        self._error_message: str | None = None
        self._failed_method: str | None = None
        self._blocked_at: str | None = None
        self._critical_failure_count = 0
        self._noncritical_failure_count = 0
        self._last_noncritical: dict[str, Any] | None = None
        self._recovered_at: str | None = None

    @property
    def is_blocked(self) -> bool:
        with self._lock:
            return self._blocked

    def record_critical_failure(self, method_name: str, error_message: str) -> None:
        with self._lock:
            self._blocked = True
            self._reason_code = LEDGER_DURABILITY_BLOCKED_REASON_CODE
            self._failed_method = method_name
            self._error_message = _bounded_string(error_message)
            self._blocked_at = datetime.now(UTC).isoformat()
            self._critical_failure_count += 1

    def record_noncritical_failure(self, method_name: str, error_message: str) -> None:
        with self._lock:
            self._noncritical_failure_count += 1
            self._last_noncritical = {
                "method": method_name,
                "error_message": _bounded_string(error_message),
                "at": datetime.now(UTC).isoformat(),
            }

    def try_recover(self, ledger: Any) -> bool:
        """Attempt to prove the ledger is writable again.

        Recovery requires a deliberate safe write at the ledger layer
        (`check_durable_write_health`). A ledger without the probe cannot
        prove recovery, so the guard stays blocked. Never treats an
        unrelated successful read as proof.
        """

        with self._lock:
            if not self._blocked:
                return True
        target = ledger.wrapped if isinstance(ledger, DurabilityGuardedLedger) else ledger
        probe = getattr(target, "check_durable_write_health", None)
        if not callable(probe):
            return False
        try:
            healthy = bool(probe())
        except Exception:
            return False
        if not healthy:
            return False
        with self._lock:
            self._blocked = False
            self._reason_code = None
            self._failed_method = None
            self._error_message = None
            self._recovered_at = datetime.now(UTC).isoformat()
        return True

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "blocked": self._blocked,
                "reason_code": self._reason_code,
                "failed_method": self._failed_method,
                "error_message": self._error_message,
                "blocked_at": self._blocked_at,
                "critical_failure_count": self._critical_failure_count,
                "noncritical_failure_count": self._noncritical_failure_count,
                "last_noncritical_failure": self._last_noncritical,
                "recovered_at": self._recovered_at,
            }


class DurabilityGuardedLedger:
    """Transparent ledger wrapper that feeds the durability guard.

    This is the single detection point for durable-write failures: every
    controller and service write flows through the controller's ledger
    handle, so wrapping it once avoids scattering try/except blocks. Only
    sqlite3 errors (raised) and atomic-result operational failures count;
    behavior of every call is otherwise unchanged and failures still
    propagate to the caller exactly as before.
    """

    def __init__(self, ledger: Any, guard: LedgerDurabilityGuard) -> None:
        self._wrapped_ledger = ledger
        self._durability_guard = guard

    @property
    def wrapped(self) -> Any:
        return self._wrapped_ledger

    @property
    def durability_guard(self) -> LedgerDurabilityGuard:
        return self._durability_guard

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._wrapped_ledger, name)
        if not callable(value):
            return value
        if name in CRITICAL_LEDGER_WRITE_METHODS:
            return self._wrap_critical(name, value)
        if name in NONCRITICAL_LEDGER_WRITE_METHODS:
            return self._wrap_noncritical(name, value)
        return value

    def _wrap_critical(self, name: str, func: Callable[..., Any]) -> Callable[..., Any]:
        guard = self._durability_guard

        def guarded(*args: Any, **kwargs: Any) -> Any:
            try:
                result = func(*args, **kwargs)
            except sqlite3.Error as exc:
                guard.record_critical_failure(name, str(exc))
                raise
            status = getattr(result, "status", None)
            if status is not None and str(status) == _OPERATIONAL_FAILURE_STATUS_VALUE:
                guard.record_critical_failure(
                    name,
                    str(
                        getattr(result, "error_message", None)
                        or getattr(result, "reason_code", None)
                        or _OPERATIONAL_FAILURE_STATUS_VALUE
                    ),
                )
            return result

        return guarded

    def _wrap_noncritical(self, name: str, func: Callable[..., Any]) -> Callable[..., Any]:
        guard = self._durability_guard

        def guarded(*args: Any, **kwargs: Any) -> Any:
            try:
                return func(*args, **kwargs)
            except sqlite3.Error as exc:
                guard.record_noncritical_failure(name, str(exc))
                raise

        return guarded

EVENT_METADATA_PREVIEW_LIMIT = 1200
TEXT_METADATA_PREVIEW_LIMIT = 240
TOKEN_ENTROPY_BYTES = 32
EXCEPTION_MESSAGE_PREVIEW_LIMIT = 500
STALE_LEASE_TERMINAL_RUN_STATUSES = frozenset(
    {
        RunStatus.COMPLETED.value,
        RunStatus.FAILED.value,
        RunStatus.REJECTED.value,
        RunStatus.NEEDS_REVIEW.value,
    }
)


@dataclass(frozen=True)
class StartRequestValidationResult:
    ok: bool
    repository_path: str | None = None
    initial_instruction: str | None = None
    sandbox: str | None = None
    model: str | None = None
    profile_source: str | None = None
    coding_agent: str | None = None
    reasoning_effort: str | None = None
    project_title: str | None = None
    chat_title: str | None = None
    allow_destination_navigation: bool = False
    reason_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class PendingApprovalSnapshot:
    run_id: str
    approval_kind: str
    planner_action: str
    planner_reason_code: str
    planner_metadata: dict[str, Any]
    latest_event_id: int
    expected_extraction_event_id: int | None
    expected_prompt_sha256: str | None
    expected_prompt_text_sha256: str | None
    expected_extraction_method: str | None
    created_at: str


@dataclass
class LocalControllerSession:
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    token: str = field(default_factory=lambda: secrets.token_urlsafe(TOKEN_ENTROPY_BYTES))
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    active_run_id: str | None = None
    controller_state: str = LOCAL_CONTROLLER_INITIAL_STATE
    pending_approval: PendingApprovalSnapshot | None = None


@dataclass
class ControllerSessionRuntime:
    """Per-run controller runtime. Distinct from dashboard LocalControllerSession."""

    run_id: str
    controller_state: str = LOCAL_CONTROLLER_INITIAL_STATE
    pending_approval: PendingApprovalSnapshot | None = None
    cancel_requested: threading.Event = field(default_factory=threading.Event)
    action_running: bool = False
    current_worker: threading.Thread | None = None
    current_action_kind: str | None = None
    current_action_started_at: str | None = None
    last_action_result_summary: dict[str, Any] | None = None
    last_exception_summary: dict[str, Any] | None = None
    automatic_burst_count: int = 0
    automatic_burst_reason: str | None = None
    repository_path: str | None = None
    sandbox: str | None = None
    project_title: str | None = None
    chat_title: str | None = None
    allow_destination_navigation: bool = False
    # Latched the first time this run coexists with another live session.
    # From then on every ChatGPT handoff for this run must navigate, even
    # after the sibling stops: the run can no longer assume ChatGPT is
    # already sitting on its bound conversation.
    navigation_forced_multi_live: bool = False
    waiting_for_chatgpt: bool = False
    chatgpt_wait_count: int = 0
    cancel_termination: dict[str, Any] | None = None


def conversation_identity(project_title: str, chat_title: str) -> tuple[str, str]:
    return (str(project_title or "").strip(), str(chat_title or "").strip())


def destination_titles_contain_comma(project_title: str, chat_title: str) -> bool:
    return "," in str(project_title or "") or "," in str(chat_title or "")


def live_conversation_collision_run_id(
    live_identities: list[tuple[str, str, str]],
    project_title: str,
    chat_title: str,
) -> str | None:
    wanted = conversation_identity(project_title, chat_title)
    if wanted[0] == "" or wanted[1] == "":
        return None
    for run_id, project, chat in live_identities:
        if conversation_identity(project, chat) == wanted:
            return run_id
    return None


@dataclass(frozen=True)
class LocalControllerRunStartResult:
    ok: bool
    run_id: str | None = None
    repository_path: str | None = None
    sandbox: str | None = None
    initial_instruction: str | None = None
    event_type: str | None = None
    message: str | None = None
    metadata: dict[str, Any] | None = None
    reason_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class LocalControllerEventTimelineRow:
    event_id: int
    timestamp: str
    event_type: str
    message: str
    metadata_preview: dict[str, Any]
    full_metadata_available: bool


@dataclass(frozen=True)
class LocalControllerReadModel:
    run_id: str
    run_status: str | None
    initial_instruction: str | None
    repository_path: str | None
    sandbox: str | None
    execution_profile: dict[str, Any] | None
    destination_binding: dict[str, Any] | None
    allow_destination_navigation: bool
    latest_handoff_phase: dict[str, Any] | None
    latest_event_id: int
    planner_action: str | None
    planner_reason_code: str | None
    planner_metadata: dict[str, Any]
    current_stage: str
    routine_action_available: bool
    requires_human_approval: bool
    approval_kind: str | None
    terminal: bool
    blocked: bool
    completed: bool
    actionable_error_message: str | None
    latest_codex_result: dict[str, Any] | None
    latest_chatgpt_submission: dict[str, Any] | None
    latest_chatgpt_capture: dict[str, Any] | None
    latest_prompt_extraction: dict[str, Any] | None
    latest_governance: dict[str, Any] | None
    event_timeline: list[LocalControllerEventTimelineRow]
    controller_runtime: dict[str, Any]
    configuration_complete: bool
    latest_failure: dict[str, Any] | None = None
    codex_session: dict[str, Any] | None = None


@dataclass(frozen=True)
class PendingApprovalSnapshotResult:
    ok: bool
    snapshot: PendingApprovalSnapshot | None = None
    reason_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class InitialRunExecutionResult:
    ok: bool
    reason_code: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LocalControllerOperationResult:
    ok: bool
    reason_code: str | None = None
    error_message: str | None = None
    run_id: str | None = None
    controller_state: str | None = None
    read_model: LocalControllerReadModel | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _ControllerFailureResult:
    ok: bool
    reason_code: str
    error_message: str
    retryable_override: bool | None = None
    action_executed: bool = False
    blocked: bool = True
    planner_action: str | None = None
    planner_reason_code: str | None = None
    next_state_hint: str = "waiting_for_retry"
    run_status: str | None = None
    planner_metadata: dict[str, Any] = field(default_factory=dict)


def default_initial_run_executor(
    *,
    run_id: str,
    run: dict[str, Any] | None,
    initial_instruction: str,
    repository_path: str,
    sandbox: str,
    timeout_seconds: float | None = None,
    ledger: Any = default_ledger,
) -> Any:
    del timeout_seconds
    return execute_initial_direct_codex_run_service(
        run_id,
        run or {"id": run_id, "status": ""},
        initial_instruction,
        repository_path,
        sandbox,
        LOCAL_CONTROLLER_INITIAL_CODEX_TIMEOUT_SECONDS,
        confirm_full_access=sandbox == "danger-full-access",
        ledger=ledger,
    )


class LocalController:
    def __init__(
        self,
        *,
        session: LocalControllerSession | None = None,
        ledger: Any = default_ledger,
        read_model_builder: Callable[..., LocalControllerReadModel] | None = None,
        supervision_step: Callable[..., Any] = run_supervision_step_service,
        initial_run_executor: Callable[..., Any] | None = None,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
        chatgpt_wait_sleeper: Callable[[float], None] | None = None,
        desktop_mutex: Any | None = None,
        codex_resume_executor: Callable[..., Any] = execute_codex_resume_service,
        chatgpt_target: str | None = None,
    ) -> None:
        # Which ChatGPT app new runs hand off to: explicit value, else the
        # CRAX_CHATGPT_APP environment variable, else Classic. An invalid value
        # raises here rather than silently falling back to Classic.
        self.chatgpt_target_selection = resolve_chatgpt_target(chatgpt_target)
        restore_persisted_session = session is None
        self.session = session or LocalControllerSession()
        if isinstance(ledger, DurabilityGuardedLedger):
            self.ledger = ledger
            self.durability = ledger.durability_guard
        else:
            self.durability = LedgerDurabilityGuard()
            self.ledger = DurabilityGuardedLedger(ledger, self.durability)
        self.read_model_builder = read_model_builder or build_local_controller_read_model
        self.run_supervision_step = supervision_step
        self.codex_resume_executor = codex_resume_executor
        self.initial_run_executor = initial_run_executor or (
            lambda **kwargs: default_initial_run_executor(**kwargs, ledger=self.ledger)
        )
        self.max_active_sessions = max(
            1, min(int(max_active_sessions), MAX_ACTIVE_SESSIONS_HARD_CAP)
        )
        self._chatgpt_wait_sleeper = chatgpt_wait_sleeper or time.sleep
        self.desktop_mutex = desktop_mutex if desktop_mutex is not None else ChatGPTDesktopMutex()
        self._lock = threading.Lock()
        self._sessions: dict[str, ControllerSessionRuntime] = {}
        self.cancel_requested = threading.Event()
        self.action_running = False
        self.current_worker: threading.Thread | None = None
        self.current_action_kind: str | None = None
        self.current_action_started_at: str | None = None
        self.last_action_result_summary: dict[str, Any] | None = None
        self.last_exception_summary: dict[str, Any] | None = None
        self.automatic_burst_count = 0
        self.automatic_burst_reason: str | None = None
        if restore_persisted_session:
            self._restore_persisted_session()
        elif self.session.active_run_id:
            self._hydrate_injected_session()

    @property
    def controller_state(self) -> str:
        return self.session.controller_state

    def _hydrate_injected_session(self) -> None:
        run_id = self.session.active_run_id
        if not run_id:
            return
        runtime = self._get_or_create_session(run_id)
        runtime.controller_state = self.session.controller_state
        runtime.pending_approval = self.session.pending_approval
        self._apply_focused_runtime(runtime)

    def _get_or_create_session(self, run_id: str) -> ControllerSessionRuntime:
        runtime = self._sessions.get(run_id)
        if runtime is None:
            runtime = ControllerSessionRuntime(run_id=run_id)
            self._sessions[run_id] = runtime
        return runtime

    def _apply_focused_runtime(self, runtime: ControllerSessionRuntime) -> None:
        self.session.active_run_id = runtime.run_id
        self.session.controller_state = runtime.controller_state
        self.session.pending_approval = runtime.pending_approval
        self.cancel_requested = runtime.cancel_requested
        self.action_running = runtime.action_running
        self.current_worker = runtime.current_worker
        self.current_action_kind = runtime.current_action_kind
        self.current_action_started_at = runtime.current_action_started_at
        self.last_action_result_summary = runtime.last_action_result_summary
        self.last_exception_summary = runtime.last_exception_summary
        self.automatic_burst_count = runtime.automatic_burst_count
        self.automatic_burst_reason = runtime.automatic_burst_reason

    def _reset_focused_runtime_fields(self) -> None:
        self.cancel_requested = threading.Event()
        self.action_running = False
        self.current_worker = None
        self.current_action_kind = None
        self.current_action_started_at = None
        self.last_action_result_summary = None
        self.last_exception_summary = None
        self.automatic_burst_count = 0
        self.automatic_burst_reason = None

    def _session_is_replaceable_locked(self, run_id: str) -> bool:
        runtime = self._sessions.get(run_id)
        if runtime is not None and runtime.cancel_requested.is_set():
            return True
        if runtime is not None and runtime.action_running:
            return False
        if (
            runtime is None
            and run_id == self.session.active_run_id
            and self.action_running
        ):
            return False
        active_run = self.ledger.get_run(run_id)
        active_status = (
            str(active_run.get("status") or "")
            if isinstance(active_run, dict)
            else ""
        )
        if runtime is not None:
            # A registered runtime is replaceable only when the *loop* is
            # finished or the ledger status is absorbing for start purposes.
            # Run status `completed` alone is the normal mid-loop value after
            # Codex governance and must not evict a live/resumable session.
            if runtime.controller_state in {
                LOCAL_CONTROLLER_STATE_COMPLETED,
                LOCAL_CONTROLLER_STATE_FAILED,
            }:
                return True
            return active_status in {
                RunStatus.FAILED.value,
                RunStatus.REJECTED.value,
                RunStatus.NEEDS_REVIEW.value,
            }
        return active_status in REPLACEABLE_RUN_STATUSES

    def _live_session_ids_locked(self) -> list[str]:
        known = set(self._sessions)
        if self.session.active_run_id:
            known.add(self.session.active_run_id)
        return [
            run_id
            for run_id in known
            if not self._session_is_replaceable_locked(run_id)
        ]

    def _live_conversation_identities_locked(self) -> list[tuple[str, str, str]]:
        identities: list[tuple[str, str, str]] = []
        for run_id in self._live_session_ids_locked():
            runtime = self._sessions.get(run_id)
            project = runtime.project_title if runtime is not None else None
            chat = runtime.chat_title if runtime is not None else None
            if not project or not chat:
                lookup = get_run_destination_binding(run_id, ledger=self.ledger)
                binding = getattr(lookup, "binding", None)
                if binding is not None:
                    project = binding.project_title
                    chat = binding.chat_title
            if project and chat:
                identities.append((run_id, project, chat))
        return identities

    def _release_conversation_claim_if_hard_terminal(
        self,
        run_id: str,
        *,
        loop_finished: bool = False,
    ) -> None:
        """Release the durable conversation claim once a run is absorbing.

        needs_review is deliberately excluded: a human decision can resume
        that run, so its claim stays until a new start reclaims it (the claim
        transaction treats replaceable owners as reclaimable). `completed`
        run status is also excluded: it is the mid-loop Codex-finished value.
        Pass ``loop_finished=True`` when the planner says the loop itself is
        done (`read_model.completed`).
        """

        run = self.ledger.get_run(run_id)
        status = str(run.get("status") or "") if isinstance(run, dict) else ""
        if loop_finished or status in {
            RunStatus.FAILED.value,
            RunStatus.REJECTED.value,
        }:
            reason = "run_completed" if loop_finished else f"run_{status}"
            _release_run_conversation_claim(self.ledger, run_id, reason=reason)

    def _conversation_identity_for_run(self, run_id: str) -> tuple[str, str] | None:
        runtime = self._sessions.get(run_id)
        project = runtime.project_title if runtime is not None else None
        chat = runtime.chat_title if runtime is not None else None
        if not project or not chat:
            try:
                lookup = get_run_destination_binding(run_id, ledger=self.ledger)
            except Exception:
                return None
            binding = getattr(lookup, "binding", None)
            if binding is not None:
                project = binding.project_title
                chat = binding.chat_title
        if not project or not chat:
            return None
        return (project, chat)

    def _verify_conversation_claim_for_advancement(
        self, run_id: str
    ) -> _ConversationClaimOutcome:
        """Fail closed unless this run owns its conversation claim right now.

        Stage 6 invariant: before any non-terminal/resumed session advances
        again (new ChatGPT paste/submit/capture or new Codex process), it must
        own the durable claim for its bound chat. The atomic claim primitive
        is idempotent for the current owner, reacquires a claim whose owner is
        replaceable or provably dead, and fails closed (`DUPLICATE`) when a
        live sibling owns the conversation — which maps to a
        conversation_claim_conflict here. Ledgers without the claim primitive
        (test fakes) and runs without a resolvable destination pass through.
        """

        claim_fn = getattr(self.ledger, "claim_chatgpt_conversation", None)
        if not callable(claim_fn):
            return _ConversationClaimOutcome(ok=True)
        identity = self._conversation_identity_for_run(run_id)
        if identity is None:
            return _ConversationClaimOutcome(ok=True)
        outcome = _claim_run_conversation(
            self.ledger,
            run_id,
            identity[0],
            identity[1],
            controller_instance_id=self.session.session_id,
        )
        if outcome.ok:
            return outcome
        return _ConversationClaimOutcome(
            ok=False,
            reason_code=CONVERSATION_CLAIM_CONFLICT_REASON_CODE,
            error_message=(
                outcome.error_message
                or "Another live session owns this ChatGPT conversation."
            ),
        )

    def _wait_for_durability(self, run_id: str) -> bool:
        """Patiently wait until durable persistence is provably healthy.

        Returns False only when the run was cancelled while waiting. While
        blocked no new external side effect may begin; the session keeps its
        logical state, exposes why progress is paused, and backs off with the
        same capped exponential delays as the ChatGPT lane wait (no
        busy-spinning, no persisted monotonic deadlines). After a proven
        recovery the open Codex invocation is reconciled before new
        mutations are allowed.
        """

        wait_count = 0
        while self.durability.is_blocked:
            if self._cancel_requested_for(run_id):
                return False
            if self.durability.try_recover(self.ledger):
                try:
                    self._reconcile_open_codex_invocation(run_id)
                except Exception:
                    pass
                return True
            wait_count += 1
            with self._lock:
                runtime = self._get_or_create_session(run_id)
                runtime.last_action_result_summary = {
                    "kind": "durability_wait",
                    "ok": True,
                    "reason_code": LEDGER_DURABILITY_BLOCKED_REASON_CODE,
                    "wait_count": wait_count,
                    "durability": self.durability.status(),
                }
                self._touch_runtime_locked(runtime)
            self._interruptible_sleep(run_id, self._chatgpt_wait_delay_seconds(wait_count))
        return True

    def _drop_session_locked(self, run_id: str) -> None:
        runtime = self._sessions.pop(run_id, None)
        loop_finished = (
            runtime is not None
            and runtime.controller_state == LOCAL_CONTROLLER_STATE_COMPLETED
        )
        self._release_conversation_claim_if_hard_terminal(
            run_id, loop_finished=loop_finished
        )
        if self.session.active_run_id != run_id:
            return
        self.session.active_run_id = None
        self.session.pending_approval = None
        self.session.controller_state = LOCAL_CONTROLLER_STATE_IDLE
        self._reset_focused_runtime_fields()

    def _touch_runtime_locked(self, runtime: ControllerSessionRuntime) -> None:
        if runtime.run_id == self.session.active_run_id:
            self._apply_focused_runtime(runtime)

    def _cancel_requested_for(self, run_id: str) -> bool:
        runtime = self._sessions.get(run_id)
        if runtime is not None:
            return runtime.cancel_requested.is_set()
        return bool(
            self.session.active_run_id == run_id and self.cancel_requested.is_set()
        )

    def start_run(
        self,
        *,
        repository_path: str,
        initial_instruction: str,
        project_title: str,
        chat_title: str,
        sandbox: str | None = None,
        model: str | None = None,
        coding_agent: str | None = None,
        reasoning_effort: str | None = None,
        allow_destination_navigation: bool = False,
        additional_session: bool = False,
        timeout_seconds: float | None = None,
    ) -> LocalControllerOperationResult:
        del timeout_seconds
        validation = validate_local_controller_start_request(
            repository_path,
            initial_instruction,
            sandbox,
            model=model,
            coding_agent=coding_agent,
            reasoning_effort=reasoning_effort,
            project_title=project_title,
            chat_title=chat_title,
            allow_destination_navigation=allow_destination_navigation,
        )
        if not validation.ok:
            return LocalControllerOperationResult(
                ok=False,
                reason_code=validation.reason_code,
                error_message=validation.error_message,
                controller_state=self.session.controller_state,
            )

        # Global durability boundary: while the ledger cannot durably record
        # intent/evidence, no new run (and therefore no new Codex process)
        # may start. A start attempt may prove recovery via the safe probe.
        if self.durability.is_blocked and not self.durability.try_recover(self.ledger):
            return LocalControllerOperationResult(
                ok=False,
                reason_code=LEDGER_DURABILITY_BLOCKED_REASON_CODE,
                error_message=(
                    "Durable ledger writes are failing; new sessions cannot "
                    "start until persistence is healthy again."
                ),
                controller_state=self.session.controller_state,
                metadata={"ledger_durability": self.durability.status()},
            )

        with self._lock:
            live_ids = self._live_session_ids_locked()
            # The legacy/default start body stays conservative: whenever any
            # live session exists it is rejected, so a stale client, a second
            # tab, or a repeated submit can never silently create a sibling.
            # Only an explicit additional-session request may consume another
            # available slot, and only below the configured cap.
            if live_ids and not additional_session:
                active_run_id = self.session.active_run_id or live_ids[0]
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="active_run_exists",
                    error_message="A local controller run is already active.",
                    run_id=active_run_id,
                    controller_state=self.session.controller_state,
                )
            if len(live_ids) >= self.max_active_sessions:
                active_run_id = self.session.active_run_id or live_ids[0]
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="session_capacity_reached",
                    error_message=(
                        "All configured session slots are in use "
                        f"({len(live_ids)} live, cap {self.max_active_sessions})."
                    ),
                    run_id=active_run_id,
                    controller_state=self.session.controller_state,
                )
            collision_run_id = live_conversation_collision_run_id(
                self._live_conversation_identities_locked(),
                validation.project_title or "",
                validation.chat_title or "",
            )
            if collision_run_id is not None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="duplicate_chatgpt_conversation",
                    error_message=(
                        "A live session already uses this ChatGPT project and chat."
                    ),
                    run_id=collision_run_id,
                    controller_state=self.session.controller_state,
                )
            # Only a replaceable (terminal) focused session may be dropped to
            # make room. A live focused session must survive a sibling start.
            # An additional start at cap>1 also keeps a finished focused
            # sibling in the registry: dropping it would erase a completed
            # session merely because a new one started. Cap-1 and legacy
            # replacement still clear the focused slot.
            focused_id = self.session.active_run_id
            if (
                focused_id is not None
                and self._session_is_replaceable_locked(focused_id)
                and (
                    not additional_session
                    or self.max_active_sessions <= 1
                )
            ):
                self._drop_session_locked(focused_id)
                self._persist_session_locked()

            start_result = start_local_controller_run(
                self.session,
                validation,
                ledger=self.ledger,
                controller_instance_id=self.session.session_id,
            )
            if not start_result.ok:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code=start_result.reason_code,
                    error_message=start_result.error_message,
                    controller_state=self.session.controller_state,
                )

            run_id = start_result.run_id
            if run_id is None:
                raise ValueError("start_local_controller_run returned no run_id")
            if self.chatgpt_target_selection.target != CHATGPT_TARGET_CLASSIC:
                # Only new-app runs get a target event; Classic runs' ledgers are unchanged.
                record_run_chatgpt_target(run_id, self.chatgpt_target_selection, ledger=self.ledger)
            runtime = self._get_or_create_session(run_id)
            runtime.controller_state = LOCAL_CONTROLLER_STATE_STARTING_INITIAL_CODEX
            runtime.pending_approval = None
            runtime.cancel_requested.clear()
            runtime.repository_path = validation.repository_path
            runtime.sandbox = validation.sandbox
            runtime.project_title = validation.project_title
            runtime.chat_title = validation.chat_title
            runtime.allow_destination_navigation = bool(
                validation.allow_destination_navigation
            )
            runtime.last_exception_summary = None
            runtime.last_action_result_summary = {
                "kind": "start_run",
                "reason_code": "local_controller_run_started",
            }
            self._mark_action_running_locked(run_id, "initial_codex")
            worker = self._new_worker(
                self._initial_worker,
                run_id,
                validation.initial_instruction,
                validation.repository_path,
                validation.sandbox,
                None,
            )
            runtime.current_worker = worker
            self._apply_focused_runtime(runtime)
            # With more than one live session no run may assume ChatGPT is
            # already on its conversation, so latch forced navigation for
            # every live runtime (including the new one) before any of them
            # performs another handoff.
            live_after_start = self._live_session_ids_locked()
            if len(live_after_start) > 1:
                for live_run_id in live_after_start:
                    live_runtime = self._sessions.get(live_run_id)
                    if live_runtime is not None:
                        live_runtime.navigation_forced_multi_live = True
            self._persist_session_locked()
            worker.start()

        return LocalControllerOperationResult(
            ok=True,
            reason_code="started",
            run_id=run_id,
            controller_state=self.session.controller_state,
            read_model=self.get_current_state(run_id).read_model,
            metadata={"start_event_type": LOCAL_CONTROLLER_RUN_STARTED_EVENT_TYPE},
        )

    def submit_approval_decision(
        self,
        decision: str,
        run_id: str | None = None,
    ) -> LocalControllerOperationResult:
        if decision not in {"approved", "rejected"}:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="invalid_approval_decision",
                error_message="Invalid approval decision. Expected approved or rejected.",
                controller_state=self.session.controller_state,
            )

        with self._lock:
            target_run_id = run_id or self.session.active_run_id
            runtime = self._sessions.get(target_run_id) if target_run_id else None
            if target_run_id is None or runtime is None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="no_pending_approval",
                    error_message="No pending approval is available.",
                    run_id=target_run_id,
                    controller_state=self.session.controller_state,
                )
            if runtime.action_running:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="action_already_running",
                    error_message="A controller action is already running.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            if (
                runtime.controller_state != LOCAL_CONTROLLER_STATE_WAITING_FOR_APPROVAL
                or runtime.pending_approval is None
            ):
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="no_pending_approval",
                    error_message="No pending approval is available.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )

            snapshot = runtime.pending_approval
            runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
            self._mark_action_running_locked(target_run_id, f"approval_{snapshot.approval_kind}")
            runtime.last_exception_summary = None
            worker = self._new_worker(self._approval_worker, snapshot, decision)
            runtime.current_worker = worker
            self._touch_runtime_locked(runtime)
            worker.start()

        return LocalControllerOperationResult(
            ok=True,
            reason_code="approval_worker_started",
            run_id=snapshot.run_id,
            controller_state=self.session.controller_state,
            read_model=self.get_current_state(snapshot.run_id).read_model,
        )

    def request_automatic_progress(
        self,
        run_id: str | None = None,
    ) -> LocalControllerOperationResult:
        with self._lock:
            target_run_id = run_id or self.session.active_run_id
            runtime = self._sessions.get(target_run_id) if target_run_id else None
            if target_run_id is None or runtime is None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="no_active_run",
                    error_message="No active run is available.",
                    controller_state=self.session.controller_state,
                )
            if runtime.action_running:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="action_already_running",
                    error_message="A controller action is already running.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            if runtime.pending_approval is not None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="pending_approval_exists",
                    error_message="A pending approval must be handled before progress can continue.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            if runtime.controller_state == LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="manual_retry_required",
                    error_message="The last failed action is paused for an explicit manual retry.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            if runtime.controller_state in LOCAL_CONTROLLER_TERMINAL_STATES:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="controller_state_terminal",
                    error_message="Controller state is terminal for automatic work.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )

        state = self.get_current_state(target_run_id)
        read_model = state.read_model
        if read_model is None:
            return state
        if read_model.requires_human_approval:
            self._store_pending_approval(read_model)
            return LocalControllerOperationResult(
                ok=False,
                reason_code="human_approval_required",
                error_message="Human approval is required before progress can continue.",
                run_id=target_run_id,
                controller_state=self.session.controller_state,
                read_model=self.get_current_state(target_run_id).read_model,
            )
        if not read_model.routine_action_available or read_model.blocked or read_model.completed or read_model.terminal:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="no_routine_action_available",
                error_message="No routine action is currently available.",
                run_id=target_run_id,
                controller_state=self.session.controller_state,
                read_model=read_model,
            )

        with self._lock:
            runtime = self._sessions.get(target_run_id)
            if runtime is None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="no_active_run",
                    error_message="No active run is available.",
                    run_id=target_run_id,
                    controller_state=self.session.controller_state,
                )
            if runtime.action_running:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="action_already_running",
                    error_message="A controller action is already running.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            if runtime.pending_approval is not None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="pending_approval_exists",
                    error_message="A pending approval must be handled before progress can continue.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
            self._mark_action_running_locked(target_run_id, "routine_progress")
            worker = self._new_worker(self._routine_worker, target_run_id, 0)
            runtime.current_worker = worker
            self._touch_runtime_locked(runtime)
            worker.start()

        return LocalControllerOperationResult(
            ok=True,
            reason_code="routine_worker_started",
            run_id=target_run_id,
            controller_state=self.session.controller_state,
            read_model=self.get_current_state(target_run_id).read_model,
        )

    def request_cancel(self, run_id: str | None = None) -> LocalControllerOperationResult:
        with self._lock:
            target_run_id = run_id or self.session.active_run_id
            runtime = self._sessions.get(target_run_id) if target_run_id else None
            if target_run_id is None or runtime is None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="no_active_run",
                    error_message="No active run is available.",
                    controller_state=self.session.controller_state,
                )
            runtime.cancel_requested.set()
            runtime.pending_approval = None
            runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            runtime.automatic_burst_reason = "operator_cancelled"
            runtime.action_running = False
            runtime.current_action_kind = None
            runtime.current_action_started_at = None
            runtime.waiting_for_chatgpt = False
            self._touch_runtime_locked(runtime)

        # Emergency termination must not depend on SQLite being writable.
        termination = terminate_codex_run(target_run_id, ledger=self.ledger)
        with self._lock:
            runtime.cancel_termination = termination
        persistence_error = None
        try:
            self.ledger.add_event(
                target_run_id,
                LOCAL_CONTROLLER_CANCEL_REQUESTED_EVENT_TYPE,
                LOCAL_CONTROLLER_CANCEL_REQUESTED_MESSAGE,
                {
                    "source": LOCAL_CONTROLLER_SOURCE,
                    "controller_mode": LOCAL_CONTROLLER_MODE,
                    "process_termination": termination,
                },
            )
            self.ledger.update_run_status(
                target_run_id,
                RunStatus.FAILED,
                error="Run cancelled by operator.",
            )
        except (AttributeError, TypeError):
            pass
        except sqlite3.Error as exc:
            persistence_error = str(exc)
        try:
            with self._lock:
                self._persist_session_locked()
            self._release_conversation_claim_if_hard_terminal(target_run_id)
        except sqlite3.Error as exc:
            persistence_error = str(exc)
        stopped = bool(termination.get("terminated")) or termination.get("reason_code") == "codex_process_not_running"
        return LocalControllerOperationResult(
            ok=stopped,
            reason_code="cancel_requested" if stopped else "codex_process_termination_failed",
            error_message=None if stopped else str(termination.get("error_message") or "Controller stopped, but Codex termination could not be confirmed. Try Emergency stop again."),
            run_id=target_run_id,
            controller_state=LOCAL_CONTROLLER_STATE_BLOCKED,
            metadata={"process_termination": termination, "persistence_error": persistence_error},
        )

    def request_force_continue(self, run_id: str | None = None) -> LocalControllerOperationResult:
        with self._lock:
            target = run_id or self.session.active_run_id
            runtime = self._sessions.get(target) if target else None
            def denied(reason: str, message: str):
                return LocalControllerOperationResult(ok=False, run_id=target, reason_code=reason, error_message=message)
            if target is None:
                return denied("no_active_run", "No known run is available to continue.")
            if runtime is not None and (runtime.action_running or (runtime.current_worker is not None and runtime.current_worker.is_alive())):
                return denied("action_already_running", "The current worker must stop before this session can continue.")
            if self.durability.status().get("blocked"):
                return denied("ledger_durability_blocked", "Ledger persistence must recover before continuation.")
            run = self.ledger.get_run(target)
            if not isinstance(run, dict):
                return denied("run_not_found" if runtime is not None else "no_active_run", "Run not found.")
            events = self.ledger.list_events(target)
            try:
                provider_for_events(target, events)
            except ProviderResolutionError as exc:
                return denied(exc.reason_code, str(exc))
            session = codex_session_details(target, events)
            if not session.get("session_id"):
                return denied("codex_session_unavailable", "This run has no recoverable Codex session ID.")
            existing = latest_open_invocation(target, events=events)
            if existing is not None and existing.status == STATUS_LIVE:
                return denied("action_already_running", "Codex is still running. Stop it before continuing.")
            if existing is not None and existing.status == STATUS_UNCERTAIN:
                return denied("codex_invocation_uncertain", "Existing Codex completion is unproven; reconcile it before continuing.")
            read_model = self._build_read_model(target)
            if not read_model.configuration_complete or not read_model.repository_path or not read_model.sandbox:
                return denied("run_configuration_missing", "The persisted run configuration is unavailable.")
            if len([other for other in self._live_session_ids_locked() if other != target]) >= self.max_active_sessions:
                return denied("session_capacity_reached", "Stop another session before continuing this one; all active slots are occupied.")
            claim = self._verify_conversation_claim_for_advancement(target)
            if not claim.ok:
                return denied(claim.reason_code or CONVERSATION_CLAIM_CONFLICT_REASON_CODE, claim.error_message or "Another session owns this conversation.")
            # This explicit operator action authorizes continuation even after
            # local rejection/approval stops. Preserve Codex's own safeguards,
            # the original execution profile, and the exact session identity.
            self.ledger.add_event(target, "local_controller_continue_requested", "Operator requested continuation in the same Codex session.", {
                **session,
                "previous_run_status": run.get("status"),
                "local_approval_overridden": bool(
                    (runtime is not None and runtime.pending_approval is not None)
                    or run.get("status") in {"waiting_for_approval", "rejected"}
                ),
            })
            if runtime is None:
                # Restore intentionally omits finished/failed runtimes. Manual
                # continuation recovers one only after the durable gates pass.
                runtime = self._get_or_create_session(target)
                runtime.repository_path = read_model.repository_path
                runtime.sandbox = read_model.sandbox
                runtime.allow_destination_navigation = read_model.allow_destination_navigation
                binding = read_model.destination_binding or {}
                runtime.project_title = _string_or_none(binding.get("project_title"))
                runtime.chat_title = _string_or_none(binding.get("chat_title"))
            runtime.cancel_requested.clear()
            runtime.cancel_termination = None
            runtime.pending_approval = None
            runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
            self._mark_action_running_locked(target, "codex_continue")
            worker = self._new_worker(self._continue_worker, target, session["session_id"], read_model.repository_path, read_model.sandbox)
            runtime.current_worker = worker
            self._persist_session_locked()
            worker.start()
        return LocalControllerOperationResult(ok=True, run_id=target, reason_code="continue_worker_started", metadata=session)

    def retry_failed_action(
        self,
        failure_event_id: int,
        run_id: str | None = None,
    ) -> LocalControllerOperationResult:
        if isinstance(failure_event_id, bool) or not isinstance(failure_event_id, int) or failure_event_id <= 0:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="invalid_failure_event_id",
                error_message="failure_event_id must be a positive integer.",
                controller_state=self.session.controller_state,
            )

        with self._lock:
            target_run_id = run_id or self.session.active_run_id
            runtime = self._sessions.get(target_run_id) if target_run_id else None
            if target_run_id is None or runtime is None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="no_active_run",
                    error_message="No active run is available.",
                    controller_state=self.session.controller_state,
                )
            if runtime.action_running:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="action_already_running",
                    error_message="A controller action is already running.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            failure = _latest_unresolved_action_failure(
                self.ledger.list_events(target_run_id),
            )
            if failure is None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="no_retryable_failure",
                    error_message="No unresolved controller action failure is available.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                )
            if failure["event_id"] != failure_event_id:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="stale_failure_retry",
                    error_message="The requested failure is no longer the latest unresolved failure.",
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                    metadata={"latest_failure": failure},
                )
            if failure.get("retryable") is not True:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="failure_requires_reconciliation",
                    error_message=str(
                        failure.get("recovery_message")
                        or "This failure cannot be retried safely without review."
                    ),
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                    metadata={"latest_failure": failure},
                )

            # A retry can resume a needs_review run, so it must first prove
            # exclusive ownership of the bound conversation. If another live
            # session reclaimed the chat while this run was replaceable, the
            # retry fails closed instead of producing two live owners.
            claim_outcome = self._verify_conversation_claim_for_advancement(
                target_run_id
            )
            if not claim_outcome.ok:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code=claim_outcome.reason_code
                    or CONVERSATION_CLAIM_CONFLICT_REASON_CODE,
                    error_message=claim_outcome.error_message,
                    run_id=target_run_id,
                    controller_state=runtime.controller_state,
                    metadata={"latest_failure": failure},
                )

            restore_failure = self._restore_retryable_run_status(target_run_id, failure)
            if restore_failure is not None:
                return restore_failure

            self.ledger.add_event(
                target_run_id,
                LOCAL_CONTROLLER_RETRY_REQUESTED_EVENT_TYPE,
                LOCAL_CONTROLLER_RETRY_REQUESTED_MESSAGE,
                {
                    "schema_version": LOCAL_CONTROLLER_RETRY_SCHEMA_VERSION,
                    "failure_event_id": failure_event_id,
                    "action_key": failure.get("action_key"),
                    "reason_code": failure.get("reason_code"),
                    "requested_at": datetime.now(UTC).isoformat(),
                    "source": "local_dashboard",
                },
            )

            runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
            runtime.pending_approval = None
            self._mark_action_running_locked(
                target_run_id,
                f"retry:{failure.get('action_key') or 'failed_action'}",
            )
            worker = self._new_worker(
                self._retry_worker,
                target_run_id,
                failure_event_id,
                failure,
            )
            runtime.current_worker = worker
            self._touch_runtime_locked(runtime)
            worker.start()

        return LocalControllerOperationResult(
            ok=True,
            reason_code="retry_worker_started",
            run_id=target_run_id,
            controller_state=self.session.controller_state,
            metadata={
                "failure_event_id": failure_event_id,
                "action_key": failure.get("action_key"),
            },
        )

    def _restore_retryable_run_status(
        self,
        run_id: str,
        failure: dict[str, Any],
    ) -> LocalControllerOperationResult | None:
        run = self.ledger.get_run(run_id)
        if not isinstance(run, dict):
            return LocalControllerOperationResult(
                ok=False,
                reason_code="run_not_found",
                error_message=f"Run not found: {run_id}",
                run_id=run_id,
                controller_state=self.session.controller_state,
            )
        current_status = str(run.get("status") or "")
        previous_status = str(failure.get("run_status_before_action") or "")
        failure_status = str(failure.get("run_status_after_action") or "")
        if current_status != RunStatus.NEEDS_REVIEW.value:
            return None
        if (
            failure_status != RunStatus.NEEDS_REVIEW.value
            or previous_status not in {RunStatus.COMPLETED.value, RunStatus.APPROVED.value}
        ):
            return LocalControllerOperationResult(
                ok=False,
                reason_code="retry_status_restore_unsafe",
                error_message=(
                    "The current needs_review status cannot be tied safely to "
                    "this failed action, so it was not changed."
                ),
                run_id=run_id,
                controller_state=self.session.controller_state,
                metadata={"latest_failure": failure},
            )
        update_status = getattr(self.ledger, "update_run_status", None)
        if not callable(update_status):
            return LocalControllerOperationResult(
                ok=False,
                reason_code="retry_status_restore_unavailable",
                error_message="Run status restoration is unavailable.",
                run_id=run_id,
                controller_state=self.session.controller_state,
            )
        update_status(
            run_id,
            RunStatus(previous_status),
            final_summary=run.get("final_summary"),
            error=None,
        )
        self.ledger.add_event(
            run_id,
            LOCAL_CONTROLLER_RETRY_STATUS_RESTORED_EVENT_TYPE,
            "Retry restored the pre-failure run status.",
            {
                "schema_version": LOCAL_CONTROLLER_RETRY_SCHEMA_VERSION,
                "failure_event_id": failure.get("event_id"),
                "previous_status": current_status,
                "restored_status": previous_status,
            },
        )
        return None

    def get_chatgpt_ui_lease_status(self) -> LocalControllerOperationResult:
        lease = _chatgpt_ui_lease_status(ledger=self.ledger)
        return LocalControllerOperationResult(
            ok=True,
            reason_code="chatgpt_ui_lease_status_loaded",
            controller_state=self.session.controller_state,
            metadata={"chatgpt_ui_lease": lease},
        )

    def release_stale_chatgpt_ui_lease(
        self,
        *,
        owning_run_id: str,
        owner_pid: int,
        acquired_at: str,
        active_event_id: int,
        expected_lease_token_sha256: str,
        expected_run_status: str | None,
        confirm_stale: bool,
        reason: str,
        allow_owner_pid_alive: bool = False,
    ) -> LocalControllerOperationResult:
        if not confirm_stale:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="manual_stale_lease_confirmation_required",
                error_message="Manual stale ChatGPT UI lease release requires operator confirmation.",
                controller_state=self.session.controller_state,
                metadata={"chatgpt_ui_lease": _chatgpt_ui_lease_status(ledger=self.ledger)},
            )

        reason_text = str(reason or "").strip()
        if not reason_text:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="manual_stale_lease_reason_required",
                error_message="Manual stale ChatGPT UI lease release requires a human-readable reason.",
                controller_state=self.session.controller_state,
                metadata={"chatgpt_ui_lease": _chatgpt_ui_lease_status(ledger=self.ledger)},
            )

        lease = _chatgpt_ui_lease_status(ledger=self.ledger)
        mismatch = _lease_release_request_mismatch(
            lease,
            owning_run_id=owning_run_id,
            owner_pid=owner_pid,
            acquired_at=acquired_at,
            active_event_id=active_event_id,
            expected_lease_token_sha256=expected_lease_token_sha256,
            expected_run_status=expected_run_status,
        )
        if mismatch is not None:
            return LocalControllerOperationResult(
                ok=False,
                reason_code=mismatch,
                error_message="Active ChatGPT UI lease no longer matches the displayed lease.",
                controller_state=self.session.controller_state,
                metadata={"chatgpt_ui_lease": lease},
            )

        owner_pid_state = lease.get("owner_pid_state")
        if owner_pid_state == "alive" and not allow_owner_pid_alive:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="chatgpt_ui_lease_owner_pid_alive",
                error_message="Owner PID currently appears alive; manual release requires explicit PID-reuse override.",
                controller_state=self.session.controller_state,
                metadata={"chatgpt_ui_lease": lease},
            )
        if owner_pid_state == "unknown":
            return LocalControllerOperationResult(
                ok=False,
                reason_code="chatgpt_ui_lease_owner_pid_unknown",
                error_message="Owner PID liveness is unknown; manual release is not available from the dashboard.",
                controller_state=self.session.controller_state,
                metadata={"chatgpt_ui_lease": lease},
            )

        if lease.get("owning_run_status") not in STALE_LEASE_TERMINAL_RUN_STATUSES:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="chatgpt_ui_lease_owner_run_not_terminal",
                error_message="Owner run is not in a terminal or review state.",
                controller_state=self.session.controller_state,
                metadata={"chatgpt_ui_lease": lease},
            )

        result = self.ledger.manual_release_stale_chatgpt_ui_lease(
            owning_run_id=owning_run_id,
            owner_pid=owner_pid,
            acquired_at=acquired_at,
            active_event_id=active_event_id,
            expected_run_status=expected_run_status,
            expected_lease_token_sha256=expected_lease_token_sha256,
            reason=reason_text,
            source="local_dashboard_stale_release",
            confirm_stale=True,
        )
        ok = getattr(result, "status", None) == default_ledger.AtomicChatGPTUILeaseStatus.RELEASED
        refreshed = _chatgpt_ui_lease_status(ledger=self.ledger)
        return LocalControllerOperationResult(
            ok=ok,
            reason_code=None if ok else getattr(result, "reason_code", None) or "manual_stale_lease_release_failed",
            error_message=None if ok else getattr(result, "error_message", None),
            run_id=getattr(result, "run_id", None),
            controller_state=self.session.controller_state,
            metadata={
                "chatgpt_ui_lease": refreshed,
                "release": {
                    "status": str(getattr(result, "status", "")),
                    "event_written": bool(getattr(result, "event_written", False)),
                    "event_id": getattr(result, "event_id", None),
                    "run_id": getattr(result, "run_id", None),
                    "owning_run_id": getattr(result, "owning_run_id", None),
                    "owner_pid": getattr(result, "owner_pid", None),
                    "acquired_at": getattr(result, "acquired_at", None),
                    "released_at": getattr(result, "released_at", None),
                    "active_event_id": getattr(result, "active_event_id", None),
                    "run_status": getattr(result, "run_status", None),
                    "reason_code": getattr(result, "reason_code", None),
                    "error_message": getattr(result, "error_message", None),
                },
            },
        )

    def get_current_state(self, run_id: str | None = None) -> LocalControllerOperationResult:
        with self._lock:
            active_run_id = self.session.active_run_id
            target_run_id = run_id or active_run_id
            runtime = self._runtime_snapshot_locked(target_run_id)
        if target_run_id is None:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="no_active_run",
                error_message="No active run is available.",
                controller_state=runtime["controller_state"],
            )

        read_model = self._build_read_model(target_run_id)
        if (
            read_model.requires_human_approval
            and not runtime["pending_approval_available"]
            and not runtime["action_running"]
        ):
            runtime = {
                **runtime,
                "notice": "approval_snapshot_unavailable_after_controller_restart",
            }
        read_model = replace(
            read_model, controller_runtime=runtime,
            terminal=read_model.terminal and not runtime["action_running"],
            blocked=read_model.blocked and not runtime["action_running"],
        )
        return LocalControllerOperationResult(
            ok=True,
            reason_code="state_loaded",
            run_id=target_run_id,
            controller_state=runtime["controller_state"],
            read_model=read_model,
        )

    def get_current_progress(
        self,
        *,
        after_sequence: int = 0,
        limit: int = default_ledger.CODEX_PROGRESS_DEFAULT_LIMIT,
        snapshot: bool = False,
    ) -> LocalControllerOperationResult:
        with self._lock:
            run_id = self.session.active_run_id
            controller_state = self.session.controller_state
        if run_id is None:
            return LocalControllerOperationResult(
                ok=True,
                reason_code="no_active_run",
                controller_state=controller_state,
                metadata={
                    "progress": _codex_progress_payload(
                        None,
                        [],
                        after_sequence=0 if snapshot else after_sequence,
                    )
                },
            )
        return self.get_run_progress(
            run_id,
            after_sequence=after_sequence,
            limit=limit,
            snapshot=snapshot,
        )

    def get_run_progress(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        limit: int = default_ledger.CODEX_PROGRESS_DEFAULT_LIMIT,
        snapshot: bool = False,
    ) -> LocalControllerOperationResult:
        target = str(run_id or "").strip()
        if not target:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="invalid_run_id",
                error_message="run_id is required.",
                controller_state=self.session.controller_state,
            )
        with self._lock:
            known = set(self._known_session_run_ids_locked())
            runtime = self._sessions.get(target)
            controller_state = (
                runtime.controller_state
                if runtime is not None
                else self.session.controller_state
            )
        if target not in known:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="run_not_found",
                error_message="Unknown or stale run_id.",
                run_id=target,
                controller_state=self.session.controller_state,
            )
        try:
            if snapshot:
                events = self.ledger.get_codex_progress_snapshot(target, limit=limit)
            else:
                events = self.ledger.list_codex_progress_events(
                    target,
                    after_sequence=after_sequence,
                    limit=limit,
                )
        except AttributeError:
            events = []
        return LocalControllerOperationResult(
            ok=True,
            reason_code="progress_loaded",
            run_id=target,
            controller_state=controller_state,
            metadata={
                "progress": _codex_progress_payload(
                    target,
                    events,
                    after_sequence=0 if snapshot else after_sequence,
                )
            },
        )

    def known_session_run_ids(self) -> list[str]:
        with self._lock:
            return self._known_session_run_ids_locked()

    def _known_session_run_ids_locked(self) -> list[str]:
        ids: list[str] = []
        seen: set[str] = set()
        for run_id in self._sessions:
            if run_id not in seen:
                ids.append(run_id)
                seen.add(run_id)
        focused = self.session.active_run_id
        if focused and focused not in seen:
            ids.append(focused)
        return ids

    def focus_run(self, run_id: str) -> LocalControllerOperationResult:
        """Switch dashboard/legacy /current focus. Does not touch workers."""

        target = str(run_id or "").strip()
        if not target:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="invalid_run_id",
                error_message="run_id is required.",
                controller_state=self.session.controller_state,
            )
        with self._lock:
            runtime = self._sessions.get(target)
            if runtime is None:
                return LocalControllerOperationResult(
                    ok=False,
                    reason_code="run_not_found",
                    error_message="Unknown or stale run_id.",
                    run_id=target,
                    controller_state=self.session.controller_state,
                )
            previous_focus = self.session.active_run_id
            sibling_worker_states = {
                other_id: {
                    "controller_state": other.controller_state,
                    "action_running": other.action_running,
                    "current_action_kind": other.current_action_kind,
                    "waiting_for_chatgpt": other.waiting_for_chatgpt,
                    "pending_approval_available": other.pending_approval is not None,
                    "cancel_requested": other.cancel_requested.is_set(),
                }
                for other_id, other in self._sessions.items()
                if other_id != target
            }
            self._apply_focused_runtime(runtime)
            self._persist_session_locked()
            focused_worker = {
                "controller_state": runtime.controller_state,
                "action_running": runtime.action_running,
                "current_action_kind": runtime.current_action_kind,
                "waiting_for_chatgpt": runtime.waiting_for_chatgpt,
            }
        return LocalControllerOperationResult(
            ok=True,
            reason_code="run_focused",
            run_id=target,
            controller_state=runtime.controller_state,
            read_model=self.get_current_state(target).read_model,
            metadata={
                "previous_focused_run_id": previous_focus,
                "focused_run_id": target,
                "focused_worker": focused_worker,
                "sibling_worker_states": sibling_worker_states,
            },
        )

    def get_run_state(self, run_id: str) -> LocalControllerOperationResult:
        target = str(run_id or "").strip()
        if not target:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="invalid_run_id",
                error_message="run_id is required.",
                controller_state=self.session.controller_state,
            )
        with self._lock:
            known = set(self._known_session_run_ids_locked())
        if target not in known:
            return LocalControllerOperationResult(
                ok=False,
                reason_code="run_not_found",
                error_message="Unknown or stale run_id.",
                run_id=target,
                controller_state=self.session.controller_state,
            )
        return self.get_current_state(target)

    def list_sessions(self) -> LocalControllerOperationResult:
        """Stable operator read model for live/resumable registered sessions."""

        with self._lock:
            run_ids = self._known_session_run_ids_locked()
            focused_run_id = self.session.active_run_id
            live_ids = set(self._live_session_ids_locked())
            max_active = self.max_active_sessions
            controller_state = self.session.controller_state
            durability = self.durability.status()

        lease_payload = self._chatgpt_lease_snapshot()
        queue_payload = self._chatgpt_queue_snapshot()
        queue_by_run = {
            str(entry.get("run_id")): entry
            for entry in queue_payload.get("entries") or []
            if isinstance(entry, dict) and entry.get("run_id")
        }
        lease_owner = lease_payload.get("owning_run_id") if lease_payload.get("active") else None

        sessions: list[dict[str, Any]] = []
        for run_id in run_ids:
            state = self.get_current_state(run_id)
            sessions.append(
                self._session_list_entry(
                    run_id,
                    state=state,
                    focused_run_id=focused_run_id,
                    live=run_id in live_ids,
                    lease_owner=lease_owner if isinstance(lease_owner, str) else None,
                    queue_entry=queue_by_run.get(run_id),
                )
            )

        live_count = len(live_ids)
        remaining = max(0, max_active - live_count)
        return LocalControllerOperationResult(
            ok=True,
            reason_code="sessions_listed",
            run_id=focused_run_id,
            controller_state=controller_state,
            metadata={
                "focused_run_id": focused_run_id,
                "max_active_sessions": max_active,
                "live_session_count": live_count,
                "session_capacity_remaining": remaining,
                "ledger_durability": durability,
                "chatgpt_lane": {
                    "lease_active": bool(lease_payload.get("active")),
                    "lease_owning_run_id": lease_owner if isinstance(lease_owner, str) else None,
                    "queue": queue_payload.get("entries") or [],
                    "queue_head_run_id": queue_payload.get("head_run_id"),
                    "queue_ok": bool(queue_payload.get("ok", True)),
                },
                "sessions": sessions,
            },
        )

    def _chatgpt_lease_snapshot(self) -> dict[str, Any]:
        try:
            result = self.get_chatgpt_ui_lease_status()
        except Exception:
            return {"active": False, "owning_run_id": None}
        metadata = result.metadata if isinstance(result.metadata, dict) else {}
        lease = metadata.get("chatgpt_ui_lease")
        return lease if isinstance(lease, dict) else {"active": False, "owning_run_id": None}

    def _chatgpt_queue_snapshot(self) -> dict[str, Any]:
        describe = getattr(self.ledger, "describe_chatgpt_handoff_queue", None)
        if not callable(describe):
            return {"ok": True, "head_run_id": None, "entries": []}
        try:
            snapshot = describe()
        except Exception:
            return {"ok": False, "head_run_id": None, "entries": []}
        return snapshot if isinstance(snapshot, dict) else {"ok": True, "head_run_id": None, "entries": []}

    def _session_list_entry(
        self,
        run_id: str,
        *,
        state: LocalControllerOperationResult,
        focused_run_id: str | None,
        live: bool,
        lease_owner: str | None,
        queue_entry: dict[str, Any] | None,
    ) -> dict[str, Any]:
        read_model = state.read_model
        runtime = (
            read_model.controller_runtime
            if read_model is not None and isinstance(read_model.controller_runtime, dict)
            else {}
        )
        destination = (
            read_model.destination_binding
            if read_model is not None and isinstance(read_model.destination_binding, dict)
            else {}
        )
        registered = self._sessions.get(run_id)
        project_title = None
        chat_title = None
        repository_path = None
        sandbox = None
        if registered is not None:
            project_title = registered.project_title
            chat_title = registered.chat_title
            repository_path = registered.repository_path
            sandbox = registered.sandbox
        if read_model is not None:
            project_title = project_title or (
                destination.get("project_title") if destination else None
            )
            chat_title = chat_title or (destination.get("chat_title") if destination else None)
            repository_path = repository_path or read_model.repository_path
            sandbox = sandbox or read_model.sandbox

        failure = read_model.latest_failure if read_model is not None else None
        last_summary = runtime.get("last_action_result_summary")
        wait_reason = None
        if isinstance(last_summary, dict) and last_summary.get("waiting_for_chatgpt"):
            wait_reason = last_summary.get("reason_code")
        elif isinstance(last_summary, dict) and last_summary.get("reason_code") in CHATGPT_WAIT_REASON_CODES:
            wait_reason = last_summary.get("reason_code")

        waiting_for_chatgpt = bool(runtime.get("waiting_for_chatgpt"))
        owns_lease = bool(lease_owner and lease_owner == run_id)
        queue_position = queue_entry.get("position") if isinstance(queue_entry, dict) else None
        queue_status = queue_entry.get("status") if isinstance(queue_entry, dict) else None
        queue_is_head = bool(queue_entry.get("is_head")) if isinstance(queue_entry, dict) else False
        controller_state = str(
            runtime.get("controller_state")
            or (registered.controller_state if registered is not None else LOCAL_CONTROLLER_STATE_IDLE)
        )

        operator = session_operator_view(
            controller_state=controller_state,
            runtime=runtime,
            read_model=read_model,
            waiting_for_chatgpt=waiting_for_chatgpt,
            owns_lease=owns_lease,
            queue_is_head=queue_is_head,
            queue_status=queue_status if isinstance(queue_status, str) else None,
        )

        updated_at = None
        created_at = None
        try:
            run_row = self.ledger.get_run(run_id)
        except Exception:
            run_row = None
        if isinstance(run_row, dict):
            updated_at = run_row.get("updated_at")
            created_at = run_row.get("created_at")

        terminal = bool(getattr(read_model, "terminal", False)) if read_model is not None else (
            controller_state in LOCAL_CONTROLLER_TERMINAL_STATES
        )
        terminal = terminal and not runtime.get("action_running")
        return {
            "run_id": run_id,
            "focused": run_id == focused_run_id,
            "live": live,
            "terminal": terminal,
            "project_title": project_title,
            "chat_title": chat_title,
            "repository_path": repository_path,
            "sandbox": sandbox,
            "controller_state": controller_state,
            "run_status": getattr(read_model, "run_status", None) if read_model is not None else None,
            "current_stage": getattr(read_model, "current_stage", None) if read_model is not None else None,
            "planner_action": getattr(read_model, "planner_action", None) if read_model is not None else None,
            "planner_reason_code": (
                getattr(read_model, "planner_reason_code", None) if read_model is not None else None
            ),
            "action_running": bool(runtime.get("action_running")),
            "current_action_kind": runtime.get("current_action_kind"),
            "current_action_started_at": runtime.get("current_action_started_at"),
            "codex_running": _session_codex_running(controller_state, runtime),
            "waiting_for_chatgpt": waiting_for_chatgpt,
            "chatgpt_wait_count": runtime.get("chatgpt_wait_count") or 0,
            "chatgpt_wait_reason_code": wait_reason,
            "chatgpt_owns_lease": owns_lease,
            "chatgpt_queue_position": queue_position,
            "chatgpt_queue_status": queue_status,
            "chatgpt_queue_is_head": queue_is_head,
            "waiting_for_approval": bool(
                runtime.get("pending_approval_available")
                or (read_model is not None and read_model.requires_human_approval)
            ),
            "approval_kind": runtime.get("pending_approval_kind")
            or (getattr(read_model, "approval_kind", None) if read_model is not None else None),
            "retrying": operator["operator_status"] == "retrying",
            "reconciliation_needed": operator["operator_status"]
            in {
                "reconciliation_needed",
                "conversation_claim_conflict",
                "retry_after_fix",
                "review_required",
            },
            "needs_user_action": operator["needs_user_action"],
            "latest_reason_code": operator["latest_reason_code"],
            "latest_failure_summary": operator["latest_failure_summary"],
            "latest_failure": _session_failure_preview(failure),
            "operator_status": operator["operator_status"],
            "operator_status_label": operator["operator_status_label"],
            "operator_tone": operator["operator_tone"],
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def _initial_worker(
        self,
        run_id: str,
        initial_instruction: str,
        repository_path: str,
        sandbox: str,
        timeout_seconds: float | None,
    ) -> None:
        try:
            if not self._wait_for_durability(run_id):
                return
            run = self.ledger.get_run(run_id)
            result = self.initial_run_executor(
                run_id=run_id,
                run=run,
                initial_instruction=initial_instruction,
                repository_path=repository_path,
                sandbox=sandbox,
                timeout_seconds=None,
            )
            if self._cancel_requested_for(run_id):
                return
            summary = _action_result_summary(result, "initial_run")
            with self._lock:
                runtime = self._get_or_create_session(run_id)
                runtime.last_action_result_summary = summary
                self._touch_runtime_locked(runtime)
            if not _result_ok(result):
                self._pause_for_action_failure(
                    run_id,
                    action_key="initial_codex",
                    result=result,
                    run_status_before_action=(
                        str(run.get("status") or "") if isinstance(run, dict) else None
                    ),
                    source="initial_worker",
                    retry_context={
                        "repository_path": repository_path,
                        "sandbox": sandbox,
                    },
                )
                return
            self._automatic_progress_loop(run_id, starting_burst_count=0)
        except Exception as exc:
            self._record_worker_exception(
                exc,
                run_id=run_id,
                action_key="initial_codex",
                retry_context={
                    "repository_path": repository_path,
                    "sandbox": sandbox,
                },
            )
        finally:
            self._clear_action_running(run_id)

    def _routine_worker(self, run_id: str, starting_burst_count: int) -> None:
        try:
            self._automatic_progress_loop(run_id, starting_burst_count=starting_burst_count)
        except Exception as exc:
            self._record_worker_exception(
                exc,
                run_id=run_id,
                action_key=self._action_kind_for(run_id) or "routine_progress",
            )
        finally:
            self._clear_action_running(run_id)

    def _continue_worker(self, run_id: str, session_id: str, repository_path: str, sandbox: str) -> None:
        try:
            if self._cancel_requested_for(run_id) or not self._wait_for_durability(run_id):
                return
            result = self.codex_resume_executor(
                run_id=run_id, run=self.ledger.get_run(run_id),
                repository_path=repository_path, sandbox=sandbox,
                session_id=session_id, ledger=self.ledger,
            )
            if self._cancel_requested_for(run_id):
                return
            if not _result_ok(result):
                self._pause_for_action_failure(run_id, action_key="codex_continue", result=result, run_status_before_action=None, source="manual_continue")
                return
            failure = _latest_unresolved_action_failure(self.ledger.list_events(run_id))
            if failure is not None:
                self._record_failure_resolved(run_id, failure["event_id"], failure.get("action_key") or "codex_continue", result)
            self._automatic_progress_loop(run_id, starting_burst_count=0)
        except Exception as exc:
            self._record_worker_exception(exc, run_id=run_id, action_key="codex_continue")
        finally:
            self._clear_action_running(run_id)

    def _retry_worker(
        self,
        run_id: str,
        failure_event_id: int,
        failure: dict[str, Any],
    ) -> None:
        try:
            if not self._wait_for_durability(run_id):
                return
            action_key = str(failure.get("action_key") or "")
            if action_key == "initial_codex":
                self._retry_initial_codex(run_id, failure_event_id, failure)
                return

            read_model = self._build_read_model(run_id)
            if not read_model.configuration_complete or not read_model.repository_path or not read_model.sandbox:
                self._pause_for_action_failure(
                    run_id,
                    action_key=action_key or "routine_progress",
                    result=_controller_failure_result(
                        "run_configuration_missing",
                        "Run configuration is missing; retry could not start.",
                    ),
                    run_status_before_action=read_model.run_status,
                    source="manual_retry",
                    supersedes_failure_event_id=failure_event_id,
                )
                return
            if read_model.planner_action != action_key:
                self._pause_for_action_failure(
                    run_id,
                    action_key=action_key or "routine_progress",
                    result=_controller_failure_result(
                        "retry_planner_action_changed",
                        (
                            "The planner no longer selects the failed action "
                            f"(expected {action_key!r}, got {read_model.planner_action!r})."
                        ),
                        retryable=False,
                    ),
                    run_status_before_action=read_model.run_status,
                    source="manual_retry",
                    supersedes_failure_event_id=failure_event_id,
                )
                return

            result = self.run_supervision_step(
                run_id,
                read_model.repository_path,
                read_model.sandbox,
                approval_mode="auto",
                expected_planner_action=action_key,
                expected_event_ids=_planner_event_ids(read_model),
                expected_prompt_sha256=_string_or_none(
                    read_model.planner_metadata.get("prompt_sha")
                ),
                allow_destination_navigation=self._navigation_for_handoff(
                    run_id, read_model.allow_destination_navigation
                ),
                ledger=self.ledger,
                **self._supervision_handoff_kwargs(run_id),
            )
            if self._cancel_requested_for(run_id):
                return
            with self._lock:
                runtime = self._get_or_create_session(run_id)
                runtime.last_action_result_summary = _action_result_summary(
                    result,
                    "manual_retry",
                )
                self._touch_runtime_locked(runtime)
            if getattr(result, "waiting_for_chatgpt", False):
                self._wait_for_chatgpt_lane(run_id, result)
                self._automatic_progress_loop(run_id, starting_burst_count=0)
                return
            if not _result_ok(result) or getattr(result, "blocked", False):
                self._pause_for_action_failure(
                    run_id,
                    action_key=action_key,
                    result=result,
                    run_status_before_action=read_model.run_status,
                    source="manual_retry",
                    supersedes_failure_event_id=failure_event_id,
                )
                return

            self._record_failure_resolved(
                run_id,
                failure_event_id,
                action_key,
                result,
            )
            self._automatic_progress_loop(run_id, starting_burst_count=0)
        except Exception as exc:
            self._record_worker_exception(
                exc,
                run_id=run_id,
                action_key=str(failure.get("action_key") or "manual_retry"),
                retry_context={"retried_failure_event_id": failure_event_id},
                supersedes_failure_event_id=failure_event_id,
            )
        finally:
            self._clear_action_running(run_id)

    def _retry_initial_codex(
        self,
        run_id: str,
        failure_event_id: int,
        failure: dict[str, Any],
    ) -> None:
        read_model = self._build_read_model(run_id)
        run = self.ledger.get_run(run_id)
        if (
            not isinstance(run, dict)
            or not read_model.repository_path
            or not read_model.sandbox
            or not isinstance(run.get("user_instruction"), str)
        ):
            self._pause_for_action_failure(
                run_id,
                action_key="initial_codex",
                result=_controller_failure_result(
                    "run_configuration_missing",
                    "Initial Codex retry could not reconstruct the run configuration.",
                ),
                run_status_before_action=read_model.run_status,
                source="manual_retry",
                supersedes_failure_event_id=failure_event_id,
            )
            return
        open_item = latest_open_invocation(
            run_id,
            events=self.ledger.list_events(run_id),
        )
        if open_item is not None and open_item.status == STATUS_UNCERTAIN:
            self._pause_for_action_failure(
                run_id,
                action_key="initial_codex",
                result=_controller_failure_result(
                    "codex_invocation_uncertain",
                    "An existing Codex invocation has start evidence without proven completion and will not be replayed.",
                    retryable=False,
                ),
                run_status_before_action=read_model.run_status,
                source="manual_retry",
                retry_context={
                    "repository_path": read_model.repository_path,
                    "sandbox": read_model.sandbox,
                    "codex_invocation_id": open_item.invocation_id,
                },
                supersedes_failure_event_id=failure_event_id,
            )
            return
        result = self.initial_run_executor(
            run_id=run_id,
            run=run,
            initial_instruction=run["user_instruction"],
            repository_path=read_model.repository_path,
            sandbox=read_model.sandbox,
            timeout_seconds=None,
        )
        with self._lock:
            runtime = self._get_or_create_session(run_id)
            runtime.last_action_result_summary = _action_result_summary(
                result,
                "manual_retry_initial_run",
            )
            self._touch_runtime_locked(runtime)
        if not _result_ok(result):
            self._pause_for_action_failure(
                run_id,
                action_key="initial_codex",
                result=result,
                run_status_before_action=read_model.run_status,
                source="manual_retry",
                retry_context={
                    "repository_path": read_model.repository_path,
                    "sandbox": read_model.sandbox,
                },
                supersedes_failure_event_id=failure_event_id,
            )
            return
        self._record_failure_resolved(
            run_id,
            failure_event_id,
            "initial_codex",
            result,
        )
        self._automatic_progress_loop(run_id, starting_burst_count=0)

    def _approval_worker(self, snapshot: PendingApprovalSnapshot, decision: str) -> None:
        try:
            if not self._wait_for_durability(snapshot.run_id):
                return
            with self._lock:
                runtime = self._sessions.get(snapshot.run_id)
                if runtime is not None and runtime.pending_approval == snapshot:
                    runtime.pending_approval = None
                    self._touch_runtime_locked(runtime)
            read_model = self._build_read_model(snapshot.run_id)
            if decision == "approved":
                claim_outcome = self._verify_conversation_claim_for_advancement(
                    snapshot.run_id
                )
                if not claim_outcome.ok:
                    self._pause_for_action_failure(
                        snapshot.run_id,
                        action_key=snapshot.planner_action,
                        result=_controller_failure_result(
                            claim_outcome.reason_code
                            or CONVERSATION_CLAIM_CONFLICT_REASON_CODE,
                            claim_outcome.error_message
                            or "Another live session owns this ChatGPT conversation.",
                            retryable=False,
                        ),
                        run_status_before_action=read_model.run_status,
                        source="conversation_claim_gate",
                    )
                    return
            if not read_model.configuration_complete or not read_model.repository_path or not read_model.sandbox:
                self._pause_for_action_failure(
                    snapshot.run_id,
                    action_key=snapshot.planner_action,
                    result=_controller_failure_result(
                        "run_configuration_missing",
                        "Run configuration is missing; the approved action could not run.",
                    ),
                    run_status_before_action=read_model.run_status,
                    source="approval_decision",
                )
                return
            event_ids = snapshot.planner_metadata.get("event_ids")
            event_ids = event_ids if isinstance(event_ids, dict) else {}
            result = self.run_supervision_step(
                snapshot.run_id,
                read_model.repository_path,
                read_model.sandbox,
                approval_mode="interactive",
                approval_decision=decision,
                expected_planner_action=snapshot.planner_action,
                expected_event_ids=event_ids,
                expected_prompt_sha256=snapshot.expected_prompt_sha256,
                allow_destination_navigation=self._navigation_for_handoff(
                    snapshot.run_id, read_model.allow_destination_navigation
                ),
                ledger=self.ledger,
                **self._supervision_handoff_kwargs(snapshot.run_id),
            )
            if self._cancel_requested_for(snapshot.run_id):
                return
            with self._lock:
                runtime = self._get_or_create_session(snapshot.run_id)
                runtime.last_action_result_summary = _action_result_summary(result, "approval_decision")
                self._touch_runtime_locked(runtime)
            if getattr(result, "waiting_for_chatgpt", False):
                self._wait_for_chatgpt_lane(snapshot.run_id, result)
                self._automatic_progress_loop(snapshot.run_id, starting_burst_count=0)
                return
            if not _result_ok(result) or getattr(result, "blocked", False):
                self._pause_for_action_failure(
                    snapshot.run_id,
                    action_key=snapshot.planner_action,
                    result=result,
                    run_status_before_action=read_model.run_status,
                    source="approval_decision",
                )
                return
            refreshed = self._build_read_model(snapshot.run_id)
            self._commit_state_from_read_model(refreshed, allow_pending_snapshot=False)
        except Exception as exc:
            self._record_worker_exception(
                exc,
                run_id=snapshot.run_id,
                action_key=snapshot.planner_action,
                retry_context={"approval_decision": decision},
            )
        finally:
            self._clear_action_running(snapshot.run_id)

    def _automatic_progress_loop(self, run_id: str, *, starting_burst_count: int) -> None:
        burst_count = starting_burst_count
        while True:
            if self._cancel_requested_for(run_id):
                return
            # Global durability boundary: no new external side effect while
            # durable persistence is unproven. Waiting here is patient and
            # per-run; the session never becomes terminal because of it.
            if not self._wait_for_durability(run_id):
                return
            read_model = self._build_read_model(run_id)
            if read_model.requires_human_approval:
                self._store_pending_approval(read_model)
                return
            if read_model.completed or read_model.blocked or read_model.terminal:
                self._commit_state_from_read_model(read_model, allow_pending_snapshot=False)
                return
            if not read_model.routine_action_available:
                self._commit_state_from_read_model(read_model, allow_pending_snapshot=False)
                return
            if not read_model.repository_path or not read_model.sandbox:
                self._pause_for_action_failure(
                    run_id,
                    action_key=read_model.planner_action or "routine_progress",
                    result=_controller_failure_result(
                        "run_configuration_missing",
                        "Run configuration is missing; routine work could not continue.",
                    ),
                    run_status_before_action=read_model.run_status,
                    source="automatic_progress",
                )
                return

            if (
                read_model.planner_action in CONVERSATION_OWNERSHIP_REQUIRED_ACTIONS
            ):
                claim_outcome = self._verify_conversation_claim_for_advancement(run_id)
                if not claim_outcome.ok:
                    self._pause_for_action_failure(
                        run_id,
                        action_key=read_model.planner_action or "routine_progress",
                        result=_controller_failure_result(
                            claim_outcome.reason_code
                            or CONVERSATION_CLAIM_CONFLICT_REASON_CODE,
                            claim_outcome.error_message
                            or "Another live session owns this ChatGPT conversation.",
                            retryable=False,
                        ),
                        run_status_before_action=read_model.run_status,
                        source="conversation_claim_gate",
                    )
                    return

            with self._lock:
                if self._cancel_requested_for(run_id):
                    runtime = self._sessions.get(run_id)
                    if runtime is not None:
                        runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                        runtime.action_running = False
                        runtime.current_action_kind = None
                        runtime.current_action_started_at = None
                        runtime.waiting_for_chatgpt = False
                        runtime.automatic_burst_reason = "operator_cancelled"
                        self._touch_runtime_locked(runtime)
                    return
                runtime = self._get_or_create_session(run_id)
                runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
                runtime.current_action_kind = read_model.planner_action or "routine_progress"
                runtime.automatic_burst_count = burst_count
                self._touch_runtime_locked(runtime)
            result = self.run_supervision_step(
                run_id,
                read_model.repository_path,
                read_model.sandbox,
                approval_mode="auto",
                allow_destination_navigation=self._navigation_for_handoff(
                    run_id, read_model.allow_destination_navigation
                ),
                ledger=self.ledger,
                **self._supervision_handoff_kwargs(run_id),
            )
            if self._cancel_requested_for(run_id):
                return
            if getattr(result, "waiting_for_chatgpt", False):
                self._wait_for_chatgpt_lane(run_id, result)
                continue
            burst_count += 1
            with self._lock:
                runtime = self._get_or_create_session(run_id)
                runtime.automatic_burst_count = burst_count
                runtime.waiting_for_chatgpt = False
                runtime.chatgpt_wait_count = 0
                runtime.last_action_result_summary = _action_result_summary(result, "routine_step")
                self._touch_runtime_locked(runtime)
            if (
                getattr(result, "blocked", False)
                or getattr(result, "terminal", False)
                or getattr(result, "completed", False)
                or not _result_ok(result)
            ):
                if getattr(result, "blocked", False) or not _result_ok(result):
                    self._pause_for_action_failure(
                        run_id,
                        action_key=read_model.planner_action or "routine_progress",
                        result=result,
                        run_status_before_action=read_model.run_status,
                        source="automatic_progress",
                    )
                    return
                refreshed = self._build_read_model(run_id)
                self._commit_state_from_read_model(
                    refreshed,
                    allow_pending_snapshot=False,
                )
                return

    def _supervision_handoff_kwargs(self, run_id: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "desktop_mutex": self.desktop_mutex,
            "controller_instance_id": self.session.session_id,
            "should_stop": lambda: self._cancel_requested_for(run_id),
        }
        # Per-run ChatGPT app. Classic runs (no target event) keep
        # run_supervision_step's defaults, exactly as before. New-app runs get
        # the new-app services. A malformed or contradictory record raises
        # ChatGPTTargetError, which the worker records and pauses the run on.
        target = get_run_chatgpt_target(run_id, ledger=self.ledger)
        if target.target != CHATGPT_TARGET_CLASSIC:
            kwargs.update(services_for_target(target.target).as_step_kwargs())
        return kwargs

    def _navigation_for_handoff(self, run_id: str, configured: bool) -> bool:
        """Effective navigation policy for one ChatGPT lane slice.

        A single live session keeps its operator-approved checkbox behavior.
        With more than one live session every slice must navigate to and
        re-prove the bound destination, and that forced mode latches for the
        run's remaining lifetime: after a sibling has ever been able to move
        ChatGPT, "already on my chat" can never again be assumed. Navigation
        is still followed by the read-only destination gate before any paste,
        submit, or capture.
        """

        with self._lock:
            runtime = self._get_or_create_session(run_id)
            if (
                not runtime.navigation_forced_multi_live
                and len(self._live_session_ids_locked()) > 1
            ):
                runtime.navigation_forced_multi_live = True
                self._persist_session_locked()
            return bool(configured or runtime.navigation_forced_multi_live)

    def _chatgpt_wait_delay_seconds(self, wait_count: int) -> float:
        # Cap the exponent before the power: 0.5 * 2 ** 1024 raises OverflowError
        # (seen after 1,025 blocked handoff retries), and min() never runs.
        exponent = min(max(0, wait_count - 1), 16)
        return min(
            CHATGPT_WAIT_INITIAL_SECONDS * (2 ** exponent),
            CHATGPT_WAIT_MAX_SECONDS,
        )

    def _interruptible_sleep(self, run_id: str, delay: float) -> None:
        if delay <= 0:
            return
        runtime = self._sessions.get(run_id)
        cancel_event = (
            runtime.cancel_requested if runtime is not None else self.cancel_requested
        )
        sleeper = self._chatgpt_wait_sleeper
        if sleeper is time.sleep:
            cancel_event.wait(timeout=delay)
            return
        if cancel_event.is_set():
            return
        sleeper(delay)

    def _wait_for_chatgpt_lane(self, run_id: str, result: Any) -> None:
        with self._lock:
            if self._cancel_requested_for(run_id):
                return
            runtime = self._get_or_create_session(run_id)
            runtime.waiting_for_chatgpt = True
            runtime.chatgpt_wait_count += 1
            wait_count = runtime.chatgpt_wait_count
            runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
            runtime.last_action_result_summary = {
                "kind": "chatgpt_wait",
                "ok": True,
                "reason_code": _string_or_none(getattr(result, "reason_code", None)),
                "waiting_for_chatgpt": True,
                "wait_count": wait_count,
            }
            self._touch_runtime_locked(runtime)
        self._interruptible_sleep(run_id, self._chatgpt_wait_delay_seconds(wait_count))

    def _wait_for_safe_retry_backoff(self, run_id: str) -> None:
        """Restart a capped exponential backoff after process restart.

        Monotonic deadlines are process-relative and must not be reused.
        Wait-count starts at 1 (0.5s, doubling to 8s). Cancel returns without
        sleeping further.
        """

        with self._lock:
            if self._cancel_requested_for(run_id):
                return
            runtime = self._get_or_create_session(run_id)
            runtime.chatgpt_wait_count += 1
            wait_count = runtime.chatgpt_wait_count
            runtime.last_action_result_summary = {
                "kind": "restore_auto_retry_wait",
                "ok": True,
                "reason_code": "restore_auto_retry",
                "wait_count": wait_count,
            }
            self._touch_runtime_locked(runtime)
        self._interruptible_sleep(run_id, self._chatgpt_wait_delay_seconds(wait_count))

    def _commit_state_from_read_model(
        self,
        read_model: LocalControllerReadModel,
        *,
        allow_pending_snapshot: bool,
    ) -> None:
        if allow_pending_snapshot and read_model.requires_human_approval:
            self._store_pending_approval(read_model)
            return
        with self._lock:
            runtime = self._get_or_create_session(read_model.run_id)
            if runtime.cancel_requested.is_set():
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                runtime.action_running = False
                runtime.waiting_for_chatgpt = False
                runtime.automatic_burst_reason = "operator_cancelled"
                self._touch_runtime_locked(runtime)
                self._persist_session_locked()
                return
            if read_model.completed:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_COMPLETED
            elif read_model.blocked or read_model.terminal:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            else:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_IDLE
            self._touch_runtime_locked(runtime)
            self._persist_session_locked()
        if read_model.completed or read_model.terminal:
            self._release_conversation_claim_if_hard_terminal(
                read_model.run_id,
                loop_finished=bool(read_model.completed),
            )

    def _store_pending_approval(self, read_model: LocalControllerReadModel) -> None:
        snapshot_result = create_pending_approval_snapshot(read_model)
        if snapshot_result.ok:
            with self._lock:
                runtime = self._get_or_create_session(read_model.run_id)
                runtime.pending_approval = snapshot_result.snapshot
                runtime.controller_state = LOCAL_CONTROLLER_STATE_WAITING_FOR_APPROVAL
                runtime.last_action_result_summary = {
                    "kind": "approval_gate",
                    "reason_code": "human_approval_required",
                    "approval_kind": snapshot_result.snapshot.approval_kind
                    if snapshot_result.snapshot
                    else None,
                }
                self._touch_runtime_locked(runtime)
                self._persist_session_locked()
            return
        self._pause_for_action_failure(
            read_model.run_id,
            action_key=read_model.planner_action or "approval_snapshot",
            result=_controller_failure_result(
                snapshot_result.reason_code or "approval_snapshot_invalid",
                snapshot_result.error_message or "The approval snapshot could not be created.",
                retryable=False,
            ),
            run_status_before_action=read_model.run_status,
            source="approval_snapshot",
        )

    def _build_read_model(self, run_id: str) -> LocalControllerReadModel:
        return self.read_model_builder(run_id, ledger=self.ledger, session=self.session)

    def _new_worker(self, target: Callable[..., None], *args: Any) -> threading.Thread:
        first = args[0] if args else None
        run_id = first if isinstance(first, str) else getattr(first, "run_id", None)
        runtime = self._sessions.get(run_id)
        cancellation = runtime.cancel_requested if runtime else None
        def run_worker():
            with codex_cancellation_scope(cancellation):
                target(*args)
        return threading.Thread(target=run_worker, daemon=True)

    def _action_kind_for(self, run_id: str) -> str | None:
        runtime = self._sessions.get(run_id)
        if runtime is not None:
            return runtime.current_action_kind
        if run_id == self.session.active_run_id:
            return self.current_action_kind
        return None

    def _mark_action_running_locked(self, run_id: str, kind: str) -> None:
        runtime = self._get_or_create_session(run_id)
        runtime.action_running = True
        runtime.current_action_kind = kind
        runtime.current_action_started_at = datetime.now(UTC).isoformat()
        runtime.automatic_burst_count = 0
        runtime.automatic_burst_reason = None
        self._touch_runtime_locked(runtime)

    def _clear_action_running(self, run_id: str | None = None) -> None:
        with self._lock:
            target_run_id = run_id or self.session.active_run_id
            if target_run_id is None:
                self.action_running = False
                self.current_action_kind = None
                self.current_action_started_at = None
                self._persist_session_locked()
                return
            runtime = self._sessions.get(target_run_id)
            if runtime is not None:
                runtime.action_running = False
                runtime.current_action_kind = None
                runtime.current_action_started_at = None
                if runtime.cancel_requested.is_set():
                    runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                    runtime.waiting_for_chatgpt = False
                    runtime.automatic_burst_reason = "operator_cancelled"
                    # Governance may have finished while stop was terminating
                    # its process. Cancellation remains the final run status.
                    self.ledger.update_run_status(target_run_id, RunStatus.FAILED, error="Run cancelled by operator.")
                self._touch_runtime_locked(runtime)
            elif target_run_id == self.session.active_run_id:
                self.action_running = False
                self.current_action_kind = None
                self.current_action_started_at = None
            self._persist_session_locked()

    def _persist_session_locked(self) -> None:
        writer = getattr(self.ledger, "save_local_controller_snapshot", None)
        if not callable(writer):
            return
        pending = asdict(self.session.pending_approval) if self.session.pending_approval else None
        sessions: dict[str, Any] = {}
        for run_id, runtime in self._sessions.items():
            sessions[run_id] = {
                "controller_state": runtime.controller_state,
                "pending_approval": (
                    asdict(runtime.pending_approval) if runtime.pending_approval else None
                ),
                "repository_path": runtime.repository_path,
                "sandbox": runtime.sandbox,
                "project_title": runtime.project_title,
                "chat_title": runtime.chat_title,
                "allow_destination_navigation": runtime.allow_destination_navigation,
                "navigation_forced_multi_live": runtime.navigation_forced_multi_live,
            }
        try:
            writer(
                {
                    "schema_version": LOCAL_CONTROLLER_SNAPSHOT_SCHEMA_VERSION,
                    "active_run_id": self.session.active_run_id,
                    "controller_state": self.session.controller_state,
                    "pending_approval": pending,
                    "max_active_sessions": self.max_active_sessions,
                    "sessions": sessions,
                }
            )
        except Exception:
            return

    def _restore_persisted_session(self) -> None:
        """Reconstruct every persisted session independently from durable evidence.

        Stage 6 contract:
        - The snapshot is a convenience read model. Authoritative candidate
          discovery is ledger run rows (via ``list_restore_candidate_runs``),
          then planner/event evidence, with conversation claims as additional
          ownership hints.
        - Every persisted session is reconciled independently. The focused
          run is UI/default-route state only: a terminal or missing focused
          run must never drop live siblings.
        - Safely retryable failures resume automatically with a fresh capped
          backoff. Uncertain side effects stay blocked. Loop-finished and
          failed/rejected runs are not resurrected.
        - If authoritative run listing fails, restore fails closed: no new
          external side effects, durability-blocked, never a healthy-empty boot.
        """

        payloads, previous_focus, discovery_unhealthy = self._collect_restore_payloads()
        if not payloads:
            if discovery_unhealthy:
                self._persist_session_locked()
            return

        resume_run_ids: list[str] = []
        for run_id, payload in payloads.items():
            try:
                run = self.ledger.get_run(run_id)
            except Exception:
                run = None
            if not isinstance(run, dict):
                continue
            run_status = str(run.get("status") or "")
            if run_status in RESTORE_ABSORBING_RUN_STATUSES:
                # Absorbing: never revived. Release any leftover claim.
                self._release_conversation_claim_if_hard_terminal(run_id)
                continue
            runtime, should_resume = self._reconstruct_session_from_evidence(
                run_id,
                payload,
            )
            if runtime is None:
                continue
            self._sessions[run_id] = runtime
            if should_resume and not discovery_unhealthy:
                resume_run_ids.append(run_id)

        focused: ControllerSessionRuntime | None = None
        if (
            isinstance(previous_focus, str)
            and previous_focus in self._sessions
            and not self._session_is_replaceable_locked(previous_focus)
        ):
            focused = self._sessions[previous_focus]
        else:
            # Focus is UI/default-route state only. A terminal/replaceable
            # focused run must not veto siblings; pick the first remaining
            # live session in snapshot order, else the first restored
            # session (so /current still has something to address).
            for run_id, runtime in self._sessions.items():
                if not self._session_is_replaceable_locked(run_id):
                    focused = runtime
                    break
            if focused is None and self._sessions:
                focused = next(iter(self._sessions.values()))
        if focused is not None:
            self._apply_focused_runtime(focused)
        else:
            self.session.active_run_id = None
            self.session.controller_state = LOCAL_CONTROLLER_STATE_IDLE
            self.session.pending_approval = None
        self._persist_session_locked()

        # Workers last, once the registry and focus are fully constructed.
        # Discovery failure keeps sessions visible but must not start work.
        if discovery_unhealthy:
            return
        for run_id in resume_run_ids:
            self._spawn_restore_worker(run_id)

    def _collect_restore_payloads(
        self,
    ) -> tuple[dict[str, dict[str, Any]], str | None, bool]:
        """Build restore candidates from ledger truth, then snapshot/claims.

        Returns (payloads, previous_focus, discovery_unhealthy).
        """

        snapshot: dict[str, Any] = {}
        reader = getattr(self.ledger, "load_local_controller_snapshot", None)
        if callable(reader):
            try:
                loaded = reader()
            except Exception:
                loaded = None
            if isinstance(loaded, dict):
                snapshot = loaded

        previous_focus = snapshot.get("active_run_id")
        payloads: dict[str, dict[str, Any]] = {}
        raw_sessions = snapshot.get("sessions")
        if isinstance(raw_sessions, dict):
            for key, value in raw_sessions.items():
                if isinstance(key, str) and key and isinstance(value, dict):
                    payloads[key] = value
        if (
            isinstance(previous_focus, str)
            and previous_focus
            and previous_focus not in payloads
        ):
            # Legacy snapshot without a sessions map.
            payloads[previous_focus] = {
                "controller_state": snapshot.get("controller_state"),
                "pending_approval": snapshot.get("pending_approval"),
            }

        discovery_unhealthy = False
        run_lister = getattr(self.ledger, "list_restore_candidate_runs", None)
        if callable(run_lister):
            try:
                listed = run_lister()
            except Exception as exc:
                discovery_unhealthy = True
                self.durability.record_critical_failure(
                    "list_restore_candidate_runs",
                    str(exc),
                )
                listed = []
            if isinstance(listed, list):
                for item in listed:
                    if not isinstance(item, dict):
                        continue
                    run_id = item.get("id") or item.get("run_id")
                    if not isinstance(run_id, str) or not run_id:
                        continue
                    if run_id not in payloads:
                        payloads[run_id] = self._restore_payload_for_run(run_id)
                    else:
                        self._fill_restore_payload_identity(run_id, payloads[run_id])

        claim_lister = getattr(
            self.ledger, "list_active_chatgpt_conversation_claims", None
        )
        if callable(claim_lister):
            try:
                claims = claim_lister()
            except Exception:
                claims = []
            if isinstance(claims, list):
                for claim in claims:
                    if not isinstance(claim, dict):
                        continue
                    run_id = claim.get("run_id")
                    if not isinstance(run_id, str) or not run_id:
                        continue
                    existing = payloads.get(run_id)
                    if existing is None:
                        payloads[run_id] = {
                            "controller_state": LOCAL_CONTROLLER_STATE_IDLE,
                            "pending_approval": None,
                            "project_title": claim.get("project_title"),
                            "chat_title": claim.get("chat_title"),
                        }
                    else:
                        if not existing.get("project_title"):
                            existing["project_title"] = claim.get("project_title")
                        if not existing.get("chat_title"):
                            existing["chat_title"] = claim.get("chat_title")
        return payloads, previous_focus if isinstance(previous_focus, str) else None, discovery_unhealthy

    def _restore_payload_for_run(self, run_id: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "controller_state": LOCAL_CONTROLLER_STATE_IDLE,
            "pending_approval": None,
        }
        self._fill_restore_payload_identity(run_id, payload)
        return payload

    def _fill_restore_payload_identity(
        self, run_id: str, payload: dict[str, Any]
    ) -> None:
        if payload.get("project_title") and payload.get("chat_title"):
            return
        try:
            lookup = get_run_destination_binding(run_id, ledger=self.ledger)
        except Exception:
            return
        binding = getattr(lookup, "binding", None)
        if binding is None:
            return
        if not payload.get("project_title"):
            payload["project_title"] = binding.project_title
        if not payload.get("chat_title"):
            payload["chat_title"] = binding.chat_title

    def _reconstruct_session_from_evidence(
        self,
        run_id: str,
        payload: dict[str, Any],
    ) -> tuple[ControllerSessionRuntime | None, bool]:
        """Rebuild one session runtime from snapshot payload plus ledger truth.

        Returns (runtime, should_resume). runtime None means the session is
        absorbing and must not be registered. should_resume True means
        durable evidence proves safe continuable work for a resume worker.
        """

        runtime = self._runtime_from_restore_payload(run_id, payload)
        snapshot_state = _string_or_none(payload.get("controller_state")) or ""

        # Stage 1 first: durable Codex invocation evidence outranks both the
        # snapshot and the planner read model.
        open_item = None
        try:
            events = self.ledger.list_events(run_id)
        except Exception:
            events = None
        if events is not None:
            open_item = latest_open_invocation(run_id, events=events)

        if open_item is not None and open_item.status == STATUS_COMPLETE:
            # Finalize idempotently from durable artifacts, then re-derive.
            try:
                reconciled = reconcile_codex_invocation(run_id, ledger=self.ledger)
                if reconciled is not None and not reconciled.persisted:
                    runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                    runtime.pending_approval = None
                    runtime.last_action_result_summary = {
                        "kind": "restore", "ok": False, "reason_code": reconciled.reason_code,
                    }
                    return runtime, False
            except Exception:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                runtime.pending_approval = None
                return runtime, False
            open_item = None

        if open_item is not None and open_item.status == STATUS_UNCERTAIN:
            # Uncertain external side effect: reconciliation-needed, never
            # replayed. reconcile_codex_invocation records the durable
            # uncertain marker idempotently.
            try:
                reconcile_codex_invocation(run_id, ledger=self.ledger)
            except Exception:
                pass
            runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            runtime.pending_approval = None
            runtime.last_action_result_summary = {
                "kind": "restore",
                "ok": False,
                "reason_code": "codex_invocation_uncertain",
                "codex_invocation_id": open_item.invocation_id,
            }
            return runtime, False

        if open_item is not None and open_item.status == STATUS_LIVE:
            # A previous process's Codex may still be running (or its pid is
            # provably dead); Stage 1 reconciliation in the resume worker
            # observes or finalizes it without ever replaying.
            runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
            runtime.pending_approval = None
            return runtime, True

        try:
            read_model = self._build_read_model(run_id)
        except Exception:
            runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            runtime.pending_approval = None
            return runtime, False

        if read_model.completed:
            # The loop itself finished. Do not resurrect it into the registry.
            self._release_conversation_claim_if_hard_terminal(
                run_id, loop_finished=True
            )
            return None, False

        if read_model.requires_human_approval:
            pending = runtime.pending_approval
            if pending is not None and self._restored_approval_is_valid(
                pending, read_model
            ):
                runtime.controller_state = LOCAL_CONTROLLER_STATE_WAITING_FOR_APPROVAL
                return runtime, False
            # A stale approval snapshot is never resurrected. A fresh one is
            # rebuilt from current durable evidence, which the decision path
            # re-validates against the planner before executing.
            runtime.pending_approval = None
            snapshot_result = create_pending_approval_snapshot(read_model)
            if snapshot_result.ok:
                runtime.pending_approval = snapshot_result.snapshot
                runtime.controller_state = LOCAL_CONTROLLER_STATE_WAITING_FOR_APPROVAL
            else:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            return runtime, False

        # Approval evidence no longer requires approval: whatever snapshot
        # approval existed is stale by definition.
        runtime.pending_approval = None

        if _restore_requires_reconciliation(read_model):
            runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            runtime.last_action_result_summary = {
                "kind": "restore",
                "ok": False,
                "reason_code": _restore_reconciliation_reason(read_model),
            }
            return runtime, False

        if _failure_is_automatically_retryable(read_model.latest_failure):
            restore_status = self._restore_retryable_run_status(
                run_id, read_model.latest_failure or {}
            )
            if restore_status is not None:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                return runtime, False
            try:
                read_model = self._build_read_model(run_id)
            except Exception:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                return runtime, False
            if _restore_requires_reconciliation(read_model):
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                return runtime, False
            if read_model.blocked or read_model.terminal or read_model.completed:
                runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
                return runtime, False
            runtime.controller_state = LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY
            runtime.last_action_result_summary = {
                "kind": "restore_auto_retry",
                "ok": True,
                "reason_code": _string_or_none(
                    (read_model.latest_failure or {}).get("reason_code")
                ),
            }
            return runtime, bool(read_model.routine_action_available)

        if (
            snapshot_state == LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY
            and read_model.latest_failure is not None
        ):
            runtime.controller_state = LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY
            return runtime, False

        if read_model.blocked or read_model.terminal:
            runtime.controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            return runtime, False

        if read_model.routine_action_available:
            runtime.controller_state = LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION
            return runtime, True

        # Created/idle with no configuration and no continuable work is not a
        # live session. Leave it out of the registry rather than resurrecting
        # every historical abandoned start.
        if not read_model.configuration_complete and snapshot_state in {
            "",
            LOCAL_CONTROLLER_STATE_IDLE,
        }:
            return None, False

        # No provably safe work to continue (for example status `created`
        # with no Codex evidence). In-flight snapshot states were already
        # mapped to blocked by _runtime_from_restore_payload; anything else
        # keeps its mapped state and waits for the operator.
        return runtime, False

    def _restored_approval_is_valid(
        self,
        pending: PendingApprovalSnapshot,
        read_model: LocalControllerReadModel,
    ) -> bool:
        """True only when the persisted approval still matches durable evidence."""

        if pending.run_id != read_model.run_id:
            return False
        if not read_model.requires_human_approval:
            return False
        if pending.planner_action != str(read_model.planner_action or ""):
            return False
        expected_ids = read_model.planner_metadata.get("event_ids")
        expected_ids = expected_ids if isinstance(expected_ids, dict) else {}
        snapshot_ids = pending.planner_metadata.get("event_ids")
        snapshot_ids = snapshot_ids if isinstance(snapshot_ids, dict) else {}
        for key, value in snapshot_ids.items():
            if _int_or_none(expected_ids.get(key)) != _int_or_none(value):
                return False
        current_prompt_sha = _string_or_none(read_model.planner_metadata.get("prompt_sha"))
        if pending.expected_prompt_sha256 != current_prompt_sha:
            return False
        prompt_text = read_model.planner_metadata.get("prompt_text")
        current_text_sha = (
            _sha256_text(prompt_text)
            if isinstance(prompt_text, str) and prompt_text
            else None
        )
        if pending.expected_prompt_text_sha256 != current_text_sha:
            return False
        return True

    def _spawn_restore_worker(self, run_id: str) -> None:
        with self._lock:
            runtime = self._sessions.get(run_id)
            if runtime is None or runtime.action_running:
                return
            worker = self._new_worker(self._restore_worker, run_id)
            self._mark_action_running_locked(
                run_id, LOCAL_CONTROLLER_RESTORE_RESUME_ACTION_KIND
            )
            runtime.current_worker = worker
            self._touch_runtime_locked(runtime)
        worker.start()

    def _restore_worker(self, run_id: str) -> None:
        """Resume one restored session from durable evidence.

        Order: durability gate -> Stage 1 Codex reconciliation (observe live,
        finalize complete, block uncertain) -> normal automatic progress,
        which re-verifies conversation ownership before any externally
        mutating action and re-enters the ChatGPT lane through the Stage 3
        queue rather than trusting stale queue state.
        """

        try:
            if not self._wait_for_durability(run_id):
                return
            try:
                read_model = self._build_read_model(run_id)
            except Exception:
                read_model = None
            if read_model is not None and _failure_is_automatically_retryable(
                read_model.latest_failure
            ):
                # Fresh capped backoff after process restart. Do not trust
                # persisted monotonic deadlines and do not require Retry.
                self._wait_for_safe_retry_backoff(run_id)
                if self._cancel_requested_for(run_id):
                    return
            try:
                events = self.ledger.list_events(run_id)
            except Exception:
                events = []
            open_item = latest_open_invocation(run_id, events=events)
            if open_item is not None:
                run_before = self.ledger.get_run(run_id)
                result = reconcile_codex_invocation(run_id, ledger=self.ledger)
                if self._cancel_requested_for(run_id):
                    return
                if result is not None and not _result_ok(result):
                    self._pause_for_action_failure(
                        run_id,
                        action_key="codex_reconcile",
                        result=result,
                        run_status_before_action=(
                            str(run_before.get("status") or "")
                            if isinstance(run_before, dict)
                            else None
                        ),
                        source=LOCAL_CONTROLLER_RESTORE_RESUME_ACTION_KIND,
                    )
                    return
            self._automatic_progress_loop(run_id, starting_burst_count=0)
        except Exception as exc:
            self._record_worker_exception(
                exc,
                run_id=run_id,
                action_key=LOCAL_CONTROLLER_RESTORE_RESUME_ACTION_KIND,
            )
        finally:
            self._clear_action_running(run_id)

    def _runtime_from_restore_payload(
        self,
        run_id: str,
        payload: dict[str, Any],
    ) -> ControllerSessionRuntime:
        controller_state = payload.get("controller_state")
        if controller_state not in {
            LOCAL_CONTROLLER_STATE_IDLE,
            LOCAL_CONTROLLER_STATE_STARTING_INITIAL_CODEX,
            LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION,
            LOCAL_CONTROLLER_STATE_WAITING_FOR_APPROVAL,
            LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY,
            LOCAL_CONTROLLER_STATE_BLOCKED,
            LOCAL_CONTROLLER_STATE_FAILED,
            LOCAL_CONTROLLER_STATE_COMPLETED,
        }:
            controller_state = LOCAL_CONTROLLER_STATE_IDLE
        pending = _pending_approval_from_snapshot(payload.get("pending_approval"))
        if controller_state in {
            LOCAL_CONTROLLER_STATE_STARTING_INITIAL_CODEX,
            LOCAL_CONTROLLER_STATE_RUNNING_ROUTINE_ACTION,
        }:
            controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
            pending = None
        if (
            controller_state == LOCAL_CONTROLLER_STATE_WAITING_FOR_APPROVAL
            and pending is None
        ):
            controller_state = LOCAL_CONTROLLER_STATE_BLOCKED
        return ControllerSessionRuntime(
            run_id=run_id,
            controller_state=str(controller_state),
            pending_approval=pending,
            repository_path=_string_or_none(payload.get("repository_path")),
            sandbox=_string_or_none(payload.get("sandbox")),
            project_title=_string_or_none(payload.get("project_title")),
            chat_title=_string_or_none(payload.get("chat_title")),
            allow_destination_navigation=payload.get("allow_destination_navigation") is True,
            navigation_forced_multi_live=payload.get("navigation_forced_multi_live") is True,
        )

    def _reconcile_open_codex_invocation(self, run_id: str) -> None:
        try:
            events = self.ledger.list_events(run_id)
        except Exception:
            return
        open_item = latest_open_invocation(run_id, events=events)
        if open_item is None:
            return
        if open_item.status == STATUS_LIVE:
            worker = threading.Thread(
                target=reconcile_codex_invocation,
                kwargs={"run_id": run_id, "ledger": self.ledger},
                daemon=True,
                name=f"codex-observe-{run_id}",
            )
            worker.start()
            return
        reconcile_codex_invocation(run_id, ledger=self.ledger)

    def _pause_for_action_failure(
        self,
        run_id: str,
        *,
        action_key: str,
        result: Any,
        run_status_before_action: str | None,
        source: str,
        retry_context: dict[str, Any] | None = None,
        supersedes_failure_event_id: int | None = None,
    ) -> dict[str, Any]:
        if self._cancel_requested_for(run_id):
            return {
                "reason_code": "operator_cancelled",
                "error_message": "Run cancelled by operator.",
                "retryable": False,
            }
        classification = _failure_retry_classification(
            action_key,
            result,
            retry_context=retry_context,
        )
        reason_code = (
            _string_or_none(getattr(result, "reason_code", None))
            or "controller_action_failed"
        )
        error_message = (
            _bounded_string(getattr(result, "error_message", None))
            or reason_code
        )
        planner_metadata = getattr(result, "planner_metadata", None)
        metadata = {
            "schema_version": LOCAL_CONTROLLER_RETRY_SCHEMA_VERSION,
            "failure_id": str(uuid.uuid4()),
            "run_id": run_id,
            "action_key": action_key,
            "source": source,
            "reason_code": reason_code,
            "error_message": error_message,
            "retry_classification": classification["classification"],
            "retryable": classification["retryable"],
            "recovery_message": classification["recovery_message"],
            "action_executed": bool(getattr(result, "action_executed", False)),
            "planner_action": _string_or_none(
                getattr(result, "planner_action", None)
            ),
            "planner_reason_code": _string_or_none(
                getattr(result, "planner_reason_code", None)
            ),
            "next_state_hint": _string_or_none(
                getattr(result, "next_state_hint", None)
            ),
            "run_status_before_action": run_status_before_action,
            "run_status_after_action": _string_or_none(
                getattr(result, "run_status", None)
            ),
            "source_event_ids": (
                planner_metadata.get("event_ids", {})
                if isinstance(planner_metadata, dict)
                and isinstance(planner_metadata.get("event_ids"), dict)
                else {}
            ),
            "supersedes_failure_event_id": supersedes_failure_event_id,
            "retry_context": _safe_preview_value(retry_context or {}),
        }
        try:
            self.ledger.add_event(
                run_id,
                LOCAL_CONTROLLER_ACTION_FAILED_EVENT_TYPE,
                LOCAL_CONTROLLER_ACTION_FAILED_MESSAGE,
                metadata,
            )
        except sqlite3.Error:
            # Durable persistence is failing (the guarded ledger has already
            # flipped the global durability block). Keep the session's
            # logical pause state in memory instead of killing the worker;
            # the failure event itself is telemetry for the retry UI and the
            # session cannot advance anyway until durability recovers.
            metadata["failure_event_persisted"] = False
        with self._lock:
            runtime = self._get_or_create_session(run_id)
            runtime.last_action_result_summary = {
                "kind": source,
                "ok": False,
                "reason_code": reason_code,
                "error_message": error_message,
                "action_key": action_key,
                "retry_classification": classification["classification"],
                "retryable": classification["retryable"],
            }
            runtime.controller_state = (
                LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY
                if classification["retryable"]
                else LOCAL_CONTROLLER_STATE_BLOCKED
            )
            self._touch_runtime_locked(runtime)
            self._persist_session_locked()
        return metadata

    def _record_failure_resolved(
        self,
        run_id: str,
        failure_event_id: int,
        action_key: str,
        result: Any,
    ) -> None:
        self.ledger.add_event(
            run_id,
            LOCAL_CONTROLLER_FAILURE_RESOLVED_EVENT_TYPE,
            LOCAL_CONTROLLER_FAILURE_RESOLVED_MESSAGE,
            {
                "schema_version": LOCAL_CONTROLLER_RETRY_SCHEMA_VERSION,
                "failure_event_id": failure_event_id,
                "action_key": action_key,
                "reason_code": _string_or_none(
                    getattr(result, "reason_code", None)
                ),
                "resolved_at": datetime.now(UTC).isoformat(),
            },
        )

    def _record_worker_exception(
        self,
        exc: Exception,
        *,
        run_id: str | None = None,
        action_key: str | None = None,
        retry_context: dict[str, Any] | None = None,
        supersedes_failure_event_id: int | None = None,
    ) -> None:
        if run_id is not None and action_key is not None:
            self._pause_for_action_failure(
                run_id,
                action_key=action_key,
                result=_controller_failure_result(
                    "controller_worker_exception",
                    f"{type(exc).__name__}: {exc}",
                ),
                run_status_before_action=(
                    str((self.ledger.get_run(run_id) or {}).get("status") or "")
                ),
                source="worker_exception",
                retry_context=retry_context,
                supersedes_failure_event_id=supersedes_failure_event_id,
            )
        with self._lock:
            if run_id is not None:
                runtime = self._get_or_create_session(run_id)
                runtime.last_exception_summary = _exception_summary(exc)
                if action_key is None:
                    runtime.controller_state = LOCAL_CONTROLLER_STATE_FAILED
                self._touch_runtime_locked(runtime)
            else:
                self.last_exception_summary = _exception_summary(exc)
                self.session.controller_state = LOCAL_CONTROLLER_STATE_FAILED
            if run_id is None or action_key is None:
                self._persist_session_locked()

    def _runtime_snapshot_locked(self, run_id: str | None = None) -> dict[str, Any]:
        target_run_id = run_id or self.session.active_run_id
        runtime = self._sessions.get(target_run_id) if target_run_id else None
        if runtime is None:
            pending = (
                self.session.pending_approval
                if target_run_id == self.session.active_run_id
                else None
            )
            return {
                "controller_state": (
                    self.session.controller_state
                    if target_run_id == self.session.active_run_id or target_run_id is None
                    else LOCAL_CONTROLLER_STATE_IDLE
                ),
                "active_run_id": target_run_id,
                "pending_approval_available": pending is not None,
                "pending_approval_kind": pending.approval_kind if pending is not None else None,
                "session_age_seconds": _session_age_seconds(self.session.created_at),
                "action_running": self.action_running if target_run_id == self.session.active_run_id else False,
                "worker_running": bool(target_run_id == self.session.active_run_id and self.current_worker and self.current_worker.is_alive()),
                "current_action_kind": (
                    self.current_action_kind
                    if target_run_id == self.session.active_run_id
                    else None
                ),
                "current_action_started_at": (
                    self.current_action_started_at
                    if target_run_id == self.session.active_run_id
                    else None
                ),
                "last_action_result_summary": (
                    self.last_action_result_summary
                    if target_run_id == self.session.active_run_id
                    else None
                ),
                "last_exception_summary": (
                    self.last_exception_summary
                    if target_run_id == self.session.active_run_id
                    else None
                ),
                "automatic_burst_count": (
                    self.automatic_burst_count
                    if target_run_id == self.session.active_run_id
                    else 0
                ),
                "automatic_burst_reason": (
                    self.automatic_burst_reason
                    if target_run_id == self.session.active_run_id
                    else None
                ),
                "cancel_requested": bool(
                    target_run_id == self.session.active_run_id
                    and self.cancel_requested.is_set()
                ),
                "ledger_durability": self.durability.status(),
            }
        pending = runtime.pending_approval
        return {
            "controller_state": runtime.controller_state,
            "active_run_id": runtime.run_id,
            "pending_approval_available": pending is not None,
            "pending_approval_kind": pending.approval_kind if pending is not None else None,
            "session_age_seconds": _session_age_seconds(self.session.created_at),
            "action_running": runtime.action_running,
            "worker_running": bool(runtime.current_worker and runtime.current_worker.is_alive()),
            "current_action_kind": runtime.current_action_kind,
            "current_action_started_at": runtime.current_action_started_at,
            "last_action_result_summary": runtime.last_action_result_summary,
            "last_exception_summary": runtime.last_exception_summary,
            "automatic_burst_count": runtime.automatic_burst_count,
            "automatic_burst_reason": runtime.automatic_burst_reason,
            "waiting_for_chatgpt": runtime.waiting_for_chatgpt,
            "chatgpt_wait_count": runtime.chatgpt_wait_count,
            "cancel_requested": runtime.cancel_requested.is_set(),
            "cancel_termination": runtime.cancel_termination,
            "ledger_durability": self.durability.status(),
        }


def validate_local_controller_start_request(
    repository_path: str,
    initial_instruction: str,
    sandbox: str | None = None,
    *,
    model: str | None = None,
    coding_agent: str | None = None,
    reasoning_effort: str | None = None,
    project_title: str | None = None,
    chat_title: str | None = None,
    allow_destination_navigation: bool = False,
) -> StartRequestValidationResult:
    navigation_enabled = allow_destination_navigation is True
    path_text = str(repository_path or "").strip()
    if not path_text:
        return StartRequestValidationResult(
            ok=False,
            reason_code="repository_path_required",
            error_message="Repository path is required.",
        )

    resolved_path = Path(path_text).expanduser().resolve(strict=False)
    if not resolved_path.exists():
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            reason_code="repository_path_not_found",
            error_message=f"Repository path does not exist: {resolved_path}",
        )
    if not resolved_path.is_dir():
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            reason_code="repository_path_not_directory",
            error_message=f"Repository path is not a directory: {resolved_path}",
        )

    instruction_text = str(initial_instruction or "").strip()
    if not instruction_text:
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            sandbox=str(sandbox).strip() if sandbox is not None else None,
            model=str(model).strip() if model is not None else None,
            reason_code="initial_instruction_required",
            error_message="Initial instruction is required.",
        )

    sandbox_was_omitted = sandbox is None
    model_was_omitted = model is None
    sandbox_text = LOCAL_CONTROLLER_DEFAULT_SANDBOX if sandbox_was_omitted else str(sandbox or "").strip()
    if sandbox_text not in LOCAL_CONTROLLER_ALLOWED_SANDBOXES:
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            initial_instruction=instruction_text,
            sandbox=sandbox_text,
            reason_code="invalid_browser_sandbox",
            error_message=(
                "Invalid browser sandbox. Allowed values: "
                f"{', '.join(LOCAL_CONTROLLER_ALLOWED_SANDBOXES)}."
            ),
        )

    coding_agent_was_omitted = coding_agent is None
    agent_text = DEFAULT_CODING_AGENT if coding_agent_was_omitted else str(coding_agent or "").strip()
    if agent_text not in SELECTABLE_CODING_AGENTS:
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            initial_instruction=instruction_text,
            sandbox=sandbox_text,
            coding_agent=agent_text,
            reason_code="invalid_coding_agent",
            error_message=f"Invalid coding agent. Allowed values: {', '.join(SELECTABLE_CODING_AGENTS)}.",
        )

    model_text = CODEX_DEFAULT_SELECTION if model_was_omitted else str(model or "").strip()
    allowed_models = allowed_model_selections(agent_text)
    if model_text not in allowed_models:
        allowed_text = ", ".join(allowed_models)
        codex = agent_text == DEFAULT_CODING_AGENT
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            initial_instruction=instruction_text,
            sandbox=sandbox_text,
            model=model_text,
            coding_agent=agent_text,
            reason_code="invalid_codex_model" if codex else f"invalid_{agent_text}_model",
            error_message=f"Invalid {coding_agent_label(agent_text)} model. Allowed values: {allowed_text}.",
        )

    effort_was_omitted = reasoning_effort is None
    effort_text = CODEX_DEFAULT_SELECTION if effort_was_omitted else str(reasoning_effort or "").strip()
    allowed_efforts = allowed_reasoning_effort_selections(agent_text)
    effort_error = None
    if effort_text not in allowed_efforts:
        effort_error = (
            f"Invalid reasoning effort for {coding_agent_label(agent_text)}. "
            f"Allowed values: {', '.join(allowed_efforts)}."
        )
    elif not model_effort_compatible(agent_text, model_text, effort_text):
        effort_error = f"Model {model_text} does not support reasoning effort {effort_text}."
    if effort_error is not None:
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            initial_instruction=instruction_text,
            sandbox=sandbox_text,
            model=model_text,
            coding_agent=agent_text,
            reasoning_effort=effort_text,
            reason_code="invalid_reasoning_effort",
            error_message=effort_error,
        )

    destination_result = _validate_destination_titles(project_title, chat_title)
    if not destination_result.ok:
        return StartRequestValidationResult(
            ok=False,
            repository_path=str(resolved_path),
            initial_instruction=instruction_text,
            sandbox=sandbox_text,
            model=model_text,
            reason_code=destination_result.reason_code,
            error_message=destination_result.error_message,
        )

    return StartRequestValidationResult(
        ok=True,
        repository_path=str(resolved_path),
        initial_instruction=instruction_text,
        sandbox=sandbox_text,
        model=model_text,
        coding_agent=agent_text,
        reasoning_effort=effort_text,
        profile_source=(
            "system_default"
            if sandbox_was_omitted and model_was_omitted and coding_agent_was_omitted and effort_was_omitted
            else "explicit_user_selection"
        ),
        project_title=destination_result.project_title,
        chat_title=destination_result.chat_title,
        allow_destination_navigation=navigation_enabled,
    )


def _validate_destination_titles(
    project_title: str | None,
    chat_title: str | None,
) -> StartRequestValidationResult:
    if project_title is None or chat_title is None:
        return StartRequestValidationResult(
            ok=False,
            reason_code="destination_required",
            error_message="ChatGPT Project title and ChatGPT chat title are required.",
        )
    try:
        binding = RunDestinationBinding(project_title, chat_title)
    except (TypeError, ValueError) as exc:
        return StartRequestValidationResult(
            ok=False,
            reason_code="invalid_destination",
            error_message=str(exc),
        )
    return StartRequestValidationResult(
        ok=True,
        project_title=binding.project_title,
        chat_title=binding.chat_title,
    )


@dataclass(frozen=True)
class _ConversationClaimOutcome:
    ok: bool
    reason_code: str | None = None
    error_message: str | None = None


def _claim_run_conversation(
    ledger: Any,
    run_id: str,
    project_title: str,
    chat_title: str,
    *,
    controller_instance_id: str | None,
) -> _ConversationClaimOutcome:
    """Take the durable per-ledger conversation claim for a new run.

    Ledgers without the claim primitive (for example test fakes) skip the
    durable claim; the in-process live-conversation check still applies.
    """

    claim_fn = getattr(ledger, "claim_chatgpt_conversation", None)
    if not callable(claim_fn):
        return _ConversationClaimOutcome(ok=True)
    result = claim_fn(
        run_id,
        project_title,
        chat_title,
        controller_instance_id=controller_instance_id,
    )
    status = getattr(result, "status", None)
    if status in {
        default_ledger.AtomicConversationClaimStatus.CLAIMED,
        default_ledger.AtomicConversationClaimStatus.IDEMPOTENT,
    }:
        return _ConversationClaimOutcome(ok=True)
    if status == default_ledger.AtomicConversationClaimStatus.DUPLICATE:
        return _ConversationClaimOutcome(
            ok=False,
            reason_code="duplicate_chatgpt_conversation",
            error_message=(
                getattr(result, "error_message", None)
                or "A live session already uses this ChatGPT project and chat."
            ),
        )
    return _ConversationClaimOutcome(
        ok=False,
        reason_code=getattr(result, "reason_code", None) or "conversation_claim_failed",
        error_message=(
            getattr(result, "error_message", None)
            or "The ChatGPT conversation claim could not be recorded."
        ),
    )


def _release_run_conversation_claim(
    ledger: Any,
    run_id: str,
    *,
    reason: str | None = None,
) -> None:
    release_fn = getattr(ledger, "release_chatgpt_conversation_claim", None)
    if callable(release_fn):
        release_fn(run_id, reason=reason)


def start_local_controller_run(
    session: LocalControllerSession,
    start_request: StartRequestValidationResult,
    *,
    ledger: Any = default_ledger,
    create_run: Callable[..., Any] = create_run_service,
    controller_instance_id: str | None = None,
) -> LocalControllerRunStartResult:
    if not start_request.ok:
        return LocalControllerRunStartResult(
            ok=False,
            repository_path=start_request.repository_path,
            sandbox=start_request.sandbox,
            initial_instruction=start_request.initial_instruction,
            reason_code=start_request.reason_code,
            error_message=start_request.error_message,
        )
    if (
        start_request.repository_path is None
        or start_request.initial_instruction is None
        or start_request.sandbox is None
        or start_request.project_title is None
        or start_request.chat_title is None
    ):
        raise ValueError("validated start request is missing required fields")
    if start_request.sandbox not in LOCAL_CONTROLLER_ALLOWED_SANDBOXES:
        return LocalControllerRunStartResult(
            ok=False,
            repository_path=start_request.repository_path,
            sandbox=start_request.sandbox,
            initial_instruction=start_request.initial_instruction,
            reason_code="invalid_browser_sandbox",
            error_message=(
                "Invalid browser sandbox. Allowed values: "
                f"{', '.join(LOCAL_CONTROLLER_ALLOWED_SANDBOXES)}."
            ),
        )

    model = start_request.model or CODEX_DEFAULT_SELECTION
    profile_source = start_request.profile_source or "explicit_user_selection"
    create_result = create_run(start_request.initial_instruction, ledger=ledger)
    if not getattr(create_result, "ok", False):
        return LocalControllerRunStartResult(
            ok=False,
            repository_path=start_request.repository_path,
            sandbox=start_request.sandbox,
            initial_instruction=start_request.initial_instruction,
            reason_code=getattr(create_result, "reason_code", None) or "run_create_failed",
            error_message=getattr(create_result, "error_message", None),
        )

    run_id = getattr(create_result, "run_id", None)
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("create_run returned no run_id")

    # Durable same-chat uniqueness: exactly one of two racing starts for the
    # same (project_title, chat_title) wins this atomic ledger claim. The
    # loser never binds, never registers a runtime, and never starts Codex.
    claim_outcome = _claim_run_conversation(
        ledger,
        run_id,
        start_request.project_title,
        start_request.chat_title,
        controller_instance_id=controller_instance_id,
    )
    if not claim_outcome.ok:
        reason_code = claim_outcome.reason_code or "conversation_claim_failed"
        error_message = (
            claim_outcome.error_message
            or "The ChatGPT conversation claim could not be recorded."
        )
        _record_local_controller_start_failure(
            ledger,
            run_id,
            reason_code,
            error_message,
        )
        return LocalControllerRunStartResult(
            ok=False,
            run_id=run_id,
            repository_path=start_request.repository_path,
            sandbox=start_request.sandbox,
            initial_instruction=start_request.initial_instruction,
            reason_code=reason_code,
            error_message=error_message,
        )

    try:
        profile = RunExecutionProfile(
            sandbox=start_request.sandbox,
            model=model,
            reasoning_effort=start_request.reasoning_effort or CODEX_DEFAULT_SELECTION,
            approval_policy=(
                "never"
                if start_request.sandbox == "danger-full-access"
                else CODEX_DEFAULT_SELECTION
            ),
            profile_source=profile_source,
            coding_agent=start_request.coding_agent or DEFAULT_CODING_AGENT,
        )
    except (TypeError, ValueError) as exc:
        _release_run_conversation_claim(ledger, run_id, reason="run_start_failed")
        _record_local_controller_start_failure(
            ledger,
            run_id,
            "invalid_execution_profile",
            str(exc),
        )
        return LocalControllerRunStartResult(
            ok=False,
            run_id=run_id,
            repository_path=start_request.repository_path,
            sandbox=start_request.sandbox,
            initial_instruction=start_request.initial_instruction,
            reason_code="invalid_execution_profile",
            error_message=str(exc),
        )

    profile_result = select_run_execution_profile(run_id, profile, ledger=ledger)
    if not profile_result.ok:
        reason_code = profile_result.reason_code or "execution_profile_selection_failed"
        error_message = profile_result.error_message or "Failed to select run execution profile."
        _release_run_conversation_claim(ledger, run_id, reason="run_start_failed")
        _record_local_controller_start_failure(
            ledger,
            run_id,
            reason_code,
            error_message,
        )
        return LocalControllerRunStartResult(
            ok=False,
            run_id=run_id,
            repository_path=start_request.repository_path,
            sandbox=start_request.sandbox,
            initial_instruction=start_request.initial_instruction,
            reason_code=reason_code,
            error_message=error_message,
        )

    destination_result = bind_run_destination(
        run_id,
        start_request.project_title,
        start_request.chat_title,
        ledger=ledger,
    )
    if not destination_result.ok:
        reason_code = destination_result.reason_code or "destination_binding_failed"
        error_message = (
            destination_result.error_message
            or "Failed to bind run destination."
        )
        _release_run_conversation_claim(ledger, run_id, reason="run_start_failed")
        _record_local_controller_start_failure(
            ledger,
            run_id,
            reason_code,
            error_message,
        )
        return LocalControllerRunStartResult(
            ok=False,
            run_id=run_id,
            repository_path=start_request.repository_path,
            sandbox=start_request.sandbox,
            initial_instruction=start_request.initial_instruction,
            reason_code=reason_code,
            error_message=error_message,
        )

    metadata = {
        "metadata_version": LOCAL_CONTROLLER_METADATA_VERSION,
        "repository_path": start_request.repository_path,
        "sandbox": start_request.sandbox,
        "model": model,
        "source": LOCAL_CONTROLLER_SOURCE,
        "controller_mode": LOCAL_CONTROLLER_MODE,
        "browser_safe_sandbox": start_request.sandbox != "danger-full-access",
        "autonomous_full_access": start_request.sandbox == "danger-full-access",
        "allow_destination_navigation": bool(start_request.allow_destination_navigation),
    }
    ledger.add_event(
        run_id,
        LOCAL_CONTROLLER_RUN_STARTED_EVENT_TYPE,
        LOCAL_CONTROLLER_RUN_STARTED_MESSAGE,
        metadata,
    )

    session.active_run_id = run_id
    session.controller_state = LOCAL_CONTROLLER_INITIAL_STATE
    session.pending_approval = None

    return LocalControllerRunStartResult(
        ok=True,
        run_id=run_id,
        repository_path=start_request.repository_path,
        sandbox=start_request.sandbox,
        initial_instruction=start_request.initial_instruction,
        event_type=LOCAL_CONTROLLER_RUN_STARTED_EVENT_TYPE,
        message=LOCAL_CONTROLLER_RUN_STARTED_MESSAGE,
        metadata=metadata,
    )


def _record_local_controller_start_failure(
    ledger: Any,
    run_id: str,
    reason_code: str,
    error_message: str,
) -> None:
    ledger.add_event(
        run_id,
        LOCAL_CONTROLLER_RUN_START_FAILED_EVENT_TYPE,
        LOCAL_CONTROLLER_RUN_START_FAILED_MESSAGE,
        {
            "metadata_version": LOCAL_CONTROLLER_METADATA_VERSION,
            "reason_code": reason_code,
            "error_message": error_message,
            "source": LOCAL_CONTROLLER_SOURCE,
            "controller_mode": LOCAL_CONTROLLER_MODE,
        },
    )


def build_local_controller_read_model(
    run_id: str,
    *,
    ledger: Any = default_ledger,
    session: LocalControllerSession | None = None,
    planner: Callable[..., SupervisePlan] = detect_next_supervise_action,
    force_human_approval: bool = False,
) -> LocalControllerReadModel:
    run = ledger.get_run(run_id)
    events = ledger.list_events(run_id) if run is not None else []
    latest_event_id = _latest_event_id(events)
    repository_path, sandbox, configuration_reason = _recover_run_configuration(events)
    execution_profile = _execution_profile_summary(run_id, ledger=ledger) if run is not None else None
    destination_binding = _destination_binding_summary(run_id, ledger=ledger) if run is not None else None
    allow_destination_navigation = _recover_navigation_setting(events)
    latest_handoff_phase = _latest_handoff_phase(events)
    latest_failure = _latest_unresolved_action_failure(events)
    configuration_complete = configuration_reason is None

    plan = None
    if run is not None and configuration_complete:
        plan = planner(run, events, repository_path, sandbox=sandbox)

    planner_metadata = _plan_metadata(plan)
    planner_action = planner_metadata.get("action") if plan is not None else None
    planner_reason = planner_metadata.get("reason") if plan is not None else None
    routine_available, requires_approval, approval_kind = _planner_action_availability(
        plan,
        events,
        force_human_approval=force_human_approval,
    )
    terminal, blocked, completed = _terminal_flags(run, plan, configuration_complete)
    stage = _current_stage(
        run,
        plan,
        configuration_complete=configuration_complete,
        configuration_reason=configuration_reason,
        requires_approval=requires_approval,
        routine_available=routine_available,
        completed=completed,
        blocked=blocked,
    )
    error_message = _actionable_error_message(
        run,
        plan,
        configuration_reason=configuration_reason,
        requires_approval=requires_approval,
        latest_failure=latest_failure,
    )

    return LocalControllerReadModel(
        run_id=run_id,
        run_status=str(run.get("status")) if isinstance(run, dict) else None,
        initial_instruction=str(run.get("user_instruction")) if isinstance(run, dict) else None,
        repository_path=repository_path,
        sandbox=sandbox,
        execution_profile=execution_profile,
        destination_binding=destination_binding,
        allow_destination_navigation=allow_destination_navigation,
        latest_handoff_phase=latest_handoff_phase,
        latest_event_id=latest_event_id,
        planner_action=planner_action,
        planner_reason_code=planner_reason,
        planner_metadata=planner_metadata,
        current_stage=stage,
        routine_action_available=routine_available,
        requires_human_approval=requires_approval,
        approval_kind=approval_kind,
        terminal=terminal,
        blocked=blocked,
        completed=completed,
        actionable_error_message=error_message,
        latest_codex_result=_latest_codex_result(events),
        latest_chatgpt_submission=_latest_chatgpt_submission(events),
        latest_chatgpt_capture=_latest_chatgpt_capture(events),
        latest_prompt_extraction=_latest_prompt_extraction(events),
        latest_governance=_latest_governance(events),
        event_timeline=_event_timeline(events),
        controller_runtime=_controller_runtime(session),
        configuration_complete=configuration_complete,
        latest_failure=latest_failure,
        codex_session=codex_session_details(run_id, events),
    )


def create_pending_approval_snapshot(
    read_model: LocalControllerReadModel,
) -> PendingApprovalSnapshotResult:
    if not read_model.requires_human_approval:
        return PendingApprovalSnapshotResult(
            ok=False,
            reason_code="approval_not_required",
            error_message="No approval is required for the current read model.",
        )
    if read_model.planner_action == str(SuperviseAction.ASK_SEND_TO_GPT):
        approval_kind = "send_to_gpt"
    elif read_model.planner_action == str(SuperviseAction.ASK_RUN_PROMPT):
        approval_kind = "run_prompt"
    else:
        return PendingApprovalSnapshotResult(
            ok=False,
            reason_code="unsupported_approval_action",
            error_message="The current planner action does not support approval.",
        )

    event_ids = read_model.planner_metadata.get("event_ids")
    event_ids = event_ids if isinstance(event_ids, dict) else {}
    prompt_text = read_model.planner_metadata.get("prompt_text")
    prompt_text_sha = _sha256_text(prompt_text) if isinstance(prompt_text, str) and prompt_text else None
    extraction_event_id = _int_or_none(event_ids.get("next_codex_prompt_extracted"))

    snapshot = PendingApprovalSnapshot(
        run_id=read_model.run_id,
        approval_kind=approval_kind,
        planner_action=str(read_model.planner_action),
        planner_reason_code=str(read_model.planner_reason_code or ""),
        planner_metadata=dict(read_model.planner_metadata),
        latest_event_id=read_model.latest_event_id,
        expected_extraction_event_id=extraction_event_id,
        expected_prompt_sha256=_string_or_none(read_model.planner_metadata.get("prompt_sha")),
        expected_prompt_text_sha256=prompt_text_sha,
        expected_extraction_method=_string_or_none(read_model.planner_metadata.get("extraction_method")),
        created_at=datetime.now(UTC).isoformat(),
    )
    return PendingApprovalSnapshotResult(ok=True, snapshot=snapshot)


def _pending_approval_from_snapshot(value: object) -> PendingApprovalSnapshot | None:
    if not isinstance(value, dict):
        return None
    try:
        planner_metadata = value.get("planner_metadata")
        if not isinstance(planner_metadata, dict):
            return None
        return PendingApprovalSnapshot(
            run_id=str(value["run_id"]),
            approval_kind=str(value["approval_kind"]),
            planner_action=str(value["planner_action"]),
            planner_reason_code=str(value["planner_reason_code"]),
            planner_metadata=dict(planner_metadata),
            latest_event_id=int(value["latest_event_id"]),
            expected_extraction_event_id=_int_or_none(
                value.get("expected_extraction_event_id")
            ),
            expected_prompt_sha256=_string_or_none(
                value.get("expected_prompt_sha256")
            ),
            expected_prompt_text_sha256=_string_or_none(
                value.get("expected_prompt_text_sha256")
            ),
            expected_extraction_method=_string_or_none(
                value.get("expected_extraction_method")
            ),
            created_at=str(value["created_at"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _recover_run_configuration(events: list[dict]) -> tuple[str | None, str | None, str | None]:
    controller_event = _latest_valid_controller_started_event(events)
    if controller_event is not None:
        metadata = _event_metadata(controller_event)
        return str(metadata["repository_path"]), str(metadata["sandbox"]), None

    fallback = _latest_valid_repo_sandbox_event(events)
    if fallback is not None:
        return fallback

    return None, None, "run_configuration_missing"


def _execution_profile_summary(run_id: str, *, ledger: Any) -> dict[str, Any]:
    lookup = get_run_execution_profile(run_id, ledger=ledger)
    if lookup.status == ExecutionProfileLookupStatus.PRESENT and lookup.profile is not None:
        return _profile_summary(
            "present",
            lookup.profile,
            event_ids=lookup.event_ids,
        )
    if (
        lookup.status == ExecutionProfileLookupStatus.MISSING
        and lookup.legacy_compatibility_profile is not None
    ):
        return _profile_summary(
            "legacy_compatibility",
            lookup.legacy_compatibility_profile,
            event_ids=lookup.event_ids,
        )
    return {
        "status": "invalid",
        "reason_code": lookup.reason_code or "execution_profile_invalid",
        "error_message": lookup.error_message or "Run execution profile is invalid.",
        "event_ids": list(lookup.event_ids),
    }


def _destination_binding_summary(run_id: str, *, ledger: Any) -> dict[str, Any]:
    lookup = get_run_destination_binding(run_id, ledger=ledger)
    if lookup.status == DestinationBindingLookupStatus.PRESENT and lookup.binding is not None:
        return {
            "status": "present",
            "state_label": "Bound and valid",
            "project_title": lookup.binding.project_title,
            "chat_title": lookup.binding.chat_title,
            "event_ids": list(lookup.event_ids),
        }
    if lookup.status == DestinationBindingLookupStatus.MISSING:
        return {
            "status": "missing",
            "state_label": "Missing / legacy",
            "message": "No autonomous destination binding.",
            "event_ids": list(lookup.event_ids),
        }
    return {
        "status": "invalid",
        "state_label": "Invalid / contradictory",
        "reason_code": lookup.reason_code or "destination_binding_invalid",
        "error_message": lookup.error_message or "Run destination binding is invalid.",
        "event_ids": list(lookup.event_ids),
    }


def _recover_navigation_setting(events: list[dict]) -> bool:
    """Read the durable operator navigation approval flag.

    Fail-closed: navigation is only enabled when a valid controller-started
    event explicitly recorded ``allow_destination_navigation: true``. Runs that
    predate this setting (or whose start event lacks it) stay disabled.
    """

    controller_event = _latest_valid_controller_started_event(events)
    if controller_event is None:
        return False
    metadata = _event_metadata(controller_event)
    return metadata.get("allow_destination_navigation") is True


def _latest_handoff_phase(events: list[dict]) -> dict[str, Any] | None:
    event = _latest_event(events, "chatgpt_handoff_phase")
    if event is None:
        return None
    metadata = _event_metadata(event)
    navigation = metadata.get("navigation")
    return {
        "event_id": _event_id(event),
        "phase": metadata.get("handoff_phase"),
        "navigation_operator_approved": bool(metadata.get("navigation_operator_approved")),
        "navigation_outcome": navigation.get("outcome") if isinstance(navigation, dict) else None,
        "navigation_ok": navigation.get("ok") if isinstance(navigation, dict) else None,
    }


def _chatgpt_ui_lease_status(*, ledger: Any) -> dict[str, Any]:
    try:
        events = ledger.list_chatgpt_ui_lease_events()
        state = default_ledger._reconstruct_chatgpt_ui_lease_state(events)  # noqa: SLF001 - shared ledger reconstruction.
        latest_denial = _latest_chatgpt_ui_lease_denial(events)
    except Exception as exc:
        return {
            "status": "invalid",
            "active": False,
            "stale_status": "invalid",
            "release_allowed": False,
            "release_block_reason": "chatgpt_ui_lease_status_unavailable",
            "reason_code": "chatgpt_ui_lease_status_unavailable",
            "error_message": _bounded_string(str(exc)),
        }

    if state.status == default_ledger.AtomicChatGPTUILeaseStatus.MISSING:
        return {
            "status": "missing",
            "active": False,
            "stale_status": "not_active",
            "release_allowed": False,
            "release_block_reason": "chatgpt_ui_lease_not_active",
            "event_ids": list(state.event_ids),
            "latest_denial": latest_denial,
        }

    if state.status == default_ledger.AtomicChatGPTUILeaseStatus.INVALID:
        return {
            "status": "invalid",
            "active": False,
            "stale_status": "invalid",
            "release_allowed": False,
            "release_block_reason": state.reason_code or "chatgpt_ui_lease_invalid",
            "reason_code": state.reason_code,
            "error_message": state.error_message,
            "event_ids": list(state.event_ids),
            "latest_denial": latest_denial,
        }

    run_status = None
    if state.owning_run_id:
        try:
            run = ledger.get_run(state.owning_run_id)
        except Exception:
            run = None
        if isinstance(run, dict) and isinstance(run.get("status"), str):
            run_status = run["status"]

    pid_state = _owner_pid_state(state.owner_pid)
    release_allowed, block_reason = _stale_lease_release_availability(
        owner_pid_state=pid_state,
        run_status=run_status,
    )
    return {
        "status": "active",
        "active": True,
        "owning_run_id": state.owning_run_id,
        "owner_pid": state.owner_pid,
        "acquired_at": state.acquired_at,
        "active_event_id": state.active_event_id,
        "lease_token_sha256": state.lease_token,
        "owning_run_status": run_status,
        "owner_pid_state": pid_state,
        "owner_pid_alive": True if pid_state == "alive" else False if pid_state == "dead" else None,
        "stale_status": "recoverable" if release_allowed else "not_recoverable",
        "release_allowed": release_allowed,
        "release_block_reason": block_reason,
        "event_ids": list(state.event_ids),
        "latest_denial": latest_denial,
    }


def _session_codex_running(controller_state: str, runtime: dict[str, Any]) -> bool:
    if controller_state == LOCAL_CONTROLLER_STATE_STARTING_INITIAL_CODEX:
        return True
    kind = str(runtime.get("current_action_kind") or "")
    if kind in CODEX_RUNNING_ACTION_KINDS or kind.endswith("_run_prompt"):
        return True
    return False


def _session_failure_preview(failure: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(failure, dict):
        return None
    return {
        "event_id": failure.get("event_id"),
        "reason_code": failure.get("reason_code"),
        "retryable": failure.get("retryable"),
        "retry_classification": failure.get("retry_classification"),
        "error_message": failure.get("error_message") or failure.get("message"),
        "timestamp": failure.get("timestamp"),
    }


def session_operator_view(
    *,
    controller_state: str,
    runtime: dict[str, Any],
    read_model: LocalControllerReadModel | None,
    waiting_for_chatgpt: bool,
    owns_lease: bool,
    queue_is_head: bool,
    queue_status: str | None,
) -> dict[str, Any]:
    """Human-facing session status derived from backend fields.

    Waiting on the ChatGPT lane is a normal wait, never an error tone.
    """

    failure = read_model.latest_failure if read_model is not None else None
    reason_code = None
    classification = None
    retryable = False
    failure_summary = None
    if isinstance(failure, dict):
        reason_code = failure.get("reason_code")
        classification = failure.get("retry_classification")
        retryable = failure.get("retryable") is True
        failure_summary = failure.get("error_message") or failure.get("message") or reason_code

    completed = bool(getattr(read_model, "completed", False)) if read_model is not None else False
    terminal = bool(getattr(read_model, "terminal", False)) if read_model is not None else False
    requires_approval = bool(
        runtime.get("pending_approval_available")
        or (read_model is not None and read_model.requires_human_approval)
    )
    action_running = bool(runtime.get("action_running"))
    cancel_requested = bool(runtime.get("cancel_requested"))
    status = "idle"
    tone = "ok"
    needs_user_action = False

    if cancel_requested or runtime.get("automatic_burst_reason") == "operator_cancelled":
        status = "stopped"
        tone = "error"
    elif reason_code == CONVERSATION_CLAIM_CONFLICT_REASON_CODE:
        status = "conversation_claim_conflict"
        tone = "attention"
        needs_user_action = True
    elif classification == "reconcile" or (
        isinstance(reason_code, str) and reason_code in RESTORE_RECONCILE_REASON_CODES
    ):
        status = "reconciliation_needed"
        tone = "attention"
        needs_user_action = True
    elif classification == "retry_after_fix":
        status = "retry_after_fix"
        tone = "attention"
        needs_user_action = True
    elif classification == "review_required":
        status = "review_required"
        tone = "attention"
        needs_user_action = True
    elif requires_approval:
        status = "waiting_for_approval"
        tone = "attention"
        needs_user_action = True
    elif owns_lease or (queue_is_head and queue_status == "claimed" and waiting_for_chatgpt):
        status = "using_chatgpt"
        tone = "ok"
    elif waiting_for_chatgpt:
        status = "waiting_for_chatgpt"
        tone = "wait"
    elif controller_state == LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY and retryable:
        status = "retrying"
        tone = "attention"
        needs_user_action = True
    elif controller_state == LOCAL_CONTROLLER_STATE_WAITING_FOR_RETRY:
        status = "reconciliation_needed"
        tone = "attention"
        needs_user_action = True
    elif _session_codex_running(controller_state, runtime):
        status = "codex_working"
        tone = "ok"
    elif action_running:
        status = "working"
        tone = "ok"
    elif completed or controller_state == LOCAL_CONTROLLER_STATE_COMPLETED:
        status = "finished"
        tone = "ok"
    elif controller_state == LOCAL_CONTROLLER_STATE_FAILED:
        status = "failed"
        tone = "error"
    elif terminal or controller_state in LOCAL_CONTROLLER_TERMINAL_STATES:
        status = "stopped"
        tone = "error"
    elif controller_state == LOCAL_CONTROLLER_STATE_BLOCKED:
        status = "blocked"
        tone = "error"

    return {
        "operator_status": status,
        "operator_status_label": SESSION_OPERATOR_STATUS_LABELS.get(status, status),
        "operator_tone": tone,
        "needs_user_action": needs_user_action,
        "latest_reason_code": reason_code,
        "latest_failure_summary": failure_summary,
    }


def _codex_progress_payload(
    run_id: str | None,
    events: list[dict[str, Any]],
    *,
    after_sequence: int,
) -> dict[str, Any]:
    latest_sequence = max(
        [after_sequence]
        + [
            int(event["sequence"])
            for event in events
            if isinstance(event.get("sequence"), int)
        ]
    )
    return {
        "run_id": run_id,
        "after_sequence": after_sequence,
        "latest_sequence": latest_sequence,
        "events": events,
    }


def _latest_chatgpt_ui_lease_denial(events: list[dict]) -> dict[str, Any] | None:
    event = _latest_event(events, CHATGPT_UI_LEASE_ACQUIRE_DENIED_EVENT_TYPE)
    if event is None:
        return None
    metadata = _event_metadata(event)
    return {
        "event_id": _event_id(event),
        "run_id": event.get("run_id"),
        "created_at": event.get("created_at"),
        "requested_owning_run_id": metadata.get("requested_owning_run_id"),
        "request_owner_pid": metadata.get("request_owner_pid"),
        "denied_at": metadata.get("denied_at"),
        "active_owning_run_id": metadata.get("active_owning_run_id"),
        "active_owner_pid": metadata.get("active_owner_pid"),
        "active_acquired_at": metadata.get("active_acquired_at"),
    }


def _owner_pid_state(pid: int | None) -> str:
    if not isinstance(pid, int) or pid <= 0:
        return "unknown"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "alive"
    except OSError:
        return "unknown"
    return "alive"


def _stale_lease_release_availability(
    *,
    owner_pid_state: str,
    run_status: str | None,
) -> tuple[bool, str | None]:
    if owner_pid_state == "alive":
        return False, "owner_pid_alive"
    if owner_pid_state != "dead":
        return False, "owner_pid_unknown"
    if run_status is None:
        return False, "owner_run_status_unknown"
    if run_status not in STALE_LEASE_TERMINAL_RUN_STATUSES:
        return False, "owner_run_not_terminal"
    return True, None


def _lease_release_request_mismatch(
    lease: dict[str, Any],
    *,
    owning_run_id: str,
    owner_pid: int,
    acquired_at: str,
    active_event_id: int,
    expected_lease_token_sha256: str,
    expected_run_status: str | None,
) -> str | None:
    if lease.get("status") != "active" or not lease.get("active"):
        return "chatgpt_ui_lease_not_active"
    if lease.get("owning_run_id") != owning_run_id:
        return "active_chatgpt_ui_lease_mismatch"
    if lease.get("owner_pid") != owner_pid:
        return "active_chatgpt_ui_lease_mismatch"
    if lease.get("acquired_at") != acquired_at:
        return "active_chatgpt_ui_lease_mismatch"
    if lease.get("active_event_id") != active_event_id:
        return "active_chatgpt_ui_lease_mismatch"
    if lease.get("lease_token_sha256") != expected_lease_token_sha256:
        return "active_chatgpt_ui_lease_mismatch"
    current_status = lease.get("owning_run_status")
    if current_status is not None and expected_run_status is None:
        return "active_chatgpt_ui_lease_mismatch"
    if current_status != expected_run_status:
        return "active_chatgpt_ui_lease_mismatch"
    return None


def _profile_summary(
    status: str,
    profile: RunExecutionProfile,
    *,
    event_ids: tuple[int, ...],
) -> dict[str, Any]:
    return {
        "status": status,
        "coding_agent": profile.coding_agent,
        "sandbox": profile.sandbox,
        "model": profile.model,
        "reasoning_effort": profile.reasoning_effort,
        "approval_policy": profile.approval_policy,
        "profile_source": profile.profile_source,
        "event_ids": list(event_ids),
    }


def _latest_valid_controller_started_event(events: list[dict]) -> dict | None:
    for event in reversed(events):
        if event.get("event_type") != LOCAL_CONTROLLER_RUN_STARTED_EVENT_TYPE:
            continue
        metadata = _event_metadata(event)
        if metadata.get("metadata_version") != LOCAL_CONTROLLER_METADATA_VERSION:
            continue
        if metadata.get("source") != LOCAL_CONTROLLER_SOURCE:
            continue
        browser_authorized = metadata.get("browser_safe_sandbox") is True
        autonomous_full_access = (
            metadata.get("autonomous_full_access") is True
            and metadata.get("sandbox") == "danger-full-access"
        )
        if not browser_authorized and not autonomous_full_access:
            continue
        repository_path = metadata.get("repository_path")
        sandbox = metadata.get("sandbox")
        if isinstance(repository_path, str) and repository_path.strip() and sandbox in LOCAL_CONTROLLER_ALLOWED_SANDBOXES:
            return event
    return None


def _latest_valid_repo_sandbox_event(events: list[dict]) -> tuple[str, str, None] | None:
    relevant = {
        "codex_exec_started",
        "codex_exec_finished",
        "extracted_codex_prompt_selected",
        "extracted_codex_prompt_run_started",
        "extracted_codex_prompt_run_finished",
    }
    for event in reversed(events):
        if event.get("event_type") not in relevant:
            continue
        metadata = _event_metadata(event)
        repository_path = metadata.get("repo_path")
        sandbox = metadata.get("sandbox")
        if isinstance(repository_path, str) and repository_path.strip() and sandbox in LOCAL_CONTROLLER_ALLOWED_SANDBOXES:
            return repository_path, sandbox, None
    return None


def _planner_action_availability(
    plan: SupervisePlan | None,
    events: list[dict],
    *,
    force_human_approval: bool,
) -> tuple[bool, bool, str | None]:
    if plan is None:
        return False, False, None

    if plan.action == SuperviseAction.ASK_SEND_TO_GPT:
        auto_safe, _reason = send_plan_auto_safe(plan, events)
        if force_human_approval or not auto_safe:
            return False, True, "send_to_gpt"
        return True, False, None

    if plan.action == SuperviseAction.ASK_RUN_PROMPT:
        auto_safe = bool(getattr(plan, "prompt_auto_run_safe", False))
        if force_human_approval or not auto_safe:
            return False, True, "run_prompt"
        return True, False, None

    if plan.action in {SuperviseAction.CAPTURE_GPT_RESPONSE, SuperviseAction.EXTRACT_NEXT_PROMPT}:
        return True, False, None

    return False, False, None


def _terminal_flags(
    run: dict | None,
    plan: SupervisePlan | None,
    configuration_complete: bool,
) -> tuple[bool, bool, bool]:
    if not configuration_complete:
        return False, True, False
    status = str(run.get("status") or "") if isinstance(run, dict) else ""
    reason = str(getattr(plan, "reason", "") or "")
    action = getattr(plan, "action", None)

    completed = action == SuperviseAction.STOP and reason == "extracted_prompt_already_run"
    idle_waiting_initial = status == "created" and action == SuperviseAction.STOP
    terminal = status in {"failed", "rejected"} or (
        action == SuperviseAction.STOP and not idle_waiting_initial
    )
    blocked = not completed and (
        status in {"failed", "rejected", "needs_review", "waiting_for_approval"}
        or (action == SuperviseAction.STOP and not idle_waiting_initial)
    )
    return terminal, blocked, completed


def _current_stage(
    run: dict | None,
    plan: SupervisePlan | None,
    *,
    configuration_complete: bool,
    configuration_reason: str | None,
    requires_approval: bool,
    routine_available: bool,
    completed: bool,
    blocked: bool,
) -> str:
    if run is None:
        return "missing_run"
    if not configuration_complete:
        return configuration_reason or "configuration_incomplete"
    if completed:
        return "completed"
    if requires_approval:
        return "waiting_for_approval"
    status = str(run.get("status") or "")
    if status == "created":
        return "idle"
    if blocked:
        if status == "needs_review":
            return "review_required"
        return "blocked"
    if routine_available:
        return "routine_action_available"
    if plan is not None and plan.action == SuperviseAction.STOP:
        return "terminal"
    return "idle"


def _actionable_error_message(
    run: dict | None,
    plan: SupervisePlan | None,
    *,
    configuration_reason: str | None,
    requires_approval: bool,
    latest_failure: dict[str, Any] | None = None,
) -> str | None:
    if run is None:
        return "Run not found."
    if configuration_reason is not None:
        return "Local controller run metadata is missing or incomplete."
    if requires_approval:
        return "Human approval is required before this action can run."
    if latest_failure is not None:
        return str(
            latest_failure.get("error_message")
            or latest_failure.get("reason_code")
            or "The latest controller action failed."
        )
    stop_message = getattr(plan, "stop_message", "") if plan is not None else ""
    return stop_message or None


def _latest_codex_result(events: list[dict]) -> dict[str, Any] | None:
    event = _latest_event(events, "codex_exec_finished")
    if event is None:
        return None
    metadata = _event_metadata(event)
    stdout = metadata.get("stdout")
    stderr = metadata.get("stderr")
    return {
        "event_id": _event_id(event),
        "exit_code": metadata.get("exit_code"),
        "timed_out": bool(metadata.get("timed_out")),
        "found": metadata.get("found"),
        "validation_error": metadata.get("validation_error"),
        "sandbox": metadata.get("sandbox"),
        "repo_path": metadata.get("repo_path"),
        "stdout_length": len(stdout) if isinstance(stdout, str) else metadata.get("stdout_length"),
        "stderr_length": len(stderr) if isinstance(stderr, str) else metadata.get("stderr_length"),
    }


def _latest_chatgpt_submission(events: list[dict]) -> dict[str, Any] | None:
    event_types = {
        "gpt_feedback_submission_verified": "verified",
        "gpt_feedback_submission_failed": "failed",
        "gpt_feedback_submission_ambiguous": "ambiguous",
    }
    event = _latest_event_of_types(events, set(event_types))
    if event is None:
        return None
    metadata = _event_metadata(event)
    return {
        "event_id": _event_id(event),
        "state": event_types[str(event.get("event_type"))],
        "submission_marker_sha256": metadata.get("submission_marker_sha256"),
        "reason_code": metadata.get("reason_code"),
        "payload_length": metadata.get("feedback_payload_length"),
    }


def _latest_chatgpt_capture(events: list[dict]) -> dict[str, Any] | None:
    event_types = {
        "gpt_response_captured": "captured",
        "gpt_response_capture_failed": "failed",
        "gpt_response_capture_started": "started",
    }
    event = _latest_event_of_types(events, set(event_types))
    if event is None:
        return None
    metadata = _event_metadata(event)
    stability = metadata.get("stability") if isinstance(metadata.get("stability"), dict) else {}
    return {
        "event_id": _event_id(event),
        "state": event_types[str(event.get("event_type"))],
        "response_sha256": metadata.get("response_sha256"),
        "sentinel_state": metadata.get("sentinel_state"),
        "stable": stability.get("stable"),
        "reason_code": metadata.get("reason_code"),
    }


def _latest_prompt_extraction(events: list[dict]) -> dict[str, Any] | None:
    event = _latest_event(events, "next_codex_prompt_extracted")
    if event is None:
        return None
    metadata = _event_metadata(event)
    return {
        "event_id": _event_id(event),
        "prompt_sha256": metadata.get("prompt_sha256"),
        "prompt_length": metadata.get("prompt_length"),
        "method": metadata.get("extraction_method"),
        "source_capture_event_id": metadata.get("source_event_id"),
        "warnings": metadata.get("warnings") if isinstance(metadata.get("warnings"), list) else [],
    }


def _latest_governance(events: list[dict]) -> dict[str, Any] | None:
    transition_event = _latest_event(events, "run_status_transition")
    decision_event = _latest_event(events, "supervision_decision")
    post_run_event = _latest_event(events, "workspace_write_post_run_policy")
    if transition_event is None and decision_event is None and post_run_event is None:
        return None

    transition = _event_metadata(transition_event) if transition_event is not None else {}
    decision = _event_metadata(decision_event) if decision_event is not None else {}
    post_run = _event_metadata(post_run_event) if post_run_event is not None else {}
    post_run_policy = post_run.get("post_run_policy") if isinstance(post_run.get("post_run_policy"), dict) else {}
    human_review_required = bool(
        transition.get("needs_review")
        or transition.get("approval_required")
        or (post_run_policy and not post_run_policy.get("allowed", True))
    )
    return {
        "status_transition_event_id": _event_id(transition_event),
        "next_status": transition.get("next_status"),
        "status_transition_reason": transition.get("reason"),
        "supervision_decision_event_id": _event_id(decision_event),
        "supervision_decision": decision.get("decision"),
        "human_review_required": human_review_required,
        "workspace_write_post_run_reason": post_run_policy.get("reason_code"),
        "workspace_write_post_run_allowed": post_run_policy.get("allowed"),
    }


def _event_timeline(events: list[dict]) -> list[LocalControllerEventTimelineRow]:
    rows = []
    for event in events:
        metadata = _event_metadata(event)
        rows.append(
            LocalControllerEventTimelineRow(
                event_id=_event_id(event),
                timestamp=str(event.get("created_at") or ""),
                event_type=str(event.get("event_type") or ""),
                message=str(event.get("message") or ""),
                metadata_preview=_metadata_preview(metadata),
                full_metadata_available=bool(metadata),
            )
        )
    return rows


def _metadata_preview(metadata: dict[str, Any]) -> dict[str, Any]:
    if not metadata:
        return {}
    preview = _safe_preview_value(metadata)
    if isinstance(preview, dict):
        encoded = json.dumps(preview, sort_keys=True, default=str)
        if len(encoded) <= EVENT_METADATA_PREVIEW_LIMIT:
            return preview
        return {
            key: preview[key]
            for key in preview
            if key
            in {
                "reason_code",
                "exit_code",
                "timed_out",
                "found",
                "validation_error",
                "sandbox",
                "repo_path",
                "repository_path",
                "status",
                "next_status",
                "previous_status",
                "prompt_sha256",
                "source_event_id",
                "matched_submission_event_id",
                "event_ids",
                "decision",
                "approval_required",
                "needs_review",
            }
        }
    return {}


def _safe_preview_value(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text in {"lease_token", "raw_lease_token", "token"}:
                continue
            if key_text in {"stdout", "stderr", "response_text", "prompt_text", "feedback_message", "message"}:
                if isinstance(item, str):
                    result[f"{key_text}_length"] = len(item)
                continue
            result[key_text] = _safe_preview_value(item)
        return result
    if isinstance(value, list):
        return [_safe_preview_value(item) for item in value[:10]]
    if isinstance(value, tuple):
        return [_safe_preview_value(item) for item in value[:10]]
    if isinstance(value, str) and len(value) > TEXT_METADATA_PREVIEW_LIMIT:
        return {
            "preview": value[:TEXT_METADATA_PREVIEW_LIMIT],
            "length": len(value),
            "truncated": True,
        }
    return value


def _controller_runtime(session: LocalControllerSession | None) -> dict[str, Any]:
    if session is None:
        return {
            "controller_state": None,
            "active_run_id": None,
            "pending_approval_available": False,
            "session_age_seconds": None,
        }
    return {
        "controller_state": session.controller_state,
        "active_run_id": session.active_run_id,
        "pending_approval_available": session.pending_approval is not None,
        "session_age_seconds": _session_age_seconds(session.created_at),
    }


def _session_age_seconds(created_at: str) -> float | None:
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return None
    return max(0.0, (datetime.now(UTC) - created).total_seconds())


def _plan_metadata(plan: SupervisePlan | None) -> dict[str, Any]:
    if plan is None:
        return {}
    metadata = asdict(plan)
    metadata["action"] = str(plan.action)
    metadata["warnings"] = list(plan.warnings)
    return metadata


def _event_metadata(event: dict | None) -> dict[str, Any]:
    if event is None:
        return {}
    metadata = event.get("metadata")
    if isinstance(metadata, dict):
        return metadata
    metadata_json = event.get("metadata_json")
    if not metadata_json:
        return {}
    try:
        decoded = json.loads(metadata_json)
    except json.JSONDecodeError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _latest_event(events: list[dict], event_type: str) -> dict | None:
    for event in reversed(events):
        if event.get("event_type") == event_type:
            return event
    return None


def _latest_event_of_types(events: list[dict], event_types: set[str]) -> dict | None:
    for event in reversed(events):
        if event.get("event_type") in event_types:
            return event
    return None


def _latest_event_id(events: list[dict]) -> int:
    latest = -1
    for event in events:
        latest = max(latest, _event_id(event))
    return latest


def _event_id(event: dict | None) -> int:
    if event is None:
        return -1
    return _int_or_none(event.get("id")) if _int_or_none(event.get("id")) is not None else -1


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _string_or_none(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _result_ok(result: Any) -> bool:
    ok = getattr(result, "ok", None)
    if ok is not None:
        return bool(ok)
    if isinstance(result, bool):
        return result
    if isinstance(result, int):
        return result == 0
    return bool(result)


def _controller_failure_result(
    reason_code: str,
    error_message: str,
    *,
    retryable: bool | None = None,
) -> _ControllerFailureResult:
    return _ControllerFailureResult(
        ok=False,
        reason_code=reason_code,
        error_message=error_message,
        retryable_override=retryable,
    )


def _planner_event_ids(read_model: LocalControllerReadModel) -> dict[str, int]:
    raw = read_model.planner_metadata.get("event_ids")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int] = {}
    for key, value in raw.items():
        try:
            result[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return result


def _failure_is_automatically_retryable(failure: dict[str, Any] | None) -> bool:
    """True when retrying cannot duplicate an external side effect."""

    if not isinstance(failure, dict) or not failure:
        return False
    reason = str(failure.get("reason_code") or "")
    classification = str(failure.get("retry_classification") or "")
    if reason in RESTORE_RECONCILE_REASON_CODES:
        return False
    if classification in {"reconcile", "review_required", "retry_after_fix"}:
        return False
    if failure.get("action_executed") is True:
        return False
    if reason in CHATGPT_WAIT_REASON_CODES:
        return True
    return failure.get("retryable") is True


def _restore_requires_reconciliation(read_model: LocalControllerReadModel) -> bool:
    failure = read_model.latest_failure
    if isinstance(failure, dict) and failure:
        reason = str(failure.get("reason_code") or "")
        classification = str(failure.get("retry_classification") or "")
        if reason in RESTORE_RECONCILE_REASON_CODES:
            return True
        if classification in {"reconcile", "review_required"}:
            return True
    submission = read_model.latest_chatgpt_submission
    if isinstance(submission, dict) and str(submission.get("status") or "") in {
        "ambiguous",
        "uncertain",
    }:
        return True
    return False


def _restore_reconciliation_reason(read_model: LocalControllerReadModel) -> str:
    failure = read_model.latest_failure
    if isinstance(failure, dict):
        reason = _string_or_none(failure.get("reason_code"))
        if reason:
            return reason
    submission = read_model.latest_chatgpt_submission
    if isinstance(submission, dict) and str(submission.get("status") or "") in {
        "ambiguous",
        "uncertain",
    }:
        return "chatgpt_submission_ambiguous"
    return "restore_reconciliation_needed"


def _failure_retry_classification(
    action_key: str,
    result: Any,
    *,
    retry_context: dict[str, Any] | None,
) -> dict[str, Any]:
    override = getattr(result, "retryable_override", None)
    reason_code = str(getattr(result, "reason_code", "") or "")
    event_type = str(
        getattr(getattr(result, "action_result", None), "event_type", "")
        or getattr(result, "event_type", "")
        or ""
    )
    ambiguous_reasons = {
        "chatgpt_submission_ambiguous",
        "chatgpt_submission_not_verified",
        "extracted_prompt_run_incomplete",
        "extracted_codex_prompt_run_failed",
        "retry_planner_action_changed",
        "codex_invocation_uncertain",
    }
    deterministic_reasons = {
        COMPLETED_WITHOUT_PROMPT_REASON_CODE,
        "gpt_feedback_not_submittable",
        "gpt_feedback_generation_failed",
        "captured_response_integrity_failed",
        "invalid_extracted_prompt",
        "selected_prompt_sha_validation_failed",
        "extracted_prompt_changed_after_approval",
    }
    safe_actions = {
        str(SuperviseAction.ASK_SEND_TO_GPT),
        str(SuperviseAction.CAPTURE_GPT_RESPONSE),
        str(SuperviseAction.EXTRACT_NEXT_PROMPT),
    }

    if override is not None:
        retryable = bool(override)
    elif (
        reason_code in ambiguous_reasons
        or event_type == "gpt_feedback_submission_ambiguous"
    ):
        return {
            "classification": "reconcile",
            "retryable": False,
            "recovery_message": (
                "This action may already have produced an external effect. "
                "Inspect and reconcile it before retrying."
            ),
        }
    elif reason_code in deterministic_reasons or event_type == "gpt_feedback_generation_failed":
        return {
            "classification": "retry_after_fix",
            "retryable": True,
            "recovery_message": (
                "Correct the reported blocker, then retry the same action."
            ),
        }
    elif action_key == "initial_codex":
        sandbox = str((retry_context or {}).get("sandbox") or "")
        retryable = sandbox == "read-only"
    elif action_key == str(SuperviseAction.ASK_RUN_PROMPT):
        retryable = not bool(getattr(result, "action_executed", False))
    else:
        retryable = action_key in safe_actions

    if retryable:
        return {
            "classification": "retryable",
            "retryable": True,
            "recovery_message": (
                "Remove the reported blocker, then retry this exact action."
            ),
        }
    return {
        "classification": "review_required",
        "retryable": False,
        "recovery_message": (
            "Retry is disabled because this action may have changed external "
            "state or the repository. Review and reconcile it first."
        ),
    }


def _latest_unresolved_action_failure(
    events: list[dict[str, Any]],
) -> dict[str, Any] | None:
    resolved_ids: set[int] = set()
    for event in events:
        if event.get("event_type") == LOCAL_CONTROLLER_ACTION_FAILED_EVENT_TYPE:
            metadata = _event_metadata(event)
            try:
                resolved_ids.add(int(metadata.get("supersedes_failure_event_id")))
            except (TypeError, ValueError):
                pass
            continue
        if event.get("event_type") != LOCAL_CONTROLLER_FAILURE_RESOLVED_EVENT_TYPE:
            continue
        metadata = _event_metadata(event)
        try:
            resolved_ids.add(int(metadata.get("failure_event_id")))
        except (TypeError, ValueError):
            continue

    for event in reversed(events):
        if event.get("event_type") != LOCAL_CONTROLLER_ACTION_FAILED_EVENT_TYPE:
            continue
        event_id = _event_id(event)
        if event_id in resolved_ids:
            continue
        metadata = _event_metadata(event)
        return {
            "event_id": event_id,
            "timestamp": event.get("created_at"),
            "message": event.get("message"),
            "action_key": metadata.get("action_key"),
            "source": metadata.get("source"),
            "reason_code": metadata.get("reason_code"),
            "error_message": metadata.get("error_message"),
            "retry_classification": metadata.get("retry_classification"),
            "retryable": metadata.get("retryable") is True,
            "recovery_message": metadata.get("recovery_message"),
            "action_executed": metadata.get("action_executed") is True,
            "planner_action": metadata.get("planner_action"),
            "planner_reason_code": metadata.get("planner_reason_code"),
            "run_status_before_action": metadata.get("run_status_before_action"),
            "run_status_after_action": metadata.get("run_status_after_action"),
            "source_event_ids": (
                metadata.get("source_event_ids")
                if isinstance(metadata.get("source_event_ids"), dict)
                else {}
            ),
        }
    return None


def _action_result_summary(result: Any, kind: str) -> dict[str, Any]:
    summary = {
        "kind": kind,
        "ok": _result_ok(result),
        "reason_code": _string_or_none(getattr(result, "reason_code", None)),
        "error_message": _bounded_string(getattr(result, "error_message", None)),
    }
    for name in (
        "planner_action",
        "planner_reason_code",
        "next_state_hint",
        "approval_kind",
        "run_status",
    ):
        value = getattr(result, name, None)
        if value is not None:
            summary[name] = value
    for name in ("action_executed", "terminal", "completed", "blocked", "requires_human_approval"):
        value = getattr(result, name, None)
        if isinstance(value, bool):
            summary[name] = value
    return {key: value for key, value in summary.items() if value is not None}


def _exception_summary(exc: Exception) -> dict[str, str]:
    return {
        "type": type(exc).__name__,
        "message": _bounded_string(str(exc)) or "",
    }


def _bounded_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    if len(text) <= EXCEPTION_MESSAGE_PREVIEW_LIMIT:
        return text
    return text[:EXCEPTION_MESSAGE_PREVIEW_LIMIT]
