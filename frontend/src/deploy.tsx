// Deploy a generated plan to a sandbox (plan step 6): the plan card with Approve / Reject, the
// live log while it deploys, the result with its links, the Tear down button and a countdown to
// automatic deletion, and the history of the user's deploys.
import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { MOVING_STATUSES, deploys, pullRequests } from "./api";
import type { ChatMessage, DeployRequest, Plan, PullRequest, Repo, RequestStatus, StackEvent } from "./api";
import { saveRepo, savedRepo } from "./onboarding";
import { INTENT_NAME, Icon, intentIcon } from "./icons";

const POLL_MS = 2000;

const STATUS_LABEL: Record<RequestStatus, string> = {
  pending: "Waiting for approval",
  rejected: "Rejected",
  previewing: "Previewing",
  review: "Review the changes",
  deploying: "Deploying",
  deployed: "Live",
  failed: "Failed",
  tearing_down: "Tearing down",
  torn_down: "Deleted",
};

/** A reply can go to a sandbox only if it has a CloudFormation template (the API checks the rest). */
export function hasTemplate(message: ChatMessage): boolean {
  return (message.files ?? []).some(
    (f) => /\.ya?ml$/.test(f.path) && f.content.includes("AWSTemplateFormatVersion"),
  );
}

/** A container plan with an ECS service: the sandbox builds an image and runs a Fargate task. */
function runsContainer(message: ChatMessage): boolean {
  return (message.files ?? []).some((f) => f.content.includes("AWS::ECS::Service"));
}

/** A GitHub Actions workflow can be opened as a pull request in the team sample repo. */
export function hasWorkflow(message: ChatMessage): boolean {
  const files = message.files ?? [];
  return files.length > 0 && files.every((f) => /^\.github\/workflows\/[^/]+\.ya?ml$/.test(f.path));
}

function message(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback;
}

