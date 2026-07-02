// Auth helper. Switches between two modes based on NEXT_PUBLIC_AUTH_MODE:
//
//   * "dev" (default, local) — identity is whatever the operator typed into
//     the sidebar dev login control. Stored in localStorage, sent as
//     `X-User-Id` on every API request. This preserves the existing local
//     development workflow.
//
//   * "easyauth" (prod) — identity is the signed-in Entra user, handled
//     entirely in the browser with MSAL (@azure/msal-browser). MSAL runs the
//     auth-code + PKCE flow, then `acquireTokenSilent` mints an access token
//     for the API scope which we forward as `Authorization: Bearer <token>`.
//     The API validates that token itself (fastapi-azure-auth). Unlike App
//     Service Easy Auth, every failure surfaces in the browser console.
//     (The "easyauth" name is kept for config compatibility.)
//
// Call sites (api.ts, page.tsx) go through this module so mode-switching
// stays in one place.

import {
  PublicClientApplication,
  InteractionRequiredAuthError,
  type Configuration,
} from "@azure/msal-browser";

export type AuthMode = "dev" | "easyauth";

export function getAuthMode(): AuthMode {
  const mode = process.env.NEXT_PUBLIC_AUTH_MODE;
  return mode === "easyauth" ? "easyauth" : "dev";
}

// ---------------------------------------------------------------------------
// Dev mode
// ---------------------------------------------------------------------------

const USER_ID_KEY = "tcai.userId";

export function getDevUserId(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(USER_ID_KEY);
}

export function setDevUserId(id: string | null): void {
  if (typeof window === "undefined") return;
  if (id && id.trim()) {
    window.localStorage.setItem(USER_ID_KEY, id.trim());
  } else {
    window.localStorage.removeItem(USER_ID_KEY);
  }
}

// ---------------------------------------------------------------------------
// Entra (MSAL) mode
// ---------------------------------------------------------------------------

const CLIENT_ID = process.env.NEXT_PUBLIC_ENTRA_CLIENT_ID ?? "";
const TENANT_ID = process.env.NEXT_PUBLIC_ENTRA_TENANT_ID ?? "";
// Full scope the SPA requests for the API, e.g. api://<appId>/user_impersonation.
const API_SCOPE = process.env.NEXT_PUBLIC_ENTRA_API_SCOPE ?? "";

let msal: PublicClientApplication | null = null;
let msalReady: Promise<void> | null = null;

function msalConfig(): Configuration {
  return {
    auth: {
      clientId: CLIENT_ID,
      authority: `https://login.microsoftonline.com/${TENANT_ID}`,
      redirectUri: typeof window !== "undefined" ? window.location.origin : undefined,
      postLogoutRedirectUri:
        typeof window !== "undefined" ? window.location.origin : undefined,
    },
    cache: { cacheLocation: "sessionStorage", storeAuthStateInCookie: false },
  };
}

// Lazily create + initialize MSAL and process any redirect response. Returns
// null during SSR (no window).
async function ensureMsal(): Promise<PublicClientApplication | null> {
  if (typeof window === "undefined") return null;
  if (!msal) msal = new PublicClientApplication(msalConfig());
  if (!msalReady) {
    const instance = msal;
    msalReady = (async () => {
      await instance.initialize();
      const resp = await instance.handleRedirectPromise();
      if (resp?.account) {
        instance.setActiveAccount(resp.account);
      } else if (!instance.getActiveAccount()) {
        const accounts = instance.getAllAccounts();
        if (accounts.length > 0) instance.setActiveAccount(accounts[0]);
      }
    })();
  }
  await msalReady;
  return msal;
}

const tokenRequest = () => ({ scopes: [API_SCOPE] });

export interface CurrentUser {
  userId: string;
  displayName: string | null;
}

export async function getCurrentUser(): Promise<CurrentUser | null> {
  if (getAuthMode() === "dev") {
    const id = getDevUserId();
    return id ? { userId: id, displayName: id } : null;
  }
  const m = await ensureMsal();
  if (!m) return null;
  const account = m.getActiveAccount();
  if (!account) {
    // Not signed in — start the interactive login (navigates away). Mirrors
    // the auto-redirect Easy Auth used to do before the app rendered.
    await m.loginRedirect(tokenRequest());
    return null;
  }
  const upn = (account.username || "").toLowerCase();
  return upn ? { userId: upn, displayName: account.name ?? account.username } : null;
}

export async function getAuthHeaders(): Promise<Record<string, string>> {
  if (getAuthMode() === "dev") {
    const id = getDevUserId();
    return id ? { "X-User-Id": id } : {};
  }
  const m = await ensureMsal();
  if (!m) return {};
  const account = m.getActiveAccount();
  if (!account) return {};
  try {
    const result = await m.acquireTokenSilent({ ...tokenRequest(), account });
    return { Authorization: `Bearer ${result.accessToken}` };
  } catch (e) {
    if (e instanceof InteractionRequiredAuthError) {
      await m.acquireTokenRedirect({ ...tokenRequest(), account });
    }
    return {};
  }
}

// Call after a 401 to force-refresh the token before retrying. Returns false
// (and may navigate to interactive login) if no token could be obtained.
export async function refreshAuth(): Promise<boolean> {
  if (getAuthMode() === "dev") return getDevUserId() != null;
  const m = await ensureMsal();
  if (!m) return false;
  const account = m.getActiveAccount();
  if (!account) {
    await m.loginRedirect(tokenRequest());
    return false;
  }
  try {
    await m.acquireTokenSilent({ ...tokenRequest(), account, forceRefresh: true });
    return true;
  } catch (e) {
    if (e instanceof InteractionRequiredAuthError) {
      await m.acquireTokenRedirect({ ...tokenRequest(), account });
    }
    return false;
  }
}

export async function signIn(): Promise<void> {
  if (getAuthMode() === "dev") return;
  const m = await ensureMsal();
  if (m) await m.loginRedirect(tokenRequest());
}

export async function signOut(): Promise<void> {
  if (getAuthMode() === "dev") {
    setDevUserId(null);
    if (typeof window !== "undefined") window.location.reload();
    return;
  }
  const m = await ensureMsal();
  if (m) await m.logoutRedirect();
}
