import { useState } from "react";
import { Icon } from "./icons";
import type { IconName } from "./icons";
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
  { label: "Add CI", icon: "githubactions" as IconName, text: (repo: string) => `Add a GitHub Actions CI workflow for github.com/${repo}` },
  { label: "Containerize it", icon: "docker" as IconName, text: (repo: string) => `Write a Dockerfile for github.com/${repo} and push it to ECR` },
  { label: "Host it as a website", icon: "site" as IconName, text: (repo: string) => `Host github.com/${repo} as a static website on S3 and CloudFront` },
  { label: "Deploy it to Lambda", icon: "lambda" as IconName, text: (repo: string) => `Deploy github.com/${repo} to AWS Lambda behind an HTTPS URL` },
];

function Step({ n, done, title, icon, children }: {
  n: number; done: boolean; title: string; icon: IconName; children: React.ReactNode;
}) {
  return (
    <li className={`setup-step ${done ? "setup-step-done" : ""}`}>
      <span className="setup-step-number" aria-hidden="true">{done ? "✓" : n}</span>
      <div>
        <h3><Icon name={icon} size={20} />{title}</h3>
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
        <Step n={1} done={Boolean(github)} title="Connect GitHub" icon="github">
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
                  <Icon name="github" size={14} />
                  {busy ? "Opening GitHub…" : "Connect GitHub"}
                </button>
              </div>
            </>
          )}
        </Step>

        <Step n={2} done={Boolean(conns?.aws)} title="Connect your AWS account" icon="aws">
          <AwsStep conns={conns} onChange={onChange} />
        </Step>

        <Step n={3} done={false} title="Pick a repo and start" icon="repo">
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
                    <Icon name={idea.icon} size={14} />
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

const ROLE_ARN = /^arn:aws:iam::\d{12}:role\/InfraPilotAccess$/;

function AwsStep({ conns, onChange }: { conns: Connections | null; onChange: (c: Connections) => void }) {
  const [busy, setBusy] = useState(false);
  const [opened, setOpened] = useState(false);
  const [roleArn, setRoleArn] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const aws = conns?.aws ?? null;

  async function openConsole() {
    setProblem(null);
    // Open the tab right away (a popup opened after an await can be blocked), then point it at the link.
    const tab = window.open("about:blank", "_blank");
    try {
      const { launch_url } = await connections.startAws();
      if (tab) tab.location.href = launch_url;
      else window.location.assign(launch_url);
      setOpened(true);
    } catch (err) {
      tab?.close();
      setProblem(err instanceof Error ? err.message : "Couldn't make the AWS link.");
    }
  }

  async function verify() {
    setBusy(true);
    setProblem(null);
    try {
      onChange(await connections.finishAws(roleArn.trim()));
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "Couldn't check that role.");
    } finally {
      setBusy(false);
    }
  }

  async function disconnect() {
    setBusy(true);
    try {
      onChange(await connections.disconnect("aws"));
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "Couldn't disconnect AWS.");
    } finally {
      setBusy(false);
    }
  }

  if (aws) {
    return (
      <>
        <p>
          Connected to AWS account <strong>{aws.account_id}</strong>. InfraPilot can create <code>infrapilot-*</code>{" "}
          stacks there, and only after you approve each change.
        </p>
        <div className="setup-actions">
          <button className="copy-button" type="button" disabled={busy} onClick={() => void disconnect()}>
            Disconnect
          </button>
        </div>
        <p className="deploy-muted">
          To remove InfraPilot's access completely, delete the <code>InfraPilotAccess</code> stack in that account.
        </p>
        {problem && <p className="deploy-inline-error">{problem}</p>}
      </>
    );
  }
  if (!conns?.aws_available) {
    return <p className="deploy-muted">Connecting AWS isn't set up on this InfraPilot yet.</p>;
  }
  return (
    <>
      <p>
        One stack in your AWS account creates a role that only InfraPilot can use, with an ID only you have. It can
        create, preview and delete <code>infrapilot-*</code> stacks, and nothing else in your account. You approve every
        change before it runs.
      </p>
      <ol className="setup-howto">
        <li>
          <button className="auth-button" type="button" onClick={() => void openConsole()}>
            <Icon name="aws" size={14} />
            Open the AWS console ↗
          </button>{" "}
          (sign in to the account you want to use)
        </li>
        <li>
          Tick <em>"I acknowledge that AWS CloudFormation might create IAM resources with custom names"</em>, then
          click <strong>Create stack</strong>. It takes about a minute.
        </li>
        <li>
          When it says <code>CREATE_COMPLETE</code>, open the <strong>Outputs</strong> tab and copy <code>RoleArn</code>.
        </li>
      </ol>
      <div className="setup-actions">
        <input className="setup-input" placeholder="arn:aws:iam::123456789012:role/InfraPilotAccess"
               aria-label="Role ARN from the stack's Outputs" value={roleArn}
               onChange={(e) => setRoleArn(e.target.value)} />
        <button className="auth-button" type="button" disabled={busy || !ROLE_ARN.test(roleArn.trim())}
                onClick={() => void verify()}>
          {busy ? "Checking…" : "Verify"}
        </button>
      </div>
      {opened && !roleArn && <p className="deploy-muted">The AWS console opened in a new tab. Come back here with the RoleArn.</p>}
      {problem && <p className="deploy-inline-error">{problem}</p>}
    </>
  );
}