function size(bytes: number): string {
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 2 ** 20).toFixed(1)} MB`;
}

/** On a bucket or queue live in the user's account: put a file in it, or send it a test message. */
function ResourceActions({ request }: { request: DeployRequest }) {
  const [working, setWorking] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [text, setText] = useState("Hello from InfraPilot");
  const bucket = request.intent === "create_s3_bucket" && request.outputs.BucketName;
  const queue = request.intent === "create_sqs_queue" && request.outputs.QueueUrl;
  if (!bucket && !queue) return null;

  async function run(action: () => Promise<string>) {
    setWorking(true);
    setError(null);
    setResult(null);
    try {
      setResult(await action());
    } catch (err) {
      setError(message(err, "That didn't work. Try again."));
    } finally {
      setWorking(false);
    }
  }

  return (
    <div className="deploy-resource-actions">
      {bucket && (
        <label className="auth-button deploy-file-button">
          {working ? "Uploading…" : "Upload a file"}
          <input
            type="file"
            hidden
            disabled={working}
            onChange={(e) => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (file) {
                void run(async () => {
                  const up = await deploys.uploadToBucket(request.id, file);
                  return `Uploaded ${size(up.size)} to ${up.uri}`;
                });
              }
            }}
          />
        </label>
      )}
      {queue && (
        <div className="deploy-message-row">
          <input
            className="deploy-message-input"
            aria-label="Test message"
            maxLength={2000}
            value={text}
            onChange={(e) => setText(e.target.value)}
          />
          <button className="auth-button" type="button" disabled={working || !text.trim()}
                  onClick={() => void run(async () => {
                    const sent = await deploys.sendTestMessage(request.id, text.trim());
                    return `Sent to ${sent.queue} (message ${sent.message_id.slice(0, 8)}…)`;
                  })}>
            {working ? "Sending…" : "Send a test message"}
          </button>
        </div>
      )}
      {result && <p className="deploy-muted">{result}</p>}
      {error && <p className="deploy-inline-error">{error}</p>}
    </div>
  );
}

/** Optional for a static site: the user's built site (a zip of dist/ or build/) instead of the sample page. */
function SiteUpload({ request, busy, onChange }: { request: DeployRequest; busy: boolean; onChange: (r: DeployRequest) => void }) {
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);

  async function upload(file: File | undefined) {
    if (!file) return;
    setUploading(true);
    setError(null);
    try {
      onChange(await deploys.uploadSite(request.id, file));
    } catch (err) {
      setError(message(err, "The upload didn't work. Try again."));
      try {
        onChange(await deploys.get(request.id)); // a refused zip clears the earlier one
      } catch {
        // Keep what's shown.
      }
    } finally {
      setUploading(false);
      if (input.current) input.current.value = "";
    }
  }

  return (
    <div className="deploy-upload">
      <label htmlFor={`site-${request.id}`}>Your site</label>
      {request.build_repo && !request.site_files ? (
        <p className="deploy-build">
          <Icon name="githubactions" size={14} /> InfraPilot builds <strong>{request.build_repo}</strong> in your AWS
          account and publishes it (CodeBuild, about 1¢ a build, billed to your account). Or upload a zip of your
          build below to use that instead.
        </p>
      ) : (
        <p className="deploy-muted">
          {request.site_files
            ? `Deploying your site: ${request.site_files} files, ${size(request.site_bytes ?? 0)}.`
            : "Without a zip, a sample page is deployed. Zip your built site (the dist/ or build/ folder, with index.html), up to 20 MB."}
        </p>
      )}
      <input
        ref={input}
        id={`site-${request.id}`}
        type="file"
        accept=".zip,application/zip"
        disabled={busy || uploading}
        onChange={(e) => void upload(e.target.files?.[0])}
      />
      {uploading && <span className="deploy-muted"> Uploading and checking…</span>}
      {error && <p className="deploy-inline-error" role="alert">{error}</p>}
    </div>
  );
}

export function StatusBadge({ status }: { status: RequestStatus }) {
  return <span className={`deploy-status deploy-status-${status}`}>{STATUS_LABEL[status]}</span>;
}

/** "3 h 12 min left", updated every 30 s. */
function Countdown({ to }: { to: string }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  const minutes = Math.max(0, Math.round((new Date(to).getTime() - now) / 60_000));
  if (minutes === 0) return <span>Deleting automatically soon</span>;
  const text = minutes >= 60 ? `${Math.floor(minutes / 60)} h ${minutes % 60} min` : `${minutes} min`;
  return <span title={new Date(to).toLocaleString()}>Deleted automatically in {text}</span>;
}

/** The stack's events, oldest first; checks for new ones every 2 s while `live`. */
function LiveLog({ requestId, live }: { requestId: string; live: boolean }) {
  const [events, setEvents] = useState<StackEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const next = useRef<string | null>(null);
  const box = useRef<HTMLOListElement>(null);

  useEffect(() => {
    let stopped = false;
    let timer: number | undefined;
    async function load() {
      try {
        const logs = await deploys.logs(requestId, next.current);
        if (stopped) return;
        next.current = logs.next;
        if (logs.events.length) setEvents((current) => [...current, ...logs.events]);
        setError(null);
      } catch (err) {
        if (!stopped) setError(message(err, "Couldn't load the log."));
      }
      if (!stopped && live) timer = window.setTimeout(load, POLL_MS);
    }
    void load();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [requestId, live]);

  useEffect(() => {
    box.current?.scrollTo({ top: box.current.scrollHeight });
  }, [events]);

  return (
    <div className="deploy-log">
      <div className="deploy-log-title">
        {live ? "Live log" : "Log"}
        {live && <span className="typing-dots" aria-hidden="true"><i /><i /><i /></span>}
      </div>
      {error && <p className="deploy-inline-error">{error}</p>}
      {events.length === 0 && !error ? (
        <p className="deploy-muted">{live ? "Waiting for CloudFormation to start…" : "No log yet."}</p>
      ) : (
        <ol ref={box}>
          {events.map((e) => (
            <li key={e.id} className={e.status.endsWith("_FAILED") ? "deploy-log-failed" : undefined}>
              <time>{new Date(e.at).toLocaleTimeString()}</time>
              <span className="deploy-log-resource">{e.resource}</span>
              <span>{e.status.replace(/_/g, " ").toLowerCase()}</span>
              {e.reason && <span className="deploy-log-reason">{e.reason}</span>}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

function Outputs({ outputs }: { outputs: Record<string, string> }) {
  // Links (site URL, function URL) first: they're what the user came for.
  const isLink = (value: string) => /^https?:\/\//.test(value);
  const entries = Object.entries(outputs).sort(([, a], [, b]) => Number(isLink(b)) - Number(isLink(a)));
  if (!entries.length) return null;
  return (
    <dl className="deploy-outputs">
      {entries.map(([key, value]) => (
        <div key={key}>
          <dt>{key.replace(/([a-z])([A-Z])/g, "$1 $2")}</dt>
          <dd>
            {isLink(value) ? (
              <a href={value} target="_blank" rel="noreferrer">
                {value} <span aria-hidden="true">↗</span>
              </a>
            ) : (
              <code>{value}</code>
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}

type CardProps = {
  request: DeployRequest;
  plan?: Plan;
  onChange: (request: DeployRequest) => void;
  /** Ask the chat to redo the plan with this feedback. */
  onFeedback?: (feedback: string) => void;
};

/** One deploy request, from approval to deletion. Keeps itself up to date while it's moving. */
export function RequestCard({ request, plan, onChange, onFeedback }: CardProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [rejecting, setRejecting] = useState(false);
  const [feedback, setFeedback] = useState("");
  const moving = MOVING_STATUSES.includes(request.status);

  useEffect(() => {
    if (!moving) return;
    let stopped = false;
    const timer = window.setInterval(async () => {
      try {
        const latest = await deploys.get(request.id);
        if (!stopped && (latest.status !== request.status || latest.updated_at !== request.updated_at)) {
          onChange(latest);
        }
      } catch {
        // Try again on the next tick.
      }
    }, POLL_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [request.id, request.status, request.updated_at, moving, onChange]);

  async function act(run: () => Promise<DeployRequest>) {
    setBusy(true);
    setError(null);
    try {
      onChange(await run());
    } catch (err) {
      setError(message(err, "That didn't work. Try again."));
    } finally {
      setBusy(false);
    }
  }

  async function reject() {
    const text = feedback.trim();
    await act(() => deploys.reject(request.id, text || undefined));
    setRejecting(false);
    if (text) onFeedback?.(text);
  }

  const { status } = request;
  const account = request.target === "account";
  const showLog = status !== "pending" && status !== "rejected";
  const [confirmDelete, setConfirmDelete] = useState(false);

  return (
    <section className={`deploy-card deploy-card-${status}`} aria-label={account ? "Deploy to your AWS account" : "Sandbox deploy"}>
      <header className="deploy-card-head">
        <ServiceIcon intent={request.intent} />
        <div className="deploy-card-title">
          <strong>
            <Icon name={account ? "aws" : "sandbox"} size={14} />
            {account ? `Your AWS account ${request.account_id ?? ""}` : "Sandbox deploy"}
          </strong>
          <code className="deploy-stack">{request.stack_name}</code>
        </div>
        <StatusBadge status={status} />
      </header>

      {status === "pending" && (
        <>
          {account ? (
            <p>
              This creates the template's resources in your AWS account as the stack <code>{request.stack_name}</code>.
              First InfraPilot shows you exactly what will be created; nothing changes until you approve it. It stays
              until you delete it, and AWS bills your account for what it uses.
            </p>
          ) : (
            <p>
              This creates the template's resources in InfraPilot's sandbox AWS account, uploads your site or a
              sample page or function, and deletes everything automatically after 4 hours. You can have one sandbox at a time.
            </p>
          )}
          {plan?.estimated_cost_note && <p className="deploy-cost">{plan.estimated_cost_note}</p>}
          {plan && plan.validations.length > 0 && (
            <ul className="deploy-checks" aria-label="Checks">
              {plan.validations.map((v) => (
                <li key={v.tool} className={`deploy-check-${v.status}`} title={v.findings.join("\n")}>
                  {v.status === "pass" ? "✓" : v.status === "fail" ? "✕" : "–"} {v.tool}
                </li>
              ))}
            </ul>
          )}
          {request.intent === "deploy_static_site" && (
            <SiteUpload request={request} busy={busy} onChange={onChange} />
          )}
          {rejecting ? (
            <div className="deploy-feedback">
              <label htmlFor={`feedback-${request.id}`}>What should change? (optional)</label>
              <textarea
                id={`feedback-${request.id}`}
                value={feedback}
                onChange={(e) => setFeedback(e.target.value)}
                maxLength={2000}
                rows={2}
                placeholder="For example: use a custom domain, or turn off SPA routing"
              />
              <div className="deploy-actions">
                <button className="send-button" type="button" disabled={busy} onClick={() => void reject()}>
                  {feedback.trim() ? "Reject and redo the plan" : "Reject"}
                </button>
                <button className="auth-button" type="button" disabled={busy} onClick={() => setRejecting(false)}>
                  Back
                </button>
              </div>
            </div>
          ) : (
            <div className="deploy-actions">
              <button
                className="send-button"
                type="button"
                disabled={busy}
                onClick={() => void act(() => deploys.approve(request.id))}
              >
                {busy ? "Starting…" : account ? "Preview the changes" : "Approve and deploy"}
              </button>
              <button className="auth-button" type="button" disabled={busy} onClick={() => setRejecting(true)}>
                Reject
              </button>
            </div>
          )}
        </>
      )}

      {status === "previewing" && (
        <p className="deploy-muted">CloudFormation is working out what this will create in your account…</p>
      )}

      {request.build_note && ["previewing", "review", "deploying", "deployed"].includes(status) && (
        <p className="deploy-note">{request.build_note}</p>
      )}

      {status === "deploying" && request.build_id && (
        <p className="deploy-build">
          <Icon name="githubactions" size={14} /> Building <strong>{request.build_repo}</strong> in your AWS account
          and uploading it. This usually takes 2 to 4 minutes…
        </p>
      )}

      {status === "review" && (
        <>
          <p>
            This is exactly what will happen in account <strong>{request.account_id}</strong>. Nothing has been
            created yet.
            {request.build_repo && !request.build_note
              ? ` Once it's created, InfraPilot builds ${request.build_repo} there and publishes it.`
              : ""}
          </p>
          <table className="deploy-changes">
            <thead>
              <tr><th>Change</th><th>Resource</th><th>Type</th></tr>
            </thead>
            <tbody>
              {(request.changes ?? []).map((c) => (
                <tr key={c.resource} className={`deploy-change-${c.action?.toLowerCase()}`}>
                  <td>{c.action}{c.replacement === "True" ? " (replaced)" : ""}</td>
                  <td><code>{c.resource}</code></td>
                  <td>{c.type.replace(/^AWS::/, "").replace("::", " ")}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="deploy-actions">
            <button className="send-button" type="button" disabled={busy}
                    onClick={() => void act(() => deploys.approve(request.id))}>
              {busy ? "Starting…" : "Approve and deploy"}
            </button>
            <button className="auth-button" type="button" disabled={busy}
                    onClick={() => void act(() => deploys.reject(request.id))}>
              Cancel
            </button>
          </div>
        </>
      )}

      {status === "rejected" && (
        <p className="deploy-muted">
          Not deployed.{request.feedback ? ` Your feedback: “${request.feedback}”` : ""}
        </p>
      )}

      {status === "deployed" && (
        <>
          <p>{account ? "Live in your AWS account." : "Your sandbox is live."}</p>
          <Outputs outputs={request.outputs} />
          {account && <ResourceActions request={request} />}
        </>
      )}

      {status === "failed" && (
        <p className="deploy-inline-error">{request.error ?? "The deploy failed."}</p>
      )}

      {status === "torn_down" && (
        <p className="deploy-muted">
          {account ? "The stack and everything in it was deleted from your account." : "The sandbox and everything in it was deleted."}
        </p>
      )}

      {account && (status === "deployed" || status === "failed") && (
        <div className="deploy-actions">
          {confirmDelete ? (
            <>
              <button className="auth-button deploy-danger" type="button" disabled={busy}
                      onClick={() => void act(() => deploys.teardown(request.id))}>
                {busy ? "Starting…" : "Yes, delete it and its data"}
              </button>
              <button className="auth-button" type="button" disabled={busy} onClick={() => setConfirmDelete(false)}>
                Keep it
              </button>
              <span className="deploy-muted">Files in its buckets are deleted too. This can't be undone.</span>
            </>
          ) : (
            <button className="auth-button deploy-danger" type="button" disabled={busy}
                    onClick={() => setConfirmDelete(true)}>
              Delete from my account
            </button>
          )}
        </div>
      )}

      {!account && (status === "deployed" || status === "failed") && (
        <div className="deploy-actions">
          <button
            className="auth-button deploy-danger"
            type="button"
            disabled={busy}
            onClick={() => void act(() => deploys.teardown(request.id))}
          >
            {busy ? "Starting…" : "Tear down now"}
          </button>
          {request.teardown_at && <span className="deploy-muted"><Countdown to={request.teardown_at} /></span>}
        </div>
      )}

      {error && <p className="deploy-inline-error" role="alert">{error}</p>}
      {showLog && <LiveLog requestId={request.id} live={moving} />}
    </section>
  );
}

