"""Chat logic shared by the local FastAPI app and the Lambda handler.

Web frameworks stay at the edges: app.py (FastAPI, local) and lambda_handler.py (API Gateway)
only translate requests and errors. Sessions belong to a user; locally that's always "local",
on AWS it's the Cognito `sub` claim.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Callable

from infrapilot_assistant.classifier import HISTORY_TURNS
from infrapilot_assistant.generators import generate
from infrapilot_assistant.plan import Plan
from infrapilot_rag.models import Citation

from .deploy_requests import ACTIVE
from .schemas import Message, MessageIn, MessageOut, Session
from .sessions import SessionStore, new_message_id

log = logging.getLogger(__name__)


# What a sandbox is, in the chat's "Delete your ...?" question.
SANDBOX_NAMES = {"deploy_static_site": "static site", "deploy_lambda": "Lambda function",
                 "containerize": "container image repository"}
# What each deploy is, in the chat's list of the user's resources.
RESOURCE_NAMES = {**SANDBOX_NAMES, "create_s3_bucket": "S3 bucket", "create_sqs_queue": "SQS queue",
                  "create_opensearch": "OpenSearch domain", "containerize": "ECR repository"}
LIVE = ("previewing", "review", "deploying", "deployed", "tearing_down")
STATUS_WORDS = {"previewing": "preview running", "review": "waiting for your approval", "deploying": "deploying",
                "deployed": "live", "tearing_down": "being deleted"}


class ChatError(Exception):
    status = 500


class Unauthorized(ChatError):
    status = 401


class NotFound(ChatError):
    status = 404


class BadRequest(ChatError):
    status = 400


class Unavailable(ChatError):
    status = 503


class UpstreamError(ChatError):
    status = 502


class ChatService:
    """The answer service and assistant are built on the first message, so creating or reading
    a session (and a Lambda cold start) doesn't need the OpenAI key or the search backend."""

    def __init__(self, store: SessionStore, make_answers: Callable[[], object],
                 make_assistant: Callable[[object], object], plans=None, deploys=None,
                 repo_token: Callable[[str, str], str | None] | None = None):
        self.store, self.plans = store, plans  # plans: S3PlanStore on AWS, None locally
        # repo_token(user, "owner/name"): a GitHub App token when the user installed it on that repo
        self.repo_token = repo_token
        self.deploys = deploys  # DeployService: "delete my site" from the chat (step 8)
        self._make_answers, self._make_assistant = make_answers, make_assistant
        self._answers = self._assistant = None

    def _build(self) -> None:
        try:
            if self._answers is None:
                self._answers = self._make_answers()
            if self._assistant is None:
                self._assistant = self._make_assistant(self._answers.llm)
        except Exception as exc:  # e.g. missing OpenAI key or vector index
            raise Unavailable(f"answer service unavailable: {exc}") from exc

    def _reader(self, user: str, message: str):
        """A repo reader with the user's GitHub App token, when the message links one of their repos."""
        if self.repo_token is None:
            return None
        from infrapilot_assistant.repo import GitHubReader, find_repo

        ref = find_repo(message)
        token = self.repo_token(user, f"{ref.owner}/{ref.name}") if ref else None
        return GitHubReader(token) if token else None

    def create_session(self, user: str) -> Session:
        return self.store.create(user)

    def get_session(self, user: str, session_id: str) -> Session:
        session = self.store.get(user, session_id)
        if session is None:
            raise NotFound("session not found")
        return session

    def post_message(self, user: str, session_id: str, body: MessageIn) -> MessageOut:
        # Only the task state and the messages the classifier reads, not the whole chat: a long
        # chat would otherwise make every reply slower and costlier (GET /sessions/{id} reads it all).
        session = self.store.recent(user, session_id, HISTORY_TURNS)
        if session is None:
            raise NotFound("session not found")
        self._build()
        answers, assistant = self._answers, self._assistant
        started = time.monotonic()

        turn = assistant.handle(body.content, session.dialog, session.messages, self._reader(user, body.content))
        model, spent, citations, refused, text = None, turn.cost_usd, [], None, turn.message
        if turn.type == "answer":
            filters = body.filters.model_dump(exclude_none=True) if body.filters else None
            try:  # a pasted failure goes along as evidence (rag EXPLAIN_PROMPT)
                ans = answers.ask(turn.standalone_question, filters=filters, log=turn.error_text)
            except ValueError as exc:  # bad filter field
                raise BadRequest(str(exc)) from exc
            except Exception as exc:
                log.exception("answer failed")
                raise UpstreamError(f"upstream model or search error: {type(exc).__name__}") from exc
            model, spent = ans.model, spent + ans.cost_usd
            citations, refused, text = ans.citations, ans.refused, ans.text

        if turn.type == "teardown":
            text = self._teardown(user, turn)
            if turn.state.teardown_id:
                turn.type = "confirmation"  # "delete it?"; the next "yes" deletes it

        if turn.type == "resources":
            text = self._resources(user)

        plan = None
        if turn.type == "ready":
            plan, text = self._plan(turn, text)
            if plan:
                citations = [Citation(n=i, title=s.title, url=s.url, chunk_id="")
                             for i, s in enumerate(plan.citations, 1)]

        user_msg = Message(id=new_message_id(), role="user", content=body.content)
        reply = Message(id=new_message_id(), role="assistant", content=text, citations=citations, refused=refused,
                        files=plan.files if plan else [])
        self.store.append(user, session_id, user_msg, reply)
        if plan and self.plans:
            try:
                self.plans.save(user, session_id, reply.id, plan)
            except Exception:  # the reply already has the files; Phase 4 can't use this plan
                log.exception("saving the plan failed")
        self.store.save_dialog(user, session_id, turn.state)
        out = MessageOut(session_id=session_id, type=turn.type, message=reply, intent=turn.intent,
                         confidence=turn.confidence, params=turn.params, questions=turn.questions,
                         standalone_question=turn.standalone_question, plan=plan, model=model,
                         latency_ms=int((time.monotonic() - started) * 1000), cost_usd=round(spent, 6))
        log.info("message answered", extra={"type": out.type, "intent": out.intent, "model": model,
                                            "files": len(reply.files),
                                            "latency_ms": out.latency_ms, "cost_usd": out.cost_usd,
                                            "refused": refused})
        return out

    def _teardown(self, user: str, turn) -> str:
        """"Delete my site": find the user's sandbox and ask, then delete it on "yes" through the
        same DeployService.teardown the card's button uses (it checks owner and status again)."""
        state, action = turn.state, turn.teardown
        if action == "cancelled":
            state.teardown_id = None
            return "OK, I'll leave your sandbox running."
        if self.deploys is None:
            return "Deleting sandboxes isn't available here."
        if action == "confirmed":
            request_id, state.teardown_id = state.teardown_id, None
            try:
                self.deploys.teardown(user, request_id)
            except (ChatError, LookupError) as exc:  # already gone, or the janitor got there first
                log.info("chat teardown refused: %s", exc)
                return "That sandbox is already deleted or being deleted, so there's nothing to do."
            except Exception:
                log.exception("chat teardown failed")
                return "I couldn't start deleting it. Try **Tear down** on its card on the Deploys page."
            return ("Deleting your sandbox now. It takes about 3 minutes, and its card on the Deploys page "
                    "shows the progress.")

        # Sandboxes only: "delete my site" in the chat never touches the user's own AWS account
        # (that has its own Delete button, with a confirmation).
        active = next((r for r in self.deploys.history(user) if r.status in ACTIVE and r.target == "sandbox"), None)
        if active is None:
            return "You don't have a sandbox running, so there's nothing to delete."
        if active.status == "deploying":
            return ("Your sandbox is still being created. Once it's live, ask me again or use **Tear down** "
                    "on its card.")
        if active.status == "tearing_down":
            return "Your sandbox is already being deleted."
        state.teardown_id = active.id
        links = [v for v in active.outputs.values() if v.startswith("http")]
        what = SANDBOX_NAMES.get(active.intent, "sandbox") + (f" at {links[0]}" if links else "")
        if active.status == "failed":
            what += ", whose deploy failed"
        return (f"Delete your {what}? Everything in it is deleted, and this can't be undone. "
                "Reply **yes** to delete it, or **no** to keep it.")

    def _resources(self, user: str) -> str:
        """"What's in my AWS account?": the user's own-account deploys, newest first, with their outputs.
        Read from InfraPilot's records; the cards on the Deploys page have the buttons."""
        if self.deploys is None:
            return "Listing your resources isn't available here."
        mine = [r for r in self.deploys.history(user) if r.target == "account" and r.status in LIVE]
        if not mine:
            return ("You have nothing from InfraPilot in your AWS account right now. Ask me for a bucket, a queue, "
                    "a site or a function, then choose **Deploy to my AWS account** on its card.")
        lines = [f"In your AWS account ({mine[0].account_id}):"]
        for r in mine:
            outputs = "; ".join(f"{k}: `{v}`" for k, v in r.outputs.items()
                                if k in ("BucketName", "QueueUrl", "SiteUrl", "FunctionUrl", "ApiUrl", "DomainEndpoint",
                                         "RepositoryUri", "FunctionName"))
            lines.append(f"- **{RESOURCE_NAMES.get(r.intent, 'stack')}** `{r.stack_name}`, "
                         f"{STATUS_WORDS[r.status]}" + (f": {outputs}" if outputs else ""))
        lines.append("\nOn the **Deploys** page, a bucket's card has **Upload a file** and a queue's card has "
                     "**Send a test message**. **Delete from my account** removes any of them.")
        return "\n".join(lines)

    def _plan(self, turn, text: str) -> tuple[Plan | None, str]:
        """Generate the files for a ready task and describe them under the task summary."""
        try:
            plan = generate(turn.intent, turn.params, getattr(self._assistant, "versions", None))
        except Exception:
            log.exception("generator failed")
            return None, text + "\n\nSorry, something went wrong while writing the files. Please try again."
        if plan is None:
            return None, text + "\n\nWriting the files for this task isn't available yet."
        if plan.intent == "deploy_static_site":  # deploying to the user's account builds it from the repo
            from infrapilot_assistant.generators.static_site import site_source

            plan.source = site_source(turn.params, getattr(turn.state, "repo", None))
        parts = [text, plan.summary]
        if plan.setup:
            parts.append("Before the first run:\n" + "\n".join(f"- {s}" for s in plan.setup))
        if plan.notes:
            parts.append("Notes:\n" + "\n".join(f"- {n}" for n in plan.notes))
        checks = ", ".join(f"{v.tool} {'passed' if v.status == 'pass' else v.status}" for v in plan.validations)
        parts.append(f"Checks: {checks}.")
        if not plan.valid:
            parts.append("Some checks failed, so review the file before using it.")
        return plan, "\n\n".join(parts)


