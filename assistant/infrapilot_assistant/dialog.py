"""Decide the reply for one message: answer, ask for missing details, confirm, or mark ready.

The classifier extracts; this module decides, using the slot schemas in intents.py.
"""

from __future__ import annotations

import logging
import re

from .classifier import Classification
from .intents import ALIASES, INTENTS, LABELS, Intent, Slot, resolve_default
from .repo import REPO_SLOTS, find_repo
from .state import DialogState, Question, Turn

log = logging.getLogger(__name__)
CONFIRM_BELOW = 0.7  # ask "did you mean ...?" when intent confidence is lower than this
TRUE = {"true", "yes", "y", "1", "on"}
# Values models emit when they don't actually know; never accept them as an answer.
PLACEHOLDERS = {"unknown", "n/a", "na", "null", "not specified", "unspecified", "tbd", "?", "not provided",
                "not given", "none given"}
COST_WORDS = re.compile(r"cost|price|pric|bill|charge|money|pay|expens|\$|budget", re.I)
FALSE = {"false", "no", "n", "0", "off"}
# A language named in the message, e.g. "Python", "node 22", "Python 3.13".
LANGUAGE_WORDS = re.compile(r"\b(python|node(?:\.?js)?|typescript|javascript)(?:\s*(\d+(?:\.\d+)?))?\b", re.I)

# Answers to "delete your sandbox?". Anything else keeps it and is handled as a new message.
YES_WORDS = r"(yes|y|yep|yeah|sure|ok|okay|confirm|do it|delete it|go ahead|please)"
YES_REPLY = re.compile(rf"{YES_WORDS}([\s,.!]+{YES_WORDS})*[\s.!]*", re.I)
NO_REPLY = re.compile(r"(no|n|nope|cancel|keep it|don'?t( delete it)?|stop)[\s.!,]*(thanks|thank you)?[\s.!]*", re.I)

# Output from the tools and services InfraPilot covers: rule IDs (cfn-lint E3002, hadolint DL3008,
# checkov CKV_AWS_24, actionlint's [rule] suffix), CloudFormation and Lambda failures. A message
# with this in it is a failure to explain even when phrased as a question ("should I care?").
TOOL_OUTPUT = re.compile(
    r"\b[EWI]\d{4}\b|\bDL\d{4}\b|\bSC\d{4}\b|\bCKV2?_[A-Z]+_\d+|\b(CREATE|UPDATE|DELETE)_FAILED\b"
    r"|ROLLBACK_(IN_PROGRESS|COMPLETE)|\berrorType\b|Runtime\.\w+Error|Sandbox\.Timedout|Task timed out"
    r"|FAILED for resource|\.ya?ml:\d+:\d+:|Process completed with exit code [1-9]|\bnpm ERR!"
    r"|CannotPullContainerError|ResourceInitializationError|Essential container in task exited")
PASTE_CHARS = 6000  # the most of a paste the answer gets; the chat accepts 8000 characters


def looks_like_tool_output(message: str) -> bool:
    return "\n" in message.strip() and bool(TOOL_OUTPUT.search(message))


OUT_OF_SCOPE = ("I can help with AWS infrastructure and CI/CD: answering questions about GitHub Actions, "
                "CloudFormation, CDK, ECS, EKS, Lambda, S3, SQS, OpenSearch, static sites and Docker, and setting those up "
                "for you. What would you like to do?")


def parse_value(slot: Slot, raw: str):
    """Convert an extracted string to the slot's type, or None if it isn't valid."""
    v = str(raw).strip()
    if not v or v.lower() in PLACEHOLDERS or (slot.required and v.lower() == "none" and slot.type == "str"):
        return None
    if slot.type == "enum":
        v = ALIASES.get(v.lower(), v.lower())
        return v if v in slot.options else None
    if slot.type == "bool":
        return True if v.lower() in TRUE else False if v.lower() in FALSE else None
    if slot.type == "int":
        m = re.search(r"\d+", v)
        if not m:
            return None
        n = int(m.group())
        if (slot.min is not None and n < slot.min) or (slot.max is not None and n > slot.max):
            return None
        return n
    return v[:2000]


def _apply(intent: Intent, state: DialogState, extracted: dict[str, str], message: str) -> None:
    for name, raw in extracted.items():
        slot = intent.slot(name)
        if slot is None:
            continue
        value = parse_value(slot, raw)
        if isinstance(value, str) and "github.com" in value.lower() and name != "error_text":
            continue  # the model copied the repo link into a detail; the repo facts fill it instead
        if value is not None and slot.consent and name not in state.asked and not COST_WORDS.search(message):
            continue  # consent (yes or no) must come from the user, not the model
        if value is not None:
            state.params[name] = value
    # The model sometimes drops a language the user named, which would quietly give a Node function.
    if intent.name == "deploy_lambda" and "runtime" not in state.params and (m := LANGUAGE_WORDS.search(message)):
        state.params["runtime"] = " ".join(filter(None, m.groups())).lower()


