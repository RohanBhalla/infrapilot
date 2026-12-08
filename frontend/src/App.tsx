import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { FormEvent } from "react";
import { Hub } from "aws-amplify/utils";
import { authConfigured, beginSignIn, beginSignOut, currentUser } from "./auth";
import {
  ApiError,
  apiUrl,
  connections,
  createSession,
  deploys,
  getSession,
  sendMessage,
} from "./api";
import type { ChatMessage, Connections, DeployRequest, GeneratedFile, MessageReply, Plan, Repo } from "./api";
import { Setup, setupSkipped, takeGitHubCallback } from "./onboarding";
import { DeployPanel, History, PullRequestPanel, hasTemplate, hasWorkflow } from "./deploy";
import { downloadAll, downloadFile } from "./download";

const SESSION_KEY = "infrapilot.sessionId";

function FileBlock({ file }: { file: GeneratedFile }) {
  const [copied, setCopied] = useState(false);

  async function copy() {
    try {
      await navigator.clipboard.writeText(file.content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  }

  return (
    <figure className="file-block">
      <figcaption>
        <code>{file.path}</code>
        <span className="file-actions">
          <button type="button" className="copy-button" onClick={copy}>
            {copied ? "Copied" : "Copy"}
          </button>
          <button type="button" className="copy-button" onClick={() => downloadFile(file)}>
            Download
          </button>
        </span>
      </figcaption>
      <pre>
        <code>{file.content}</code>
      </pre>
    </figure>
  );
}

function ChatBubble({ message, reply, plan, children }: {
  message: ChatMessage; reply?: MessageReply; plan?: Plan; children?: ReactNode;
}) {
  const isUser = message.role === "user";

  return (
    <article className={`message-row ${isUser ? "message-row-user" : ""}`}>
      <div className={`avatar ${isUser ? "avatar-user" : ""}`} aria-hidden="true">
        {isUser ? "You" : "IP"}
      </div>
      <div className="message-content">
        <div className="message-meta">
          <strong>{isUser ? "You" : "InfraPilot"}</strong>
          {!isUser && reply && <span className="response-type">{reply.type.replace("_", " ")}</span>}
        </div>
        <div className="bubble">
          <p>{message.content}</p>
          {reply?.questions && reply.questions.length > 0 && (
            <ul className="question-list">
              {reply.questions.map((question) => (
                <li key={question.slot}>
                  {question.question}
                  {question.options.length > 0 && (
                    <span className="option-hint"> Options: {question.options.join(", ")}</span>
                  )}
                </li>
              ))}
            </ul>
          )}
          {!isUser && reply?.type === "ready" && Object.keys(reply.params).length > 0 && (
            <dl className="params-list">
              {Object.entries(reply.params).map(([key, value]) => (
                <div key={key}>
                  <dt>{key.replace(/_/g, " ")}</dt>
                  <dd>{String(value)}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>
        {!isUser && message.files?.map((file) => <FileBlock file={file} key={file.path} />)}
        {!isUser && message.files && message.files.length > 0 && (
          <div className="download-all">
            <button type="button" className="copy-button" onClick={() => downloadAll(message, plan)}>
              Download all (.zip)
            </button>
            <span>Every file at its path, plus a README with the setup steps. Unzip it into your repo.</span>
          </div>
        )}
        {children}
        {!isUser && message.citations.length > 0 && (
          <div className="citations" aria-label="Sources">
            {message.citations.map((citation) => (
              <a
                className="citation"
                href={citation.url}
                key={`${citation.n}-${citation.chunk_id}`}
                target="_blank"
                rel="noreferrer"
                title={citation.url}
              >
                <span>[{citation.n}]</span> {citation.title}
                <span aria-hidden="true"> ↗</span>
              </a>
            ))}
          </div>
        )}
      </div>
    </article>
  );
}

export default function App() {
  const [user, setUser] = useState<{ username: string } | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [latestReply, setLatestReply] = useState<MessageReply | null>(null);
  const [draft, setDraft] = useState("");
  const [loadingSession, setLoadingSession] = useState(true);
  const [sending, setSending] = useState(false);
  const [pendingMessage, setPendingMessage] = useState<ChatMessage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const transcriptRef = useRef<HTMLElement>(null);
  const sendIdRef = useRef(0);
  const [view, setView] = useState<"chat" | "deploys" | "setup">("chat");
  const [conns, setConns] = useState<Connections | null>(null);
  const [repos, setRepos] = useState<Repo[]>([]);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [setupNotice, setSetupNotice] = useState<string | null>(null);
  const [plans, setPlans] = useState<Record<string, Plan>>({});
  const [requests, setRequests] = useState<DeployRequest[]>([]);
  const [requestsLoading, setRequestsLoading] = useState(false);
  const [requestsError, setRequestsError] = useState<string | null>(null);

  const upsertRequest = useCallback((updated: DeployRequest) => {
    setRequests((current) => {
      const rest = current.filter((r) => r.id !== updated.id);
      return [updated, ...rest].sort((a, b) => b.created_at.localeCompare(a.created_at));
    });
  }, []);

  const loadRequests = useCallback(async () => {
    setRequestsLoading(true);
    try {
      setRequests(await deploys.list());
      setRequestsError(null);
    } catch (err) {
      setRequestsError(err instanceof Error ? err.message : "Couldn't load your deploys.");
    } finally {
      setRequestsLoading(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;

    async function initialize() {
      if (!authConfigured) {
        setError("Cognito is not configured. Deploy with CDK, or set the VITE_COGNITO_ settings for local development.");
        setAuthLoading(false);
        setLoadingSession(false);
        return;
      }

      try {
        const signedInUser = await currentUser();
        if (cancelled) return;
        setUser({ username: signedInUser.username });

        const savedId = window.sessionStorage.getItem(SESSION_KEY);
        if (savedId) {
          try {
            const session = await getSession(savedId);
            if (!cancelled) {
              setSessionId(session.id);
              setMessages(session.messages);
            }
            return;
          } catch (err) {
            if (!(err instanceof ApiError) || err.status !== 404) throw err;
            window.sessionStorage.removeItem(SESSION_KEY);
          }
        }

        const session = await createSession();
        if (!cancelled) {
          setSessionId(session.id);
          window.sessionStorage.setItem(SESSION_KEY, session.id);
        }
      } catch (err) {
        if (!cancelled) {
          const message = err instanceof Error ? err.message : "Could not start a chat session.";
          if (message.toLowerCase().includes("not authenticated") ||
              message.toLowerCase().includes("user needs to be authenticated")) {
            setUser(null);
          } else {
            setError(message);
          }
        }
      } finally {
        if (!cancelled) {
          setAuthLoading(false);
          setLoadingSession(false);
        }
      }
    }

    // Login may finish after the initial authentication check. Runs one at a time, so a
    // second run finds the saved session instead of creating another one.
    let pending = Promise.resolve();
    const run = () => {
      pending = pending.then(initialize);
    };
    const stopListening = Hub.listen("auth", ({ payload }) => {
      if (payload.event === "signedIn") run();
    });
    run();
    return () => {
      stopListening();
      cancelled = true;
    };
  }, []);

  const loadRepos = useCallback(async (c: Connections) => {
    setConns(c);
    try {
      setRepos(c.github ? await connections.repos() : []);
    } catch (err) {
      setSetupError(err instanceof Error ? err.message : "Couldn't load your repos.");
    }
  }, []);

  // Connections: finish a GitHub install we just came back from, then show Setup until the user
  // has connected GitHub or chosen to skip it.
  useEffect(() => {
    if (!user) return;
    let cancelled = false;
    (async () => {
      const callback = takeGitHubCallback();
      try {
        const c = callback ? await connections.finishGitHub(callback.code, callback.state) : await connections.get();
        if (cancelled) return;
        if (c.install_url) {
          window.location.assign(c.install_url); // signed in, now install it; GitHub sends them back
          return;
        }
        await loadRepos(c);
        if (callback && c.github) setSetupNotice(`GitHub is connected as @${c.github.login}. Pick a repo below to start.`);
        if (callback || (!c.github && !setupSkipped())) setView("setup");
      } catch (err) {
        if (cancelled) return;
        setSetupError(err instanceof Error ? err.message : "Couldn't load your connections.");
        if (callback) setView("setup");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [user, loadRepos]);

  // Coming back to this tab (e.g. after choosing repos on GitHub in another one) refreshes the
  // connection and the repo list, since GitHub doesn't always send people back here.
  useEffect(() => {
    if (!user || view !== "setup") return;
    const refresh = () => {
      if (document.visibilityState !== "visible") return;
      connections.get().then(loadRepos).catch(() => undefined);
    };
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [user, view, loadRepos]);

  // Each reply's deploy (if any) comes from the user's history, so it survives a page reload.
  useEffect(() => {
    if (user) void loadRequests();
  }, [user, loadRequests]);

  useEffect(() => {
    transcriptRef.current?.scrollTo({
      top: transcriptRef.current.scrollHeight,
      behavior: "smooth",
    });
  }, [messages, sending]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (await send(draft.trim())) setDraft("");
  }

  async function send(content: string): Promise<boolean> {
    if (!content || !sessionId || sending) return false;

    setSending(true);
    setError(null);
    const sendId = ++sendIdRef.current;
    const userMessage: ChatMessage = {
      id: `user-${Date.now()}`,
      role: "user",
      content,
      created_at: new Date().toISOString(),
      citations: [],
    };
    setPendingMessage(userMessage);
    try {
      const reply = await sendMessage(sessionId, content);
      if (sendId !== sendIdRef.current) return false;
      setMessages((current) => [...current, userMessage, reply.message]);
      setLatestReply(reply);
      if (reply.plan) setPlans((current) => ({ ...current, [reply.message.id]: reply.plan as Plan }));
      if (reply.type === "teardown") void loadRequests(); // the card starts showing the teardown
      return true;
    } catch (err) {
      if (sendId !== sendIdRef.current) return false;
      setError(err instanceof Error ? err.message : "Your message could not be sent.");
      return false;
    } finally {
      if (sendId === sendIdRef.current) {
        setPendingMessage(null);
        setSending(false);
      }
    }
  }

  function redoPlan(feedback: string) {
    setView("chat");
    void send(`Please change the plan: ${feedback}`);
  }

  async function handleSignIn() {
    setError(null);
    try {
      await beginSignIn();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start Cognito sign-in.");
    }
  }

  async function handleSignOut() {
    try {
      await beginSignOut();
      sendIdRef.current += 1;
      setPendingMessage(null);
      setSending(false);
      setDraft("");
      window.sessionStorage.removeItem(SESSION_KEY);
      setSessionId(null);
      setMessages([]);
      setRequests([]);
      setPlans({});
      setView("chat");
      setUser(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not sign out.");
    }
  }

  const ready = Boolean(user) && !loadingSession && Boolean(sessionId);
  const signedIn = Boolean(user);

  return (
    <main className="app-shell">
      <header className="topbar">
        <a className="brand" href="/" aria-label="InfraPilot home">
          <span className="brand-mark" aria-hidden="true">I</span>
          <span>InfraPilot</span>
        </a>
        <div className="topbar-actions">
          {signedIn ? (
            <>
              <nav className="view-switch" aria-label="Views">
                <button type="button" aria-pressed={view === "setup"} onClick={() => setView("setup")}>Setup</button>
                <button type="button" aria-pressed={view === "chat"} onClick={() => setView("chat")}>Chat</button>
                <button
                  type="button"
                  aria-pressed={view === "deploys"}
                  onClick={() => {
                    setView("deploys");
                    void loadRequests();
                  }}
                >
                  Deploys
                </button>
              </nav>
              <span className="topbar-label">{user?.username}</span>
              <button className="auth-button" type="button" onClick={() => void handleSignOut()}>
                Sign out
              </button>
            </>
          ) : (
            <button
              className="auth-button"
              type="button"
              onClick={() => void handleSignIn()}
              disabled={!authConfigured || authLoading}
            >
              {authLoading ? "Checking sign-in…" : "Sign in"}
            </button>
          )}
        </div>
      </header>

      {view === "setup" && signedIn ? (
        <section className="chat-panel" aria-label="Setup">
          <div className="chat-heading">
            <div>
              <p className="eyebrow">GET STARTED</p>
              <h1>Connect InfraPilot to your work</h1>
              <p className="subtitle">Three steps, and InfraPilot writes files for your own repos.</p>
            </div>
          </div>
          <section className="transcript">
            <Setup
              conns={conns}
              repos={repos}
              error={setupError}
              notice={setupNotice}
              onChange={(c) => void loadRepos(c)}
              onStart={(text) => {
                setView("chat");
                void send(text);
              }}
              onSkip={() => setView("chat")}
            />
          </section>
        </section>
      ) : view === "deploys" && signedIn ? (
        <section className="chat-panel" aria-label="Deploys">
          <div className="chat-heading">
            <div>
              <p className="eyebrow">DEPLOYS AND RESOURCES</p>
              <h1>Your deploys</h1>
              <p className="subtitle">
                What you deployed to your AWS account (kept until you delete it) and to sandboxes (deleted after 4 hours).
              </p>
            </div>
          </div>
          <section className="transcript">
            <History requests={requests} loading={requestsLoading && !requests.length} error={requestsError}
                     onChange={upsertRequest} />
          </section>
        </section>
      ) : (
      <section className="chat-panel" aria-label="Chat">
        <div className="chat-heading">
          <div>
            <p className="eyebrow">YOUR DEVOPS COPILOT</p>
            <h1>What are you building?</h1>
            <p className="subtitle">
              Ask about AWS, CI/CD, or get help planning an infrastructure setup.
            </p>
          </div>
          <span className="status-pill"><span /> Documentation Q&amp;A</span>
        </div>

        <section className="transcript" aria-live="polite" ref={transcriptRef}>
          {!authConfigured ? (
            <div className="system-note">Configure the Cognito app settings to enable sign-in.</div>
          ) : authLoading ? (
            <div className="system-note">Checking your sign-in…</div>
          ) : !signedIn ? (
            <div className="welcome-card">
              <div className="welcome-icon" aria-hidden="true">I</div>
              <h2>Sign in to InfraPilot</h2>
              <p>Use your InfraPilot account to start a private chat session.</p>
              <button className="send-button" type="button" onClick={() => void handleSignIn()}>
                Continue to sign in
              </button>
            </div>
          ) : loadingSession ? (
            <div className="system-note">Starting your chat…</div>
          ) : messages.length === 0 && !sending ? (
            <div className="welcome-card">
              <div className="welcome-icon" aria-hidden="true">✦</div>
              <h2>Hi, I’m InfraPilot.</h2>
              <p>
                I can answer questions using infrastructure documentation or help gather
                details for a setup request.
              </p>
              <div className="suggestions" aria-label="Example questions">
                <button type="button" onClick={() => setDraft("How do I cache npm dependencies in GitHub Actions?")}>
                  How do I cache npm in GitHub Actions?
                </button>
                <button type="button" onClick={() => setDraft("Help me create a Dockerfile for my Node app")}>
                  Help me create a Dockerfile
                </button>
              </div>
            </div>
          ) : (
            messages.map((message, index) => (
              <ChatBubble
                key={message.id}
                message={message}
                plan={plans[message.id]}
                reply={message.role === "assistant" && index === messages.length - 1 ? latestReply ?? undefined : undefined}
              >
                {sessionId && message.role === "assistant" && hasTemplate(message) && (
                  <DeployPanel
                    sessionId={sessionId}
                    message={message}
                    plan={plans[message.id]}
                    awsAccount={conns?.aws?.account_id}
                    request={requests.find((r) => r.message_id === message.id && r.session_id === sessionId)}
                    onChange={upsertRequest}
                    onFeedback={redoPlan}
                  />
                )}
                {sessionId && message.role === "assistant" &&
                  (hasWorkflow(message) || (conns?.github && (message.files?.length ?? 0) > 0)) && (
                  <PullRequestPanel sessionId={sessionId} message={message} repos={conns?.github ? repos : []}
                                    sampleAllowed={hasWorkflow(message)} />
                )}
              </ChatBubble>
            ))
          )}
          {pendingMessage && <ChatBubble message={pendingMessage} />}
          {sending && (
            <div className="assistant-loading" role="status">
              <span className="typing-dots"><i /><i /><i /></span>
              <span>Working on your request… This may take a few minutes.</span>
            </div>
          )}
        </section>

        <div className="composer-area">
          {error && (
            <div className="error-banner" role="alert">
              <span>{error}</span>
              <button type="button" onClick={() => setError(null)} aria-label="Dismiss error">×</button>
            </div>
          )}
          <form className="composer" onSubmit={handleSubmit}>
            <label className="sr-only" htmlFor="message-input">Your message</label>
            <textarea
              id="message-input"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  event.currentTarget.form?.requestSubmit();
                }
              }}
              placeholder="Ask a question or describe what you want to set up…"
              maxLength={8000}
              rows={2}
              disabled={!ready || sending}
            />
            <div className="composer-footer">
              <span>Enter to send · Shift + Enter for a new line</span>
              <button className="send-button" type="submit" disabled={!ready || sending || !draft.trim()}>
                {sending ? "Working…" : "Send"}
                <span aria-hidden="true">↑</span>
              </button>
            </div>
          </form>
          <p className="disclaimer">
            Answers are grounded in the collected docs. Verify important changes before applying them.
          </p>
        </div>
      </section>
      )}

      <footer className="page-footer">
        <span>InfraPilot</span>
        <span>
          {sessionId ? `Session ${sessionId.slice(0, 8)}` : signedIn ? `API: ${apiUrl()}` : ""}
        </span>
      </footer>
    </main>
  );
}
