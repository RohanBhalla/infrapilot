import { Amplify } from "aws-amplify";
import {
  confirmSignUp,
  fetchAuthSession,
  getCurrentUser,
  resendSignUpCode,
  signInWithRedirect,
  signOut,
  signUp,
} from "aws-amplify/auth";

import { config } from "./config";

export let authConfigured = false;

// Call once, after loadConfig().
export function configureAuth(): void {
  const { region, userPoolId, clientId } = config;
  const domain = config.domain?.replace(/^https?:\/\//, "").replace(/\/$/, "");
  const redirectUrl = config.redirectUrl || window.location.origin;
  const signOutUrl = config.signOutUrl || redirectUrl;

  authConfigured = Boolean(region && userPoolId && clientId && domain);
  if (!authConfigured) return;
  Amplify.configure({
    Auth: {
      Cognito: {
        userPoolId: userPoolId!,
        userPoolClientId: clientId!,
        loginWith: {
          oauth: {
            domain: domain!,
            scopes: ["openid"],
            redirectSignIn: [redirectUrl],
            redirectSignOut: [signOutUrl],
            responseType: "code",
          },
        },
      },
    },
  });
}

export async function currentUser() {
  return getCurrentUser();
}

export async function accessToken(): Promise<string> {
  const session = await fetchAuthSession();
  const token = session.tokens?.accessToken;
  if (!token) {
    throw new Error("Your sign-in has expired. Sign in again to continue.");
  }
  return token.toString();
}

export function beginSignIn(): Promise<void> {
  return signInWithRedirect();
}

export function beginSignOut(): Promise<void> {
  return signOut();
}

// The user pool signs in with a username or an email, and refuses a username that looks like an email
// (fixed when the pool was made). So our own sign-up form asks only for the email, and makes the
// username from it: "ada.lovelace@x.com" → "ada-lovelace-k3f9". People then sign in with their email.
export function usernameFor(email: string): string {
  const base = email.split("@")[0].toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 20);
  return `${base || "user"}-${Math.random().toString(36).slice(2, 6)}`;
}

export async function createAccount(email: string, password: string): Promise<string> {
  const username = usernameFor(email);
  await signUp({ username, password, options: { userAttributes: { email } } });
  return username;
}

export async function confirmAccount(username: string, code: string): Promise<void> {
  await confirmSignUp({ username, confirmationCode: code.trim() });
}

export async function resendCode(username: string): Promise<void> {
  await resendSignUpCode({ username });
}