/** The service a deploy is about, as a tile, with its name for screen readers and on hover. */
function ServiceIcon({ intent }: { intent: string }) {
  const name = intentIcon(intent);
  if (!name) return null;
  return (
    <span className="service-icon" title={INTENT_NAME[intent]}>
      <Icon name={name} size={26} />
    </span>
  );
}

/** A short explanation that appears above its button on hover or keyboard focus. */
function Tip({ text, className, children }: { text: string; className?: string; children: ReactNode }) {
  return (
    <span className={`tip ${className ?? ""}`} data-tip={text}>
      {children}
    </span>
  );
}

type ActionsProps = {
  sessionId: string;
  message: ChatMessage;
  plan?: Plan;
  /** The user's connected AWS account, if any: offers "Deploy to my AWS account" first. */
  awsAccount?: string;
  /** The reply's deploy request, if it has one. */
  request?: DeployRequest;
  onChange: (request: DeployRequest) => void;
  onFeedback: (feedback: string) => void;
  /** Repos a pull request can go to, or null when this reply can't be opened as one. */
  repos: Repo[] | null;
  /** The team sample repo is also offered (workflow-only replies). */
  sampleAllowed: boolean;
  onDownload: () => void;
};

/**
 * Everything the user can do with a reply's files, in one row: deploy to their account (first),
 * try it in a sandbox, open a pull request, download. Hovering a button says what it does; the
 * deploy's card follows.
 */
