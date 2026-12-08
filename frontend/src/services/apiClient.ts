import axios, { AxiosHeaders, type AxiosRequestHeaders } from "axios";
import { flushSync } from "react-dom";
import { browserSessionKey, markAuthCacheChanged, markSessionCurrent, sessionWasLoggedOut } from "./browserSession";
import { loginUrlFor } from "./loginDestination";
import { datasetHeaders } from "./stagingDataset";

const readCookieValue = (key: string) => {
  if (typeof document === "undefined") return "";
  const parts = document.cookie.split(";").map((part) => part.trim());
  const prefix = `${key}=`;
  for (const part of parts) {
    if (part.startsWith(prefix)) {
      return decodeURIComponent(part.slice(prefix.length));
    }
  }
  return "";
};

/** A browser marker is not a credential; authority is checked by the server. */
export const hasActiveSessionAuthHeader = () =>
  typeof window !== "undefined" && !sessionWasLoggedOut() && !!window.sessionStorage.getItem("sawa_server_session");

export const portalCsrfHeaders = (): Record<string, string> => {
  const csrf = readCookieValue("__Host-sawa_csrf");
  return csrf ? { "X-Sawa-CSRF": csrf } : {};
};

export const establishServerSession = async (signal?: AbortSignal) => {
  const owner = browserSessionKey();
  const generation = window.sessionStorage.getItem("sawa_auth_cache_generation");
  const logout = window.localStorage.getItem("sawa_logout_generation");
  const response = await fetch("/api/portal/auth/me", { credentials: "same-origin", cache: "no-store", redirect: "error", signal });
  if (!response.ok) throw Object.assign(new Error("Session unavailable"), { status: response.status });
  const user = await response.json();
  if (!["admin", "operator"].includes(user.role) || typeof user.session_generation !== "string" || !user.session_generation) throw new Error("Invalid session response");
  if (signal?.aborted || owner !== browserSessionKey() || generation !== window.sessionStorage.getItem("sawa_auth_cache_generation") ||
      logout !== window.localStorage.getItem("sawa_logout_generation")) throw new Error("Session request cancelled");
  const previous = window.sessionStorage.getItem("sawa_server_session");
  window.sessionStorage.setItem("sawa_server_session", user.session_generation);
  markSessionCurrent();
  if (previous !== user.session_generation) markAuthCacheChanged();
  return user;
};

export const getStoredAuthHeader = () => "";

export const clearAuth = () => {
  if (typeof window !== "undefined" && window.sessionStorage.getItem("sawa_server_session")) {
    window.sessionStorage.removeItem("sawa_server_session");
    markAuthCacheChanged();
  }
};

const inferBaseUrl = () => {
  if (typeof window === "undefined") {
    return process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000";
  }
  const origin = window.location.origin;
  if (origin.includes("web-prod") || origin.includes("web-stg") || origin.includes(".run.app")) {
    return "/api";
  }
  const envBase = process.env.NEXT_PUBLIC_API_BASE_URL;
  const allowDirectBrowserApi = process.env.NEXT_PUBLIC_ALLOW_DIRECT_BROWSER_API === "1";
  const isLocalOrigin =
    origin.includes("localhost") || origin.includes("127.0.0.1") || origin.includes("[::1]");
  if (allowDirectBrowserApi && envBase && envBase !== "/api" && isLocalOrigin) {
    return envBase;
  }
  if (allowDirectBrowserApi && origin.includes("web-dev") && isLocalOrigin) {
    return origin.replace("web-dev", "worker-dev");
  }
  return "/api";
};

export const apiClient = axios.create({
  baseURL: inferBaseUrl(),
  timeout: 30000,
  withCredentials: true,
});
const requestSessions = new WeakMap<object, string>();

apiClient.interceptors.request.use((config) => {
  const selectedHeaders = AxiosHeaders.from(config.headers || ({} as AxiosRequestHeaders));
  for (const [key, value] of Object.entries(datasetHeaders())) selectedHeaders.set(key, value);
  config.headers = selectedHeaders;
  requestSessions.set(config, browserSessionKey());
  if (!["get", "head", "options"].includes((config.method || "get").toLowerCase())) {
    for (const [key, value] of Object.entries(portalCsrfHeaders())) selectedHeaders.set(key, value);
  }
  return config;
});

apiClient.interceptors.response.use(
  (res) => res,
  (err) => {
    // An old session's response cannot revoke a newer login (even for the same token).
    if (err?.response?.status === 401 && typeof window !== "undefined" &&
        err.config && requestSessions.get(err.config) === browserSessionKey()) {
      flushSync(() => clearAuth());
      if (!window.location.pathname.startsWith("/login")) {
        const next = window.location.pathname + window.location.search + window.location.hash;
        window.sessionStorage.setItem("auth_next", next);
        window.location.href = loginUrlFor(next);
      }
    }
    return Promise.reject(err);
  }
);