def _apply_repo(intent: Intent, state: DialogState) -> list[tuple[str, object]]:
    """Fill details the user hasn't given from the linked repo. The user's own words always win."""
    facts = (state.repo or {}).get("facts") or {}
    filled = []
    for name, fact in REPO_SLOTS.get(intent.name, {}).items():
        slot = intent.slot(name)
        if slot and name not in state.params and fact in facts:
            value = parse_value(slot, str(facts[fact]))
            if value is not None:
                state.params[name] = value
                filled.append((name, value))
    return filled


def _repo_intro(repo: dict | None, filled: list[tuple[str, object]]) -> str:
    """What we found in a repo the user just linked, shown above the reply."""
    if not repo:
        return ""
    if repo.get("error"):
        return f"I couldn't read {repo['repo']} ({repo['error']}), so I'll ask instead.\n\n"
    if not filled:
        return f"I read {repo['repo']}, but it didn't answer the details below.\n\n"
    lines = [f"From {repo['repo']} I found: " + "; ".join(f"{k.replace('_', ' ')}: {_fmt(v)}" for k, v in filled)
             + "."] + [f"- {n}" for n in repo.get("notes") or []]
    return "\n".join(lines) + "\n\n"


def _missing(intent: Intent, state: DialogState) -> list[Slot]:
    return [s for s in intent.slots if s.required and s.name not in state.params]


def _resolved(intent: Intent, params: dict, versions) -> dict:
    out = dict(params)
    for s in intent.slots:
        if s.name not in out:
            d = resolve_default(s, out, versions)
            if d is not None:
                out[s.name] = d
    return out


def _reset(state: DialogState, **fields) -> None:
    repo = state.repo
    for k, v in DialogState(**fields):
        setattr(state, k, v)
    state.repo = repo


def _fmt(value) -> str:
    return "yes" if value is True else "no" if value is False else str(value)


