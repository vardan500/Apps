export type Role = "system" | "user" | "assistant";

export interface ChatMessage {
  role: Role;
  content: string;
}

export interface ModelInfo {
  id: string;
  displayName: string;
  deploymentName: string;
}

export interface Attachment {
  name: string;
  mimeType: string;
  sizeBytes: number;
  content: string;
}

export interface AttachmentReport {
  name: string;
  redactedFields: string[];
  blocked: boolean;
  blockReason: string | null;
}

export interface GuardrailReport {
  promptBlocked: boolean;
  responseBlocked: boolean;
  blockReason: string | null;
  redactedFields: string[];
  promptSeverities: Record<string, number>;
  responseSeverities: Record<string, number>;
  jailbreakDetected: boolean;
  attachments: AttachmentReport[];
}

export interface QuotaWindow {
  used: number;
  cap: number;
  warn: boolean;
  blocked: boolean;
}

export interface QuotaReport {
  daily: QuotaWindow;
  monthly: QuotaWindow;
  warning: boolean;
  blocked: boolean;
}

export interface ChatResponse {
  reply: string;
  modelId: string;
  sessionId: string | null;
  guardrails: GuardrailReport;
  promptTokens: number | null;
  completionTokens: number | null;
  quota: QuotaReport | null;
  sessionAttachments: SessionAttachmentList | null;
}

export interface SessionAttachmentInfo {
  id: string;
  sessionId: string;
  name: string;
  mimeType: string;
  sizeBytes: number;
  redactedFields: string[];
  createdAt: string;
}

export interface SessionAttachmentList {
  items: SessionAttachmentInfo[];
  includedCount: number | null;
  evictedCount: number;
  totalBytes: number;
  budgetBytes: number | null;
}

export interface UploadAttachmentResponse {
  attachment: SessionAttachmentInfo;
  report: AttachmentReport;
  library: SessionAttachmentList;
}

export interface SessionInfo {
  id: string;
  title: string;
  modelId: string;
  createdAt: string;
  updatedAt: string;
  turnCount: number;
  totalPromptTokens: number;
  totalCompletionTokens: number;
}

export interface SessionDetail extends SessionInfo {
  messages: ChatMessage[];
  attachments: SessionAttachmentList | null;
}

export interface SessionList {
  items: SessionInfo[];
}

const API_BASE = process.env.NEXT_PUBLIC_API_BASE ?? "http://localhost:5054";

// --- identity -------------------------------------------------------------
// All identity handling lives in lib/auth.ts so the dev-header vs Easy-Auth
// switch is in one place. These shims preserve the call surface page.tsx
// already uses for the dev login control.
import {
  getAuthHeaders,
  getDevUserId,
  setDevUserId,
  refreshAuth,
  signIn } from "./auth";

export { getDevUserId as getUserId, setDevUserId as setUserId };

async function authHeaders(): Promise<Record<string, string>> {
  return getAuthHeaders();
}

async function jsonOrThrow<T>(r: Response): Promise<T> {
  if (!r.ok) {
    const text = await r.text();
    const err = new Error(`${r.status}: ${text}`) as Error & {
      status?: number;
      bodyText?: string;
    };
    err.status = r.status;
    err.bodyText = text;
    throw err;
  }
  return r.json();
}

// Wrap fetch so a stale Easy Auth token triggers one refresh + retry before
// surfacing 401 to the UI. In dev mode this is a no-op.
async function authedFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const headers = { ...(init.headers as Record<string, string> | undefined), ...(await authHeaders()) };
  let r = await fetch(input, { ...init, headers });
  if (r.status === 401) {
    const ok = await refreshAuth();
    if (!ok && typeof window !== "undefined") {
      // No token obtainable -> push the user through interactive sign-in.
      await signIn();
      return r;
    }
    const retryHeaders = { ...(init.headers as Record<string, string> | undefined), ...(await authHeaders()) };
    r = await fetch(input, { ...init, headers: retryHeaders });
  }
  return r;
}

