import { accessToken } from "./auth";
import { config } from "./config";

function apiBase(): string {
  return (config.apiUrl ?? "").replace(/\/$/, "");
}
let pendingSession: Promise<{ id: string }> | null = null;

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export type Citation = {
  n: number;
  title: string;
  url: string;
  chunk_id: string;
};

export type GeneratedFile = {
  path: string;
  content: string;
  language: string;
};

export type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  created_at: string;
  citations: Citation[];
  refused?: boolean | null;
  files?: GeneratedFile[];
};

export type Question = {
  slot: string;
  question: string;
  options: string[];
};

export type ReplyType =
  | "answer"
  | "clarification"
  | "confirmation"
  | "ready"
  | "out_of_scope"
  | "teardown"
  | "resources";

export type Validation = {
  tool: string;
  status: "pass" | "fail" | "skipped";
  findings: string[];
};

export type Plan = {
  intent: string;
  summary: string;
  setup: string[];
  notes: string[];
  validations: Validation[];
  estimated_cost_note?: string | null;
};

export type MessageReply = {
  session_id: string;
  type: ReplyType;
  message: ChatMessage;
  intent: string;
  confidence: number;
  params: Record<string, unknown>;
  questions: Question[];
  standalone_question: string;
  plan?: Plan | null;
  model: string | null;
  latency_ms: number;
  cost_usd: number;
};

type Session = {
  id: string;
  messages: ChatMessage[];
};

type MessageJob = {
  id: string;
  status: "pending" | "running" | "complete" | "failed";
  result?: MessageReply;
  detail?: string;
};

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const base = apiBase();
  if (!base) {
    throw new Error("The chat API is not configured yet. Deploy with CDK, or set VITE_API_URL for local development.");
  }

  const token = await accessToken();
  const headers = new Headers(init?.headers);
  headers.set("Authorization", `Bearer ${token}`);

  let response: Response;
  try {
    response = await fetch(`${base}${path}`, { ...init, headers });
  } catch {
    throw new Error(
      `Could not reach the API at ${base}. Check that it is available and allows this website's origin in its CORS settings.`,
    );
  }

  if (!response.ok) {
    let reason = `Request failed (${response.status})`;
    try {
      const body = (await response.json()) as { detail?: string };
      if (body.detail) reason = body.detail;
    } catch {
      // Keep the HTTP status message if the response has no JSON body.
    }
    throw new ApiError(reason, response.status);
  }
  return response.json() as Promise<T>;
}

export async function getSession(id: string): Promise<Session> {
  return request<Session>(`/sessions/${encodeURIComponent(id)}`);
}

export function createSession(): Promise<{ id: string }> {
  if (!pendingSession) {
    pendingSession = request<{ id: string }>("/sessions", { method: "POST" }).finally(() => {
      pendingSession = null;
    });
  }
  return pendingSession;
}

export async function sendMessage(
  sessionId: string,
  content: string,
): Promise<MessageReply> {
  const path = `/sessions/${encodeURIComponent(sessionId)}`;
  const reply = await request<MessageReply | MessageJob>(
    `${path}/messages`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
    },
  );
  // Local development still returns a reply immediately; AWS returns a job ID.
  if ("message" in reply) return reply;
  const deadline = Date.now() + 610_000; // a burst can wait in the queue for a while
  while (Date.now() < deadline) {
    await new Promise((resolve) => window.setTimeout(resolve, 1500));
    const job = await request<MessageJob>(`${path}/jobs/${encodeURIComponent(reply.id)}`);
    if (job.status === "complete" && job.result) return job.result;
    if (job.status === "failed") throw new Error(job.detail || "Your message could not be processed.");
  }
  throw new Error("Processing took too long. Reload the conversation before retrying.");
}

// Deploy requests ---------------------------------------------------------------------------

export type RequestStatus =
  | "pending"
  | "rejected"
  | "previewing"
  | "review"
  | "deploying"
  | "deployed"
  | "failed"
  | "tearing_down"
  | "torn_down";

export type DeployRequest = {
  id: string;
  session_id: string;
  message_id: string;
  intent: string;
  summary: string;
  stack_name: string;
  status: RequestStatus;
  created_at: string;
  updated_at: string;
  deploy_started_at?: string | null;
  teardown_at?: string | null;
  outputs: Record<string, string>;
  error?: string | null;
  feedback?: string | null;
  /** The user's own site (a checked zip), if they uploaded one; otherwise a sample page is used. */
  site_files?: number | null;
  site_bytes?: number | null;
  /** Where it goes: a 4-hour sandbox, or the user's own connected AWS account. */
  target?: "sandbox" | "account";
  account_id?: string | null;
  /** The previewed changes (account deploys), shown before the user approves them. */
  changes?: { action: string; resource: string; type: string; replacement?: string | null }[];
  /** A static site built from this repo (owner/name) in the user's account, and the build doing it. */
  build_repo?: string | null;
  build_id?: string | null;
  /** Why the site isn't built from its repo after all (e.g. an older access stack). */
  build_note?: string | null;
};

/** Where to send a site zip: a form POST straight to S3 on AWS, a PUT to the local API in dev. */
export type UploadLink = { method: "POST" | "PUT"; url: string; fields: Record<string, string>; max_bytes: number };

export type BucketUpload = { url: string; fields: Record<string, string>; key: string; bucket: string; max_bytes: number };
export type UploadedFile = { bucket: string; key: string; size: number; uri: string };
export type SentMessage = { queue: string; message_id: string };

