import { useState } from "react";
import { connections } from "./api";
import type { Connections, Repo } from "./api";

// Where main.tsx keeps GitHub's ?code=…&state=… until the user's sign-in is ready.
export const GITHUB_CALLBACK_KEY = "infrapilot.githubCallback";
const SKIP_KEY = "infrapilot.setupSkipped";
const REPO_KEY = "infrapilot.repo";

function read(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Private windows can refuse storage; the choice just isn't remembered.
  }
}

export const setupSkipped = () => read(SKIP_KEY) === "1";
export const savedRepo = () => read(REPO_KEY);
export const saveRepo = (repo: string) => write(REPO_KEY, repo);

/** GitHub's values from the redirect, once; null when we didn't just come back from GitHub. */
export function takeGitHubCallback(): { code: string; state: string } | null {
  const raw = window.sessionStorage.getItem(GITHUB_CALLBACK_KEY);
  window.sessionStorage.removeItem(GITHUB_CALLBACK_KEY);
  try {
    return raw ? (JSON.parse(raw) as { code: string; state: string }) : null;
  } catch {
    return null;
  }
}

const IDEAS = [
  { label: "Add CI", text: (repo: string) => `Add a GitHub Actions CI workflow for github.com/${repo}` },
  { label: "Containerize it", text: (repo: string) => `Write a Dockerfile for github.com/${repo} and push it to ECR` },
  { label: "Host it as a website", text: (repo: string) => `Host github.com/${repo} as a static website on S3 and CloudFront` },
  { label: "Deploy it to Lambda", text: (repo: string) => `Deploy github.com/${repo} to AWS Lambda behind an HTTPS URL` },
];

function Step({ n, done, title, children }: { n: number; done: boolean; title: string; children: React.ReactNode }) {
  return (
    <li className={`setup-step ${done ? "setup-step-done" : ""}`}>
      <span className="setup-step-number" aria-hidden="true">{done ? "✓" : n}</span>
      <div>
        <h3>{title}</h3>
        {children}
      </div>
    </li>
  );
}

export function Setup({
  conns,
  repos,
  error,
  notice,
  onChange,
  onStart,
  onSkip,
}: {
  conns: Connections | null;
  repos: Repo[];
  error: string | null;
  notice: string | null;
  onChange: (c: Connections) => void;
  onStart: (message: string) => void;
  onSkip: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [repo, setRepo] = useState<string>(() => {
    const saved = savedRepo();
    return saved && repos.some((r) => r.full_name === saved) ? saved : "";
  });
  const github = conns?.github ?? null;
  const chosen = repo || (repos.length === 1 ? repos[0].full_name : "");

  // Sign in with GitHub first: GitHub always sends people back from sign-in, and if the app isn't
  // installed yet the API answers with the install page, which also sends them back.
  async function connectGitHub() {
    setBusy(true);
    setProblem(null);
    try {
      const links = await connections.startGitHub();
      window.location.assign(links.authorize_url);
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "Couldn't start connecting GitHub.");
      setBusy(false);
    }
  }

  async function disconnect() {
    setBusy(true);
    try {
      onChange(await connections.disconnect("github"));
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "Couldn't disconnect GitHub.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="setup">
      {notice && !problem && !error && <p className="setup-notice" role="status">{notice}</p>}
      <ol className="setup-steps">
        <Step n={1} done={Boolean(github)} title="Connect GitHub">
          {github ? (
            <>
              <p>
                Connected as <strong>@{github.login}</strong> on{" "}
                {github.installations.map((i) => i.account).join(", ")}. InfraPilot can read the repos you chose and open
                pull requests in them.
              </p>
              <div className="setup-actions">
                <a className="copy-button" href={`https://github.com/apps/${conns?.github_app}/installations/new`}
                   target="_blank" rel="noreferrer">
                  Choose repos on GitHub ↗
                </a>
                <button className="copy-button" type="button" disabled={busy} onClick={() => void disconnect()}>
                  Disconnect
                </button>
              </div>
            </>
          ) : (
            <>
              <p>
                Sign in with GitHub and install the InfraPilot app on the repos you want help with. It can read them
                (private ones too) and open pull requests with the files it writes. It never pushes to your main branch.
              </p>
              <div className="setup-actions">
                <button className="auth-button" type="button" disabled={busy || !conns?.github_app}
                        onClick={() => void connectGitHub()}>
                  {busy ? "Opening GitHub…" : "Connect GitHub"}
                </button>
              </div>
            </>
          )}
        </Step>

        <Step n={2} done={false} title="Connect your AWS account">
          <p className="deploy-muted">
            Coming next: one click creates a limited role in your AWS account, so InfraPilot can deploy there after you
            approve each change. Until then, plans can be tried in a free 4-hour sandbox.
          </p>
        </Step>

        <Step n={3} done={false} title="Pick a repo and start">
          {github && repos.length > 0 ? (
            <>
              <select className="setup-select" value={chosen} aria-label="Repository"
                      onChange={(e) => {
                        setRepo(e.target.value);
                        saveRepo(e.target.value);
                      }}>
                <option value="" disabled>Choose a repo…</option>
                {repos.map((r) => (
                  <option key={r.full_name} value={r.full_name}>
                    {r.full_name}{r.private ? " (private)" : ""}
                  </option>
                ))}
              </select>
              <div className="setup-actions">
                {IDEAS.map((idea) => (
                  <button key={idea.label} className="copy-button" type="button" disabled={!chosen}
                          onClick={() => {
                            saveRepo(chosen);
                            onStart(idea.text(chosen));
                          }}>
                    {idea.label}
                  </button>
                ))}
              </div>
              <p className="deploy-muted">
                InfraPilot reads the repo to fill in details like the language and port. Added repos on GitHub? They
                show up here when you come back to this tab.
              </p>
            </>
          ) : (
            <p className="deploy-muted">
              {github ? "No repos yet. Choose some on GitHub." : "Connect GitHub first to see your repos here."}
            </p>
          )}
        </Step>
      </ol>
      {(problem || error) && <p className="deploy-inline-error">{problem || error}</p>}
      <button className="link-button" type="button" onClick={() => {
        write(SKIP_KEY, "1");
        onSkip();
      }}>
        {github ? "Go to the chat" : "Skip for now and just try it"}
      </button>
    </div>
  );
}