export function ReplyActions({
  sessionId, message: reply, plan, awsAccount, request, onChange, onFeedback, repos, sampleAllowed, onDownload,
}: ActionsProps) {
  const [deploying, setDeploying] = useState<"sandbox" | "account" | null>(null);
  const [opening, setOpening] = useState(false);
  const [pr, setPr] = useState<PullRequest | null>(null);
  const [error, setError] = useState<string | null>(null);
  const saved = savedRepo();
  const [repo, setRepo] = useState<string>(() =>
    repos?.some((r) => r.full_name === saved) ? saved! : repos?.[0]?.full_name ?? "",
  );
  const canDeploy = hasTemplate(reply);
  const canStart = canDeploy && (!request || request.status === "rejected" || request.status === "torn_down");
  const own = !!repos && repos.length > 0 && repo !== "";

  async function deploy(target: "sandbox" | "account") {
    setDeploying(target);
    setError(null);
    try {
      onChange(await deploys.create(sessionId, reply.id, target));
    } catch (err) {
      // 422: this plan can't go there, and the API says why. 404: the plan has expired.
      setError(message(err, "Couldn't start a deploy."));
    } finally {
      setDeploying(null);
    }
  }

  async function openPr() {
    setOpening(true);
    setError(null);
    try {
      setPr(await pullRequests.open(sessionId, reply.id, own ? repo : undefined));
      if (own) saveRepo(repo);
    } catch (err) {
      setError(message(err, "Couldn't open the pull request."));
    } finally {
      setOpening(false);
    }
  }

  const tips = {
    account: `Shows every change for account ${awsAccount} first. Nothing happens until you approve.`,
    sandbox: runsContainer(reply)
      ? "A test deploy on ECS in InfraPilot's account, about 2¢ an hour. Deleted after 4 hours."
      : "A free test deploy in InfraPilot's account. Deleted after 4 hours.",
    pr: own ? `Adds these files to ${repo} on a new branch.` : "Adds this workflow to the team sample repo.",
    download: "A .zip with every file at its path, plus a README with the setup steps.",
  };

  return (
    <section className="reply-actions" aria-label="What to do with these files">
      <div className="action-row">
        {canStart && awsAccount && (
          <Tip text={tips.account}>
            <button className="send-button" type="button" disabled={deploying !== null} onClick={() => void deploy("account")}>
              <Icon name="aws" size={16} />
              {deploying === "account" ? "Checking the plan…" : "Deploy to my AWS account"}
            </button>
          </Tip>
        )}
        {canStart && (
          <Tip text={tips.sandbox}>
            <button className="auth-button" type="button" disabled={deploying !== null} onClick={() => void deploy("sandbox")}>
              <Icon name="sandbox" size={14} />
              {deploying === "sandbox" ? "Checking the plan…" : request ? "Sandbox again" : "Sandbox"}
            </button>
          </Tip>
        )}
        {repos && !pr && (
          <Tip text={tips.pr} className="action-group">
            <button className="auth-button" type="button" disabled={opening} onClick={() => void openPr()}>
              <Icon name="github" size={14} />
              {opening ? "Opening…" : repos.length > 0 ? "Open PR in" : "Open a pull request"}
            </button>
            {repos.length > 0 && (
              <select className="action-select" value={repo} aria-label="Repository for the pull request"
                      onChange={(e) => setRepo(e.target.value)}>
                {repos.map((r) => (
                  <option key={r.full_name} value={r.full_name}>{r.full_name.split("/").pop()}</option>
                ))}
                {sampleAllowed && <option value="">team sample repo</option>}
              </select>
            )}
          </Tip>
        )}
        {pr && (
          <a className="action-link" href={pr.url} target="_blank" rel="noreferrer">
            Pull request #{pr.number} in {pr.repo} ↗
          </a>
        )}
        <Tip text={tips.download}>
          <button className="auth-button" type="button" onClick={onDownload}>
            <Icon name="download" size={14} />
            Download
          </button>
        </Tip>
      </div>
      {error && <p className="deploy-inline-error">{error}</p>}
      {request && <RequestCard request={request} plan={plan} onChange={onChange} onFeedback={onFeedback} />}
    </section>
  );
}