def step(message: str, state: DialogState, classification: Classification, versions=None,
         repo: dict | None = None) -> Turn:
    """One turn. `state` is updated in place and also returned on the Turn. `repo` is a GitHub
    repo read for this message (repo.py); it's kept on the state for later turns."""
    c = classification
    if repo is not None:
        state.repo = repo
    if not state.awaiting_confirmation and message.strip().lower().rstrip(".!?") in {
            "cancel", "cancel task", "never mind", "nevermind", "stop"}:
        _reset(state)
        return Turn(type="clarification", intent="other", confidence=c.confidence,
                    standalone_question=message, cost_usd=c.cost_usd, state=state,
                    message="OK, I've cancelled the current task. What would you like help with?")
    if state.awaiting_confirmation:
        # A bare yes/no answers our confirmation, even if the classifier calls it Q&A.
        pending = state.pending_intent or state.intent  # also reads older saved sessions
        answer = message.strip().lower().rstrip(".!?")
        if answer in {"no", "nope", "no thanks", "cancel", "never mind", "nevermind"}:
            if state.pending_intent:
                state.awaiting_confirmation = False
                state.pending_intent, state.pending_params = None, {}
            else:
                _reset(state)
            return Turn(type="clarification", intent=state.intent or "other", confidence=c.confidence,
                        standalone_question=message, cost_usd=c.cost_usd, state=state,
                        message="OK. I'll keep your previous task." if state.intent else
                                "OK. What would you like help with?")
        accepted = answer in {"yes", "yes please", "yeah", "yep", "sure", "ok", "okay", "go ahead", "do it"}
        if pending and (accepted or (c.intent == pending and c.confidence >= CONFIRM_BELOW)):
            params = state.pending_params if state.pending_intent else state.params
            _reset(state, intent=pending, params=dict(params), confirmed=True)
            c = Classification(pending, c.confidence, c.standalone_question,
                               c.params if c.intent == pending else {}, c.cost_usd)
        elif c.intent == pending:
            return Turn(type="confirmation", state=state, intent=pending, confidence=c.confidence,
                        standalone_question=c.standalone_question, cost_usd=c.cost_usd,
                        params=state.pending_params or state.params,
                        message=f"Just to check: do you want me to set up {LABELS[pending]}?")
        else:
            if not state.pending_intent:
                _reset(state)  # unconfirmed task from an older saved session
            state.awaiting_confirmation = False
            state.pending_intent, state.pending_params = None, {}

    intent = INTENTS[c.intent]
    base = {"intent": c.intent, "confidence": c.confidence, "standalone_question": c.standalone_question,
            "cost_usd": c.cost_usd}

    if intent.kind == "teardown":  # leaves an unfinished task alone, like a question
        return Turn(type="teardown", teardown="ask", state=state, **base)

    if intent.kind == "resources":  # the Chat API lists them: only it knows the user's deploys
        return Turn(type="resources", state=state, **base)

    if intent.kind == "other":
        return Turn(type="out_of_scope", message=OUT_OF_SCOPE, state=state, **base)

    if intent.kind == "answer":
        error_text = None
        if intent.name == "qa" and looks_like_tool_output(message):
            intent, c.intent = INTENTS["explain_failure"], "explain_failure"
            base["intent"] = c.intent
        if intent.name == "explain_failure":
            # A paste goes to the answer whole: the model's copy (error_text) can drop the line
            # that matters. A short description ("ECS says CannotPullContainerError") stays as is.
            pasted = "\n" in message.strip() and len(message) > 120
            error_text = message[:PASTE_CHARS] if pasted else c.params.get("error_text") or (
                message if len(message) > 120 else None)
            if not error_text:
                slot = intent.slot("error_text")
                return Turn(type="clarification", message=slot.question, state=state,
                            questions=[Question(slot=slot.name, question=slot.question)], **base)
        # Questions don't touch an unfinished task, so the user can come back to it.
        return Turn(type="answer", error_text=error_text, state=state, **base)

    # A task. A different task than the one in progress starts fresh; carrying on with the
    # same task (answering our questions, changing a detail) counts as confirmed.
    continuing = state.intent == intent.name and state.status in ("collecting", "ready")
    if c.confidence < CONFIRM_BELOW and not continuing and not (
            state.intent == intent.name and state.confirmed):
        candidate = DialogState(intent=intent.name, repo=state.repo)
        _apply(intent, candidate, c.params, message)
        filled = _apply_repo(intent, candidate)
        intro = _repo_intro(repo, filled) if repo else ""
        state.pending_intent, state.pending_params = intent.name, candidate.params
        state.awaiting_confirmation = True
        return Turn(type="confirmation", state=state, params=dict(candidate.params),
                    message=intro + f"Just to check: do you want me to set up {LABELS[intent.name]}?", **base)

    if state.intent != intent.name:
        _reset(state, intent=intent.name)
    _apply(intent, state, c.params, message)
    filled = _apply_repo(intent, state)
    intro = _repo_intro(repo, filled) if repo else ""  # said once, when the repo is first read

    if any(s.consent and state.params.get(s.name) is False for s in intent.slots):
        state.status = "cancelled"
        topic = {"eks_cluster": "EKS", "create_opensearch": "OpenSearch"}.get(intent.name, "it")
        return Turn(type="out_of_scope", state=state, message=f"OK, I won't create {LABELS[intent.name]}. "
                    f"I can still answer questions about {topic} or set up something that isn't billed by the hour.",
                    **base)

    state.status = "collecting"
    missing = _missing(intent, state)
    if missing:
        state.asked = [s.name for s in missing]
        lines = [f"To set up {LABELS[intent.name]}, I need to know:"] + [f"- {s.question}" for s in missing]
        if not state.defaults_shown:
            defaults = _resolved(intent, state.params, versions)
            shown = [f"{s.name.replace('_', ' ')}: {_fmt(defaults[s.name])}" for s in intent.slots
                     if not s.required and s.name not in state.params and s.name in defaults]
            if shown:
                lines.append("\nUnless you say otherwise I'll use: " + "; ".join(shown) + ".")
            state.defaults_shown = True
        return Turn(type="clarification", state=state, params=dict(state.params), message=intro + "\n".join(lines),
                    questions=[Question(slot=s.name, question=s.question, options=list(s.options))
                               for s in missing], **base)

    state.asked, state.status = [], "ready"
    params = _resolved(intent, state.params, versions)
    summary = "\n".join(f"- {k.replace('_', ' ')}: {_fmt(v)}" for k, v in params.items())
    return Turn(type="ready", state=state, params=params, **base,
                message=intro + f"Here's what I'll set up for {LABELS[intent.name]}:\n{summary}\n\n"
                        "Tell me if you want to change anything.")


class Assistant:
    """Classifier + dialog, the unit the Chat API calls."""

    def __init__(self, classifier, versions=None, repos=None):
        self.classifier, self.versions, self.repos = classifier, versions, repos  # repos: GitHubReader

    def handle(self, message: str, state: DialogState, history=(), repos=None) -> Turn:
        """`repos` overrides the reader for this message (a token for the user's private repo)."""
        repos = repos or self.repos
        if state.teardown_id:  # we just asked "delete your sandbox?"
            answer = _teardown_answer(message)
            if answer:
                return Turn(type="teardown", teardown=answer, intent="teardown", confidence=1.0,
                            standalone_question=message, state=state)
            state.teardown_id = None  # something else: keep the sandbox, handle the message as usual
        repo = None
        ref = find_repo(message) if repos else None
        last = state.repo or {}
        if ref and (last.get("repo") != ref.label or last.get("error")):  # read once, unless it failed
            repo = repos.read(ref)
        try:
            c = self.classifier.classify(message, state, history)
        except Exception as exc:  # classifier down: still answer it as a plain question
            log.warning("classifier failed (%s); treating the message as a question", exc)
            c = Classification("qa", 0.0, message)
        return step(message, state, c, self.versions, repo)


def _teardown_answer(message: str) -> str | None:
    text = message.strip()
    if YES_REPLY.fullmatch(text):
        return "confirmed"
    if NO_REPLY.fullmatch(text):
        return "cancelled"
    return None
