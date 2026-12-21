"""ChatGPT web handoff in the selected Safari tab, using its public page DOM."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable

from agent.chatgpt_ax_capture import (
    COMPLETED_WITHOUT_PROMPT_REASON_CODE,
    OPERATOR_CANCELLED_REASON_CODE,
    SENTINEL_STATE_COMPLETE_STABLE,
    SENTINEL_STATE_MALFORMED_STABLE,
)
from agent.chatgpt_destination_gate import ChatGPTDestinationSnapshot, DestinationEvidenceCandidate
from agent.new_chatgpt_capture import DEFAULT_ANCHOR_MISSING_POLLS
from agent.new_chatgpt_loop import (
    DEFAULT_CAPTURE_POLL_INTERVAL_SECONDS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_SEND_ENABLE_TIMEOUT_SECONDS,
)
from agent.new_chatgpt_navigation import DEFAULT_CONFIRM_TIMEOUT_SECONDS
from agent.new_chatgpt_submit import READBACK_POLL_SECONDS, READBACK_TIMEOUT_SECONDS, _value_matches
from agent.prompt_extraction import BEGIN_SENTINEL, END_SENTINEL, extract_next_codex_prompt_from_text

BUNDLE_ID = "com.apple.Safari"
SOURCE = "safari_chatgpt_dom"
SEND_PATH = "safari:send"

# AppleScript addresses just the current browser tab, then pins its window and
# tab index for subsequent commands. The page also checks its own origin and URL
# before any action. No clipboard, injected network requests or private APIs.
_SCRIPT = """
on run argv
    set js to read (POSIX file (item 1 of argv)) as «class utf8»
    set wantedWindow to item 2 of argv
    set wantedTab to item 3 of argv
    if application "Safari" is not running then error "Safari is not running."
    tell application "Safari"
        if (count of windows) is 0 then error "No Safari window."
        if wantedWindow is "" then
            set w to front window
        else
            set w to window id (wantedWindow as integer)
        end if
        if wantedTab is "" then
            set t to current tab of w
        else
            set t to tab (wantedTab as integer) of w
        end if
        if URL of t does not start with "https://chatgpt.com/" then error "Select a signed-in ChatGPT tab in Safari."
        set answer to do JavaScript js in t
        return (id of w as text) & linefeed & (index of t as text) & linefeed & answer
    end tell
end run
"""

# The page exposes semantic project, turn, and composer attributes. Keep all
# selectors here so a website update has one small surface to repair.
_DOM = r"""
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const text = e => e ? (e.innerText || "").trim() : "";
const conversation = path => {
    const m = path.match(/^\/g\/(g-p-[\da-f]+)(?:-[^/]+)?\/c\/([\da-f-]+)\/?$/i);
    return m ? [m[1], m[2]] : null;
};
const projects = all('nav [data-app-action-sidebar-project-row]').map(e => ({
    id: e.getAttribute('data-app-action-sidebar-project-id'),
    title: e.getAttribute('data-app-action-sidebar-project-label'),
    collapsed: e.getAttribute('data-app-action-sidebar-project-collapsed') === 'true'
}));
const projectPage = /^\/g\/g-p-[\da-f]+(?:-[^/]+)?\/project\/?$/i.test(location.pathname);
const sidebarLinks = all('nav[aria-label="Chat history"] a[data-interactive-row-link=true][href]');
const projectLinks = projectPage ? all('main a[data-discover][aria-description][href]') : [];
const links = [...sidebarLinks, ...projectLinks].map(e => ({
    identity: conversation(e.pathname),
    title: (e.querySelector('[data-thread-title]')?.textContent || e.getAttribute('aria-label')
        || (projectLinks.includes(e) ? text(e.firstElementChild?.firstElementChild) : text(e))).trim(),
    selected: sidebarLinks.includes(e) && e.getAttribute('aria-current') === 'page',
    href: e.href
})).filter(e => e.identity && new URL(e.href).origin === location.origin);
const identity = conversation(location.pathname);
const matches = identity ? projects.filter(p => p.id === identity[0]) : [];
const selected = identity ? links.filter(l => l.selected && l.identity.join('/') === identity.join('/')) : [];
const project = matches.length === 1 && projects.filter(p => p.title === matches[0].title).length === 1 ? matches[0] : null;
const header = all('main button[aria-haspopup=menu]').filter(e => !e.getAttribute('aria-label') && text(e) === document.title);
const sameTitleIds = new Set(links.filter(l => identity && l.identity[0] === identity[0] &&
    l.title === document.title).map(l => l.identity[1]));
