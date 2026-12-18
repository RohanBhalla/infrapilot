import { useState } from "react";
import type { FormEvent } from "react";
import { confirmAccount, createAccount, resendCode } from "./auth";

// Cognito's messages are written for developers ("Password did not conform with policy: …"); say it simply.
function friendly(err: unknown): string {
  const name = (err as { name?: string })?.name ?? "";
  const message = err instanceof Error ? err.message : String(err);
  if (name === "InvalidPasswordException" || /password/i.test(message))
    return "Use at least 8 characters with an uppercase letter, a lowercase letter, a number and a symbol.";
  if (name === "CodeMismatchException") return "That code isn't right. Check the email and try again.";
  if (name === "ExpiredCodeException") return "That code has expired. Send a new one below.";
  if (name === "LimitExceededException" || name === "TooManyRequestsException")
    return "Too many tries. Wait a few minutes and try again.";
  if (/email/i.test(message) && /exist|already/i.test(message))
    return "There's already an account with this email. Sign in instead.";
  return message || "Something went wrong. Please try again.";
}

/** Create an account with just an email and a password, then the code Cognito emails. */
export function SignUpCard({ onSignIn, onCancel }: { onSignIn: () => void; onCancel: () => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [username, setUsername] = useState<string | null>(null);
  const [done, setDone] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
    } catch (err) {
      setError(friendly(err));
    } finally {
      setBusy(false);
    }
  }

  const submitDetails = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => setUsername(await createAccount(email.trim(), password)));
  };
  const submitCode = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      await confirmAccount(username!, code);
      setDone(true);
    });
  };

  if (done) {
    return (
      <div className="welcome-card signup-card">
        <div className="welcome-icon" aria-hidden="true">✓</div>
        <h2>Your account is ready</h2>
        <p>Sign in with <strong>{email.trim()}</strong> and the password you just chose.</p>
        <button className="send-button" type="button" onClick={onSignIn}>Continue to sign in</button>
      </div>
    );
  }

  return (
    <div className="welcome-card signup-card">
      <div className="welcome-icon" aria-hidden="true">+</div>
      <h2>Create your InfraPilot account</h2>
      {username === null ? (
        <form className="signup-form" onSubmit={submitDetails}>
          <label>
            Email
            <input type="email" autoComplete="email" required value={email}
              onChange={(e) => setEmail(e.target.value)} />
          </label>
          <label>
            Password
            <input type="password" autoComplete="new-password" required minLength={8} value={password}
              onChange={(e) => setPassword(e.target.value)} />
            <small>At least 8 characters, with an uppercase letter, a lowercase letter, a number and a symbol.</small>
          </label>
          {error && <p className="signup-error" role="alert">{error}</p>}
          <button className="send-button" type="submit" disabled={busy}>
            {busy ? "Creating…" : "Create account"}
          </button>
        </form>
      ) : (
        <form className="signup-form" onSubmit={submitCode}>
          <p>We emailed a 6-digit code to <strong>{email.trim()}</strong>.</p>
          <label>
            Code
            <input inputMode="numeric" autoComplete="one-time-code" required value={code}
              onChange={(e) => setCode(e.target.value)} />
          </label>
          {error && <p className="signup-error" role="alert">{error}</p>}
          {notice && <p className="signup-notice">{notice}</p>}
          <button className="send-button" type="submit" disabled={busy}>
            {busy ? "Checking…" : "Confirm"}
          </button>
          <button className="link-button" type="button" disabled={busy}
            onClick={() => void run(async () => {
              await resendCode(username);
              setNotice("A new code is on its way.");
            })}>
            Send a new code
          </button>
        </form>
      )}
      <p className="signup-switch">
        Already have an account?{" "}
        <button className="link-button" type="button" onClick={onCancel}>Sign in</button>
      </p>
    </div>
  );
}
