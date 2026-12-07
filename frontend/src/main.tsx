import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { configureAuth } from "./auth";
import { loadConfig } from "./config";
import { GITHUB_CALLBACK_KEY } from "./onboarding";
import "./styles.css";

// GitHub sends users back to /onboarding/github?code=…&state=… after they install the app. Cognito's
// sign-in uses the same two names, so keep GitHub's values for the app and clean the address bar
// before the sign-in library starts and mistakes them for its own.
if (window.location.pathname.startsWith("/onboarding/github")) {
  const params = new URLSearchParams(window.location.search);
  const code = params.get("code");
  const state = params.get("state");
  if (code && state) {
    window.sessionStorage.setItem(GITHUB_CALLBACK_KEY, JSON.stringify({ code, state }));
  }
  window.history.replaceState(null, "", "/");
}

void loadConfig().then(() => {
  configureAuth();
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
});