export async function listModels(): Promise<ModelInfo[]> {
  const r = await authedFetch(`${API_BASE}/api/models`, { cache: "no-store" });
  return jsonOrThrow<ModelInfo[]>(r);
}

// --- Sessions ----------------------------------------------------------------
export async function listSessions(): Promise<SessionList> {
  const r = await authedFetch(`${API_BASE}/api/sessions`, {
    cache: "no-store" });
  return jsonOrThrow<SessionList>(r);
}

export async function createSession(modelId: string, title?: string): Promise<SessionInfo> {
  const r = await authedFetch(`${API_BASE}/api/sessions`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ modelId, title }) });
  return jsonOrThrow<SessionInfo>(r);
}

export async function getSession(sessionId: string): Promise<SessionDetail> {
  const r = await authedFetch(`${API_BASE}/api/sessions/${sessionId}`, {
    cache: "no-store" });
  return jsonOrThrow<SessionDetail>(r);
}

export async function renameSession(sessionId: string, title: string): Promise<SessionInfo> {
  const r = await authedFetch(`${API_BASE}/api/sessions/${sessionId}`, {
    method: "PATCH",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ title }) });
  return jsonOrThrow<SessionInfo>(r);
}

export async function deleteSession(sessionId: string): Promise<void> {
  const r = await authedFetch(`${API_BASE}/api/sessions/${sessionId}`, {
    method: "DELETE" });
  if (!r.ok) throw new Error(`delete session ${r.status}`);
}

// --- Chat --------------------------------------------------------------------
export async function sendChat(
  modelId: string,
  message: ChatMessage,
  sessionId: string | null,
  attachments: Attachment[] = [],
): Promise<ChatResponse> {
  const r = await authedFetch(`${API_BASE}/api/chat`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ modelId, sessionId, message, attachments }) });
  return jsonOrThrow<ChatResponse>(r);
}

// Same request/response contract as sendChat, but the API runs the guardrail
// pipeline via the in-process guardrail_workflow (POST /api/workflow-chat).
// Attachments are not supported on this path yet, so it takes none.
export async function sendWorkflowChat(
  modelId: string,
  message: ChatMessage,
  sessionId: string | null,
): Promise<ChatResponse> {
  const r = await authedFetch(`${API_BASE}/api/workflow-chat`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ modelId, sessionId, message }) });
  return jsonOrThrow<ChatResponse>(r);
}

// Client-side limits — kept in sync with apps/api-py/app/config.py defaults.
// The server is the source of truth and will reject anything over its own limits.
export const ATTACHMENT_LIMITS = {
  maxCount: 5,
  maxBytesPerFile: 256_000,
  maxBytesTotal: 1_000_000,
  allowedExtensions: [".txt", ".md", ".csv", ".json", ".log", ".tsv", ".yaml", ".yml"] };

// --- Session-scoped (persistent) attachments --------------------------------
// These survive across turns of a single session, are stored server-side
// (DB + Blob, accessed only with the API's own identity), and are
// re-injected into the prompt on every turn up to the per-session context
// budget. v1 mirrors the per-turn shape so the existing client-side text
// extraction path can be reused.

export async function listSessionAttachments(
  sessionId: string,
): Promise<SessionAttachmentList> {
  const r = await authedFetch(
    `${API_BASE}/api/sessions/${sessionId}/attachments`,
    { cache: "no-store" },
  );
  return jsonOrThrow<SessionAttachmentList>(r);
}

export async function uploadSessionAttachment(
  sessionId: string,
  attachment: Attachment,
): Promise<UploadAttachmentResponse> {
  const r = await authedFetch(
    `${API_BASE}/api/sessions/${sessionId}/attachments`,
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(attachment) },
  );
  return jsonOrThrow<UploadAttachmentResponse>(r);
}

export async function deleteSessionAttachment(
  sessionId: string,
  attachmentId: string,
): Promise<void> {
  const r = await authedFetch(
    `${API_BASE}/api/sessions/${sessionId}/attachments/${attachmentId}`,
    { method: "DELETE" },
  );
  if (!r.ok) throw new Error(`delete attachment ${r.status}`);
}