def build_answers():
    """The real answer service. INFRAPILOT_BACKEND=kb searches the Bedrock Knowledge Base
    (INFRAPILOT_KB_ID); the default searches the local LanceDB index."""
    from infrapilot_rag.answer import AnswerService
    from infrapilot_rag.llm import make_chat
    from infrapilot_rag.reranker import make_reranker
    from infrapilot_rag.retriever import BedrockKBRetriever, LocalLanceRetriever
    from infrapilot_rag.versions import VersionRegistry

    reranker = make_reranker()
    backend = os.environ.get("INFRAPILOT_BACKEND", "local")
    retriever = (BedrockKBRetriever(reranker=reranker) if backend == "kb"
                 else LocalLanceRetriever(reranker=reranker))
    return AnswerService(retriever, make_chat(), VersionRegistry())


def build_assistant(llm):
    from infrapilot_assistant.classifier import Classifier
    from infrapilot_assistant.dialog import Assistant
    from infrapilot_assistant.repo import GitHubReader
    from infrapilot_rag.versions import VersionRegistry

    # Public repos only; GITHUB_TOKEN (optional) raises GitHub's limit of 60 listings an hour.
    return Assistant(Classifier(llm), VersionRegistry().facts, GitHubReader(os.environ.get("GITHUB_TOKEN")))