export type StackEvent = {
  id: string;
  at: string;
  resource: string;
  status: string;
  reason?: string | null;
};

export type Logs = { events: StackEvent[]; next: string | null };

/** Statuses that still have (or are about to have) a sandbox: the user can have one at a time. */
export const ACTIVE_STATUSES: RequestStatus[] = ["deploying", "deployed", "failed", "tearing_down"];

/** Statuses that change on their own, so the UI keeps checking. */
export const MOVING_STATUSES: RequestStatus[] = ["previewing", "deploying", "tearing_down"];

function post<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method: "POST",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

const req = (id: string) => `/requests/${encodeURIComponent(id)}`;

export interface PullRequest {
  url: string;
  number: number;
  repo: string;
  branch: string;
  existing: boolean;
}

/** Open a generated GitHub Actions workflow as a pull request in the team sample repo. */
export const pullRequests = {
  open: (sessionId: string, messageId: string, repo?: string) =>
    post<PullRequest>("/pull-requests", { session_id: sessionId, message_id: messageId, ...(repo ? { repo } : {}) }),
};

// Connections (GitHub App, later AWS) -------------------------------------------------------------

export type GitHubConnection = { login: string; installations: { id: number; account: string }[] };

export type AwsConnection = { account_id: string; role_arn: string };

export type Connections = {
  github: GitHubConnection | null;
  github_app: string | null;
  aws: AwsConnection | null;
  aws_available: boolean;
  install_url?: string; // signed in with GitHub, but the app isn't installed yet: go here next
};

export type Repo = { full_name: string; private: boolean; default_branch: string; installation_id: number };

export const connections = {
  get: () => request<Connections>("/connections"),
  startGitHub: () => post<{ install_url: string; authorize_url: string }>("/connections/github/start"),
  finishGitHub: (code: string, state: string) => post<Connections>("/connections/github", { code, state }),
  repos: () => request<Repo[]>("/connections/github/repos"),
  startAws: () => post<{ launch_url: string }>("/connections/aws/start"),
  finishAws: (roleArn: string) => post<Connections>("/connections/aws", { role_arn: roleArn }),
  disconnect: (kind: "github" | "aws") => request<Connections>(`/connections/${kind}`, { method: "DELETE" }),
};

export const deploys = {
  create: (sessionId: string, messageId: string, target: "sandbox" | "account" = "sandbox") =>
    post<DeployRequest>("/requests", { session_id: sessionId, message_id: messageId, target }),
  list: () => request<DeployRequest[]>("/requests"),
  get: (id: string) => request<DeployRequest>(req(id)),
  approve: (id: string) => post<DeployRequest>(`${req(id)}/approve`),
  reject: (id: string, feedback?: string) =>
    post<DeployRequest>(`${req(id)}/reject`, feedback ? { feedback } : {}),
  teardown: (id: string) => post<DeployRequest>(`${req(id)}/teardown`),
  /** Upload a built static site (zip) for a pending request, then have the API check it. */
  uploadSite: async (id: string, file: File): Promise<DeployRequest> => {
    const link = await post<UploadLink>(`${req(id)}/upload`);
    if (file.size > link.max_bytes) {
      throw new Error(`The zip is larger than ${Math.round(link.max_bytes / 2 ** 20)} MB.`);
    }
    let response: Response;
    try {
      if (link.method === "PUT") {
        // Local API: no sign-in there.
        response = await fetch(`${apiBase()}${link.url}`, { method: "PUT", body: file });
      } else {
        // Straight to S3 with the presigned fields. No Authorization header: the fields are the permission.
        const form = new FormData();
        Object.entries(link.fields).forEach(([k, v]) => form.append(k, v));
        form.append("file", file); // must be last
        response = await fetch(link.url, { method: "POST", body: form });
      }
    } catch {
      throw new Error("The upload didn't reach the server. Try again.");
    }
    if (!response.ok) throw new Error(`The upload failed (${response.status}). Try again.`);
    return post<DeployRequest>(`${req(id)}/upload/check`);
  },
  /** Put a file in the bucket this deploy made in the user's account: straight from the browser to S3. */
  uploadToBucket: async (id: string, file: File): Promise<UploadedFile> => {
    const link = await post<BucketUpload>(`${req(id)}/actions/upload`, { filename: file.name });
    if (file.size > link.max_bytes) {
      throw new Error(`The file is larger than ${Math.round(link.max_bytes / 2 ** 20)} MB.`);
    }
    const form = new FormData();
    Object.entries(link.fields).forEach(([k, v]) => form.append(k, v));
    form.append("file", file); // must be last
    try {
      // The user's bucket has no CORS rule for this site, so the answer can't be read here ("no-cors");
      // the check below asks S3 through InfraPilot whether the file arrived.
      await fetch(link.url, { method: "POST", body: form, mode: "no-cors" });
    } catch {
      throw new Error("The upload didn't reach S3. Try again.");
    }
    return post<UploadedFile>(`${req(id)}/actions/upload/check`, { key: link.key });
  },
  sendTestMessage: (id: string, body?: string) =>
    post<SentMessage>(`${req(id)}/actions/message`, body ? { body } : {}),
  logs: (id: string, next?: string | null) =>
    request<Logs>(`${req(id)}/logs${next ? `?next=${encodeURIComponent(next)}` : ""}`),
};

export function apiUrl(): string {
  return apiBase() || "not configured";
}