/** The user's deploys, newest first. */
export function History({
  requests,
  loading,
  error,
  onChange,
}: {
  requests: DeployRequest[];
  loading: boolean;
  error: string | null;
  onChange: (request: DeployRequest) => void;
}) {
  const [open, setOpen] = useState<string | null>(null);
  if (loading) return <div className="system-note">Loading your deploys…</div>;
  if (error) return <div className="system-note">{error}</div>;
  if (!requests.length) {
    return (
      <div className="welcome-card">
        <h2>No deploys yet</h2>
        <p>Ask InfraPilot to set up a static site or a Lambda function, then try it in a sandbox.</p>
      </div>
    );
  }
  return (
    <ul className="history-list">
      {requests.map((r) => (
        <li key={r.id}>
          <button
            type="button"
            className="history-row"
            aria-expanded={open === r.id}
            onClick={() => setOpen(open === r.id ? null : r.id)}
          >
            <ServiceIcon intent={r.intent} />
            <span className="history-summary">
              <strong>{r.summary || r.intent.replace(/_/g, " ")}</strong>
              <span className="deploy-muted">
                {new Date(r.created_at).toLocaleString()} · <code>{r.stack_name}</code>
              </span>
            </span>
            <StatusBadge status={r.status} />
          </button>
          {open === r.id && <RequestCard request={r} onChange={onChange} />}
        </li>
      ))}
    </ul>
  );
}