const chat = selected.length === 1 && selected[0].title === document.title &&
    header.length === 1 && sameTitleIds.size === 1 ? document.title : null;
const composers = all('main form [contenteditable=true][role=textbox][data-composer-markdown]');
const composer = composers.length === 1 ? composers[0] : null;
const form = composer?.closest('form');
const sends = form ? all('button[type=submit][aria-label=Send]', form) : [];
const send = sends.length === 1 && !sends[0].disabled && sends[0].getAttribute('aria-disabled') !== 'true' ? sends[0] : null;
const blocked = all('[role=dialog]').some(e => e.getClientRects().length);
const busy = !!form?.querySelector('button[aria-label="Stop"],button[aria-label="Stop generating"],button[aria-label="Stop response"]');
const value = () => {
    if (!composer || [...composer.childNodes].some(n =>
        n.nodeType === Node.TEXT_NODE ? n.textContent.trim() : n.nodeName !== 'P')) return null;
    return [...composer.children].map(e =>
        e.matches('p[data-empty-paragraph]') ? '' : e.innerText
    ).join('\n').replace(/\r\n/g, '\n').replace(/\n+$/, '');
};
const render = node => {
    let rendered = node.innerText;
    for (const block of all('[data-markdown-copy=code-block]', node)) {
        const code = block.querySelector('code');
        if (code && block.innerText) rendered = rendered.replace(block.innerText, code.textContent);
    }
    return rendered;
};
const turns = () => all('main [data-turn-key]').map(e => {
    const user = all('[data-accepted-prompt-id]', e);
    const state = all('[data-talvt-turn-state]', e);
    const body = all('[data-markdown-copy=contents]', e).filter(n =>
        !n.closest('[data-accepted-prompt-id]') && !n.closest('[data-markdown-copy=exclude]') &&
        !n.parentElement.closest('[data-markdown-copy=contents]'));
    return {
        id: e.getAttribute('data-turn-key'),
        user: user.length === 1 ? user[0].innerText.replace(/\n{2,}/g, '\n') : null,
        state: state.length === 1 ? state[0].getAttribute('data-talvt-turn-state') : null,
        reply: body.map(render).join('\n\n'),
        footer: !!e.querySelector('button[aria-label="Feedback"]')
    };
});
const snapshot = () => ({
    url: location.href, identity, project: project?.title || null, chat,
    composer_count: composers.length, value: value(), send: !!send, busy, blocked,
    main_count: all('main').length, turns: turns(),
    projects: projects.map(({id,title,collapsed}) => ({id,title,collapsed})),
    links: links.map(({identity,title,href,selected}) => ({identity,title,href,selected}))
});
"""


@dataclass
class SafariTab:
    window: str = field(default_factory=lambda: os.environ.get("CRAX_SAFARI_WINDOW_ID", ""))
    tab: str = ""

    def call(self, expression: str) -> Any:
        js = (
            "(()=>{if(location.origin !== 'https://chatgpt.com') throw Error('Wrong origin');"
            + _DOM + "try{return JSON.stringify(" + expression + ");}catch(e){return JSON.stringify({error:String(e)});}})()"
        )
        # Pass the script through a private temporary file so a 100k-character
        # feedback payload fits without hitting macOS's argv limit.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".js") as script:
            script.write(js)
            script.flush()
            # As with the Mac app's AX operations, let the OS complete the
            # request. An Apple Event error is reconciled by page readback.
            result = subprocess.run(
                ["osascript", "-e", _SCRIPT, script.name, self.window, self.tab],
                capture_output=True, text=True, check=False,
            )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Safari JavaScript failed.")
        self.window, self.tab, payload = result.stdout.rstrip("\n").split("\n", 2)
        data = json.loads(payload)
        if isinstance(data, dict) and "error" in data:
            raise RuntimeError(data["error"])
        return data

    def read(self) -> dict:
        return self.call("snapshot()")


def _identity(state: dict) -> tuple:
    return state.get("identity"), state.get("project"), state.get("chat")


def _ready(state: dict) -> bool:
    return bool(
        all(_identity(state)) and state.get("composer_count") == 1
        and state.get("main_count") == 1 and isinstance(state.get("value"), str) and not state.get("blocked")
    )


def _matches(state: dict, binding: Any) -> bool:
    return _ready(state) and (state["project"], state["chat"]) == (binding.project_title, binding.chat_title)


class SafariDestinationAdapter:
    """Read-only proof from the address, selected chat link, title and project."""

    def __init__(self, tab: SafariTab | None = None) -> None:
        self.tab = tab or SafariTab()

    def read_destination_snapshot(self) -> ChatGPTDestinationSnapshot:
        first = self.tab.read()
        second = self.tab.read()
        ready = _ready(second)
        stable = _identity(first) == _identity(second) and _ready(first) and ready
        def candidate(title: str) -> DestinationEvidenceCandidate:
            return DestinationEvidenceCandidate(
                title, active=True, selected=True, identity_confirmed=True,
                actionable_destination_evidence=True, project_chats_list_confirmed=True,
            )
        return ChatGPTDestinationSnapshot(
            process_running=True, window_available=True, accessibility_available=True,
            snapshot_stable=stable, snapshot_complete=ready,
            active_project_candidates=(candidate(second["project"]),) if ready else (),
            selected_chat_row_candidates=(candidate(second["chat"]),) if ready else (),
            conversation_header_candidates=(candidate(second["chat"]),) if ready else (),
            composer_available=ready, composer_candidate_count=second["composer_count"],
            transcript_available=ready, conversation_surface_available=ready,
            conversation_surface_candidate_count=second["main_count"],
        )


def _wait(tab: SafariTab, predicate: Callable[[dict], bool],
          seconds: float = DEFAULT_CONFIRM_TIMEOUT_SECONDS,
          poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        state = tab.read()
        if predicate(state) or time.monotonic() >= deadline:
            return state
        time.sleep(poll_interval)


def _navigate(tab: SafariTab, binding: Any) -> bool:
    state = tab.read()
    if _matches(state, binding):
        return False
    if state["blocked"]:
        raise RuntimeError("Safari has an open dialog.")
    projects = [p for p in state["projects"] if p["title"] == binding.project_title]
    # The Projects sidebar may paginate. Expand only its own list.
    for _ in range(12):
        if projects:
            break
        changed = tab.call(
            "(()=>{if(location.href!==" + json.dumps(state["url"]) + "||blocked)return false;"
            "const section=document.querySelector('section[data-app-action-sidebar-section-heading=Projects]');"
            "if(!section)return false;"
            "const toggle=section.querySelector('[data-app-action-sidebar-section-toggle]');"
            "if(section.getAttribute('data-app-action-sidebar-section-collapsed')==='true'&&toggle){toggle.click();return true;}"
            "const more=all('[data-sidebar-archive-list=projects] > [role=listitem] > button')"
            ".filter(b=>text(b)==='Show more'&&b.getAttribute('aria-disabled')!=='true');"
            "if(more.length!==1)return false;more[0].click();return true;})()"
        )
        if not changed:
            break
        previous_ids = {p["id"] for p in state["projects"]}
        state = _wait(tab, lambda s: {p["id"] for p in s["projects"]} != previous_ids)
        projects = [p for p in state["projects"] if p["title"] == binding.project_title]
    if len(projects) != 1:
        raise RuntimeError("Expected one matching project.")
    project = projects[0]
    project_id = project["id"]
    # Open the project's own page if the requested chat is not already exposed.
    # This also exposes chat-list entries beyond the sidebar's short list.
    def destinations(s: dict) -> dict:
        return {
            l["identity"][1]: l["href"] for l in s["links"]
            if l["identity"][0] == project_id and l["title"] == binding.chat_title
        }

    targets = destinations(state)
    if not targets:
        tab.call(
            "(()=>{if(location.href!==" + json.dumps(state["url"])
            + "||blocked)throw Error('Page changed');"
            "const p=projects.filter(p=>p.id===" + json.dumps(project_id)
            + "&&p.title===" + json.dumps(binding.project_title)
            + ");if(p.length!==1||blocked)throw Error('Project changed');"
            "const url='/g/'+p[0].id+'/project';setTimeout(()=>location.assign(url),0);return true;})()"
        )
        state = _wait(tab, lambda s: bool(destinations(s)))
        targets = destinations(state)
    if len(targets) != 1:
        raise RuntimeError("Expected one matching conversation in the project.")
    conversation_id = next(iter(targets))
    tab.call(
        "(()=>{if(location.href!==" + json.dumps(state["url"])
            + "||blocked)throw Error('Page changed');"
        "const found=links.filter(l=>l.identity.join('/')==="
        + json.dumps(project_id + "/" + conversation_id)
        + "&&l.title===" + json.dumps(binding.chat_title)
        + ");if(!found.length||blocked)throw Error('Conversation changed');"
        "const url=found[0].href;setTimeout(()=>location.assign(url),0);return true;})()"
    )
    state = _wait(tab, lambda s: _matches(s, binding))
    if not _matches(state, binding):
        raise RuntimeError("Conversation could not be verified after navigation.")
    return True


class SafariOperations:
    def __init__(self, binding: Any, tab: SafariTab | None = None) -> None:
        self.binding = binding
        self.tab = tab or SafariTab()
        self.expected: list | None = None
        self.staged: str | None = None

    def activate(self, app_name: str) -> dict:
        try:
            state = self.tab.read()
            if not _matches(state, self.binding):
                raise RuntimeError("Safari conversation does not match the run's bound project and chat.")
            self.expected = state["identity"]
            # The shared services use is_frontmost as their UI targeting
            # success flag. Safari addresses this specific tab directly.
            return {"activated": True, "is_frontmost": True, "bundle_id": BUNDLE_ID,
                    "safari_window_id": self.tab.window, "safari_tab_index": self.tab.tab,
                    "method": SOURCE, "error": None}
        except Exception as exc:
            return {"activated": False, "is_frontmost": False, "method": SOURCE, "error": str(exc)}

    def _check(self, state: dict) -> None:
        if not _matches(state, self.binding) or state["identity"] != self.expected:
            raise RuntimeError("Safari conversation changed or is unreadable.")

    def _action(self, body: str) -> Any:
        return self.tab.call(
            "(()=>{if(blocked||!composer||all('main').length!==1||identity?.join('/')!=="
            + json.dumps("/".join(self.expected or []))
            + "||project?.title!==" + json.dumps(self.binding.project_title)
            + "||chat!==" + json.dumps(self.binding.chat_title)
            + ")throw Error('Conversation changed');" + body + "})()"
        )

    def stage(self, message: str) -> dict:
        self.staged = message
        return {"copied": True, "method": "safari_stage_message", "error": None}

    def inspect(self, app_name: str, marker_text: str | None = None, **unused: Any) -> dict:
        try:
            state = self.tab.read()
            self._check(state)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "message_candidates": []}
        value = state["value"]
        composer = {"path": "safari:composer", "role": "AXTextArea", "text": value, "value": value,
                    "enabled": True, "focused": True, "title": "Composer"}
        send = {"path": SEND_PATH, "role": "AXButton", "title": "Send", "enabled": True} if state["send"] else None
        messages = [
            {"index": i, "path": "safari:turn:" + t["id"], "role": "AXStaticText",
             "text": t["user"], "text_length": len(t["user"])}
            for i, t in enumerate(state["turns"]) if t["user"] is not None and t["id"]
        ]
        return {"ok": True, "method": SOURCE, "app_name": app_name, "focused_composer": composer,
                "focused_element": composer, "text_input_candidates": [composer],
                "button_candidates": [send] if send else [], "send_button": send,
                "message_candidates": messages, "marker_text_present_in_composer": bool(marker_text and marker_text in value),
                "marker_text_candidate_count": sum(bool(marker_text and marker_text in m["text"]) for m in messages)}

    def paste(self) -> dict:
        result = {
            "pasted": False, "method": "safari_insert_text", "error": None,
            "readback_matches": False, "set_value_errors": [], "draft_overwritten": False,
            "draft_length": 0, "send_enabled": False, "clipboard_used": False,
        }
        try:
            if self.staged is None:
                raise RuntimeError("No feedback staged.")
            expected = self.staged.rstrip("\n")
            state = self.tab.read()
            self._check(state)
            draft = state["value"]
            if draft.strip() and not _value_matches(draft, expected):
                result.update(draft_overwritten=True, draft_length=len(draft))

            # Match the Mac adapter: replace the current draft, verify exact
            # readback, and retry the write once if the text did not land.
            for _ in range(2):
                if _value_matches(state["value"], expected):
                    result["readback_matches"] = True
                    break
                try:
                    self._action(
                        "if(value()!==" + json.dumps(state["value"]) + ")throw Error('Composer changed');"
                        "composer.focus();"
                        "const range=document.createRange();range.selectNodeContents(composer);"
                        "const selection=getSelection();selection.removeAllRanges();selection.addRange(range);"
                        "return document.execCommand('insertText',false," + json.dumps(expected) + ");"
                    )
                except Exception as exc:
                    # The Apple Event can fail after insertion. Exact readback
                    # is authoritative, as it is after an AXValue write.
                    result["set_value_errors"].append(str(exc))
                state = _wait(
                    self.tab, lambda s: _value_matches(s.get("value") or "", expected),
                    READBACK_TIMEOUT_SECONDS, READBACK_POLL_SECONDS,
                )
                self._check(state)
                if _value_matches(state["value"], expected):
                    result["readback_matches"] = True
                    break
            if not result["readback_matches"]:
                raise RuntimeError("composer_value_mismatch: the composer did not read back the exact message.")

            result.update(
                pasted=True, send_enabled=state["send"],
                recovered_after_input_error=bool(result["set_value_errors"]),
            )
            # The verified paste is complete even if waiting for Send fails.
            # The shared submission service will independently inspect it.
            try:
                state = _wait(self.tab, lambda s: s["send"], DEFAULT_SEND_ENABLE_TIMEOUT_SECONDS)
                self._check(state)
                result["send_enabled"] = state["send"]
            except Exception as exc:
                result["send_observation_error"] = str(exc)
        except Exception as exc:
            result["error"] = str(exc)
        return result

    def press_send(self, app_name: str, path: str) -> dict:
        try:
            if path != SEND_PATH or not self.staged:
                raise RuntimeError("Unknown send target.")
            self._check(self.tab.read())
        except Exception as exc:
            return {"pressed": False, "method": "safari_click_send", "error": str(exc)}
        try:
            pressed = self._action(
                "if(!send||busy||value()!==" + json.dumps(self.staged.rstrip("\n"))
                + ")return false;send.click();return true;"
            )
            return {"pressed": pressed is True, "method": "safari_click_send",
                    "error": None if pressed is True else "Send or exact draft unavailable."}
        except Exception as exc:
            # A transport error may follow a successful click. Verify the marker
            # through the shared service before allowing any further handoff.
            return {"pressed": True, "method": "safari_click_send", "error": str(exc)}

    def no_enter(self) -> dict:
        return {"submitted": False, "method": "safari_send_unavailable", "error": "Verified Send button unavailable."}

    def submit_kwargs(self) -> dict:
        return {"clipboard_copy_function": self.stage, "activation_function": self.activate,
                "submission_ui_inspection_function": self.inspect, "paste_function": self.paste,
                "ax_send_button_function": self.press_send, "enter_function": self.no_enter}

    def capture(self, feedback_text: str, *, submission_marker_text: str | None = None,
                stable_seconds: float = 0, require_sentinel_response: bool = False,
                should_stop: Callable[[], bool] | None = None, **unused: Any) -> dict:
        base = {"source": SOURCE, "capture_format": "rendered_dom_text", "stable": False,
                "sentinel_required": require_sentinel_response, "matched_submission_marker": False,
                "matched_candidate_index": None, "matched_candidate_path": None,
                "response_candidate_index": None, "response_candidate_path": None,
                "candidate_count": 0, "stable_seconds": stable_seconds, "successful_polls": 0,
                "timeout_seconds": None, "poll_interval_seconds": 1.0, "match_score": 1.0,
                "format_warning": "Rendered DOM text with exact code-block text; prose formatting may differ.",
                "ax_stats": {}}
        if not submission_marker_text:
            return {**base, "ok": False, "reason_code": "safari_marker_missing"}
        last = None
        same_count = 0
        stable_polls = max(2, math.ceil(max(stable_seconds, 0.0) / DEFAULT_CAPTURE_POLL_INTERVAL_SECONDS) + 1)
        missing = 0
        while True:
            if should_stop and should_stop():
                return {**base, "ok": False, "reason_code": OPERATOR_CANCELLED_REASON_CODE}
            try:
                state = self.tab.read()
                self._check(state)
            except Exception as exc:
                return {**base, "ok": False, "reason_code": "safari_destination_changed", "error": str(exc)}
            base["successful_polls"] += 1
            matches = [(i, t) for i, t in enumerate(state["turns"])
                       if submission_marker_text in (t["user"] or "")]
            if len(matches) > 1:
                return {**base, "ok": False, "reason_code": "multiple_submission_marker_candidates"}
            if not matches:
                missing += 1
                if missing == 1:
                    try:
                        self._action("const button=all('main button[aria-label=\"Scroll to bottom\"]');"
                                     "if(button.length===1)button[0].click();return true;")
                    except Exception:
                        pass
                if missing >= DEFAULT_ANCHOR_MISSING_POLLS:
                    return {**base, "ok": False, "reason_code": "safari_marker_not_found"}
            else:
                missing = 0
                base["matched_submission_marker"] = True
                index, turn = matches[0]
                reply = turn["reply"]
                base.update(matched_feedback=True, matched_candidate_index=index,
                            matched_candidate_path="safari:turn:" + turn["id"],
                            response_candidate_index=index,
                            response_candidate_path="safari:reply:" + turn["id"],
                            candidate_count=1 if reply else 0)
                if turn["state"] == "complete" and turn["footer"] and reply.strip() and not state["busy"]:
                    key = (turn["id"], reply)
                    same_count = same_count + 1 if key == last else 1
                    last = key
                    if same_count >= stable_polls:
                        return _finished_capture(base, reply, require_sentinel_response)
                else:
                    last, same_count = None, 0
            time.sleep(DEFAULT_CAPTURE_POLL_INTERVAL_SECONDS)


def _finished_capture(base: dict, reply: str, require_sentinel: bool) -> dict:
    result = {**base, "response_text": reply, "response_length": len(reply),
              "response_sha256": hashlib.sha256(reply.encode()).hexdigest(), "stable": True}
    extraction = extract_next_codex_prompt_from_text(reply)
    if extraction.ok and extraction.extraction_method == "sentinel_block":
        return {**result, "ok": True,
                "reason_code": "complete_sentinel_stable" if require_sentinel else "response_stable",
                "sentinel_state": SENTINEL_STATE_COMPLETE_STABLE}
    if BEGIN_SENTINEL in reply or END_SENTINEL in reply:
        return {**result, "ok": False, "reason_code": "sentinel_malformed_stable",
                "sentinel_state": SENTINEL_STATE_MALFORMED_STABLE, "error": extraction.error}
    if require_sentinel:
        return {**result, "ok": False, "reason_code": COMPLETED_WITHOUT_PROMPT_REASON_CODE,
                "sentinel_state": "sentinel_pending", "error": "ChatGPT completed without a valid next prompt.",
                "completion_evidence": {"source": SOURCE, "response_text": reply}}
    return {**result, "ok": True, "reason_code": "response_stable", "sentinel_state": "sentinel_pending"}


def safari_navigation_service(run_id, binding, lease_context, *, app_name, ledger, tab=None):
    from agent.supervision_services import NavigationAttemptResult
    try:
        moved = _navigate(tab or SafariTab(), binding)
        return NavigationAttemptResult(ok=True, outcome="safari_chat_opened" if moved else "safari_already_open",
                                       action_posted=moved, navigator_confirmed=True)
    except Exception as exc:
        return NavigationAttemptResult(ok=False, outcome="safari_navigation_failed",
                                       reason_code="destination_navigation_action_not_performed",
                                       error_message=str(exc))


def _operations(run_id, ledger, tab=None):
    from agent.run_services import get_run_destination_binding
    binding = get_run_destination_binding(run_id, ledger=ledger).binding
    if binding is None:
        raise RuntimeError("Safari handoff requires a bound project and chat.")
    return SafariOperations(binding, tab)


def safari_submit_service(run_id, run, app_name, *, approval_mode, ledger, should_stop=None, tab=None):
    from agent.chatgpt_services import submit_feedback_to_chatgpt_service
    ops = _operations(run_id, ledger, tab)
    return submit_feedback_to_chatgpt_service(run_id, run, app_name=app_name, approval_mode=approval_mode,
                                               ledger=ledger, should_stop=should_stop, **ops.submit_kwargs())


def safari_capture_service(run_id, run, app_name, timeout_seconds, stable_seconds, *,
                           require_sentinel_response, ledger, should_stop=None, tab=None):
    from agent.chatgpt_services import capture_chatgpt_response_service
    ops = _operations(run_id, ledger, tab)
    return capture_chatgpt_response_service(run_id, app_name=app_name, stable_seconds=stable_seconds,
                                            require_sentinel_response=require_sentinel_response,
                                            ledger=ledger, should_stop=should_stop,
                                            activation_function=ops.activate, capture_function=ops.capture)


def safari_target_services():
    from agent.chatgpt_target import CHATGPT_TARGET_SAFARI, ChatGPTTargetServices
    tab = SafariTab()
    return ChatGPTTargetServices(
        CHATGPT_TARGET_SAFARI,
        partial(safari_submit_service, tab=tab),
        partial(safari_capture_service, tab=tab),
        partial(SafariDestinationAdapter, tab=tab),
        partial(safari_navigation_service, tab=tab),
    )
