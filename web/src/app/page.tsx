"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";
import rehypeHighlight from "rehype-highlight";
import {
  ATTACHMENT_LIMITS,
  Attachment,
  ChatMessage,
  ChatResponse,
  GuardrailReport,
  ModelInfo,
  QuotaReport,
  SessionAttachmentList,
  SessionInfo,
  createSession,
  deleteSession,
  deleteSessionAttachment,
  getSession,
  listModels,
  listSessions,
  listSessionAttachments,
  renameSession,
  sendChat,
  sendWorkflowChat,
  setUserId,
  uploadSessionAttachment,
} from "../lib/api";
import { getAuthMode, getCurrentUser, signOut } from "../lib/auth";

// ============================================================================
// Types & utils — unchanged from the previous build.
// ============================================================================

interface UiMessage extends ChatMessage {
  guardrails?: GuardrailReport;
  blocked?: boolean;
  attachmentNames?: string[];
}

type ThemePref = "light" | "dark" | "system";

const STARTER_PROMPTS: { title: string; subtitle: string; prompt: string }[] = [
  {
    title: "Summarize a member policy",
    subtitle: "Paste a policy document and get a plain-language summary.",
    prompt:
      "Summarize the following credit union policy in plain language for a frontline employee, calling out any member-impact changes:\n\n",
  },
  {
    title: "Draft a member email",
    subtitle: "Professional, on-brand, compliant member communication.",
    prompt:
      "Draft a brief, friendly, compliant email to a credit union member about the following situation:\n\n",
  },
  {
    title: "Explain an NCUA rule",
    subtitle: "Translate regulator language into actionable guidance.",
    prompt:
      "Explain the following NCUA rule in plain English and list 3 things our staff should do differently because of it:\n\n",
  },
];

function fileExt(name: string): string {
  const i = name.lastIndexOf(".");
  return i >= 0 ? name.slice(i).toLowerCase() : "";
}

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

function relativeTime(iso: string): string {
  try {
    const then = new Date(iso).getTime();
    const diff = Date.now() - then;
    const m = Math.floor(diff / 60_000);
    if (m < 1) return "just now";
    if (m < 60) return `${m}m ago`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h}h ago`;
    const d = Math.floor(h / 24);
    if (d < 7) return `${d}d ago`;
    return new Date(iso).toLocaleDateString();
  } catch {
    return "";
  }
}

function startOfLocalDay(d: Date): number {
  const x = new Date(d);
  x.setHours(0, 0, 0, 0);
  return x.getTime();
}

function bucketSessions(items: SessionInfo[]): { label: string; items: SessionInfo[] }[] {
  const now = new Date();
  const today = startOfLocalDay(now);
  const yesterday = today - 86_400_000;
  const week = today - 7 * 86_400_000;
  const month = today - 30 * 86_400_000;
  const buckets: Record<string, SessionInfo[]> = {
    Today: [],
    Yesterday: [],
    "Last 7 days": [],
    "Last 30 days": [],
    Older: [],
  };
  for (const s of items) {
    const t = new Date(s.updatedAt || s.createdAt).getTime();
    if (t >= today) buckets["Today"].push(s);
    else if (t >= yesterday) buckets["Yesterday"].push(s);
    else if (t >= week) buckets["Last 7 days"].push(s);
    else if (t >= month) buckets["Last 30 days"].push(s);
    else buckets["Older"].push(s);
  }
  return Object.entries(buckets)
    .filter(([, v]) => v.length > 0)
    .map(([label, items]) => ({ label, items }));
}

async function readFileAsText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result ?? ""));
    r.onerror = () => reject(r.error);
    r.readAsText(file);
  });
}

// ============================================================================
// Brand mark
// ============================================================================

function BrandMark({ size = 24, variant = "chrome" }: { size?: number; variant?: "chrome" | "hero" }) {
  const reactId = useId();
  const id = `tcai-grad-${reactId.replace(/[:]/g, "")}`;
  const hero = variant === "hero";
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      role="img"
      aria-label="TCU AI Concierge mark"
      xmlns="http://www.w3.org/2000/svg"
    >
      <defs>
        <linearGradient id={id} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stopColor="#2899F5" />
          <stop offset="100%" stopColor="#8B5CF6" />
        </linearGradient>
      </defs>
      {hero ? (
        <circle cx="16" cy="16" r="15" fill={`url(#${id})`} />
      ) : (
        <rect x="1" y="1" width="30" height="30" rx="7" fill="#ffffff" fillOpacity="0.08" />
      )}
      <path
        d="M9 11 L16 7 L23 11 L23 19 L16 23 L9 19 Z"
        fill="none"
        stroke={hero ? "#ffffff" : "#ffffff"}
        strokeWidth="1.5"
        strokeLinejoin="round"
      />
      <circle cx="16" cy="15" r="2.2" fill={hero ? "#ffffff" : `url(#${id})`} />
    </svg>
  );
}

// ============================================================================
// Theme toggle
// ============================================================================

function useTheme(): [ThemePref, (next: ThemePref) => void] {
  const [pref, setPref] = useState<ThemePref>(() => {
    if (typeof window === "undefined") return "system";
    return (window.document.documentElement.getAttribute("data-theme-pref") as ThemePref) || "system";
  });
  const apply = useCallback((next: ThemePref) => {
    setPref(next);
    if (typeof window === "undefined") return;
    window.localStorage.setItem("tcai.theme", next);
    const resolved =
      next === "system"
        ? window.matchMedia("(prefers-color-scheme: dark)").matches
          ? "dark"
          : "light"
        : next;
    document.documentElement.setAttribute("data-theme", resolved);
    document.documentElement.setAttribute("data-theme-pref", next);
  }, []);
  useEffect(() => {
    if (typeof window === "undefined") return;
    if (pref !== "system") return;
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = () => {
      document.documentElement.setAttribute("data-theme", mq.matches ? "dark" : "light");
    };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, [pref]);
  return [pref, apply];
}

function ThemeToggle() {
  const [pref, setPref] = useTheme();
  const next: Record<ThemePref, ThemePref> = { light: "dark", dark: "system", system: "light" };
  const icon = pref === "dark" ? "☾" : pref === "light" ? "☀" : "◐";
  const label = `Theme: ${pref}. Click to switch.`;
  return (
    <button
      type="button"
      onClick={() => setPref(next[pref])}
      aria-label={label}
      title={label}
      className="inline-flex items-center justify-center w-8 h-8 rounded-md text-white/90 hover:bg-white/10 transition"
    >
      <span aria-hidden className="text-base leading-none">{icon}</span>
    </button>
  );
}

// ============================================================================
// Guardrail status pill (header)
// ============================================================================

type GuardrailStatus = "ok" | "warn" | "block";

function deriveGuardrailStatus(messages: UiMessage[]): GuardrailStatus {
  // Look at the most recent assistant message that has a guardrail report.
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role !== "assistant" || !m.guardrails) continue;
    const g = m.guardrails;
    if (g.promptBlocked || g.responseBlocked) return "block";
    if (g.jailbreakDetected || g.redactedFields.length > 0) return "warn";
    return "ok";
  }
  return "ok";
}

function GuardrailPill({ status }: { status: GuardrailStatus }) {
  const cfg: Record<GuardrailStatus, { label: string; dot: string; ring: string }> = {
    ok:    { label: "Guardrails active",     dot: "#3DD27A", ring: "rgba(61,210,122,0.25)" },
    warn:  { label: "Guardrails — redacted", dot: "#F7C66B", ring: "rgba(247,198,107,0.30)" },
    block: { label: "Guardrails blocked",    dot: "#FF6B6B", ring: "rgba(255,107,107,0.30)" },
  };
  const c = cfg[status];
  const tooltip =
    "Active layers: PII regex redaction · Azure Language NER · Content Safety AnalyzeText · Prompt Shields · Foundry built-in filter";
  return (
    <span
      className="inline-flex items-center gap-2 px-2.5 py-1 rounded-full text-[11px] font-medium text-white/95 bg-white/5 border border-white/10"
      title={tooltip}
      aria-live="polite"
      role="status"
    >
      <span
        aria-hidden
        className="inline-block w-2 h-2 rounded-full"
        style={{ background: c.dot, boxShadow: `0 0 0 4px ${c.ring}` }}
      />
      {c.label}
    </span>
  );
}

// ============================================================================
// Page
// ============================================================================

export default function Home() {
  const [userId, setUserIdState] = useState<string>("");
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [modelId, setModelId] = useState<string>("");
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<UiMessage[]>([]);
  const [quota, setQuota] = useState<QuotaReport | null>(null);
  const [quotaBlocked, setQuotaBlocked] = useState(false);
  const [sessionFull, setSessionFull] = useState<{ cap: number } | null>(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [sessionAttachments, setSessionAttachments] =
    useState<SessionAttachmentList | null>(null);
  const [uploadingSessionFile, setUploadingSessionFile] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  // Route sends through POST /api/workflow-chat (guardrail workflow) instead of
  // /api/chat. Attachments aren't supported on that path, so they're disabled
  // while it's on; a send that still has attachments falls back to /api/chat.
  const [useWorkflow, setUseWorkflow] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const sessionFileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const endRef = useRef<HTMLDivElement>(null);

  const guardrailStatus = useMemo(() => deriveGuardrailStatus(messages), [messages]);
  const groupedSessions = useMemo(() => bucketSessions(sessions), [sessions]);
  const activeSession = useMemo(
    () => sessions.find((s) => s.id === activeSessionId) ?? null,
    [sessions, activeSessionId],
  );
  const activeModel = useMemo(
    () => models.find((m) => m.id === modelId) ?? null,
    [models, modelId],
  );

  // --- Effects --------------------------------------------------------------

  // Hydrate userId after mount. In dev mode the value comes from localStorage
  // (set by the sidebar dev login control). In easyauth mode it comes from
  // /.auth/me, populated by App Service Easy Auth once the user has signed
  // in with Entra ID.
  useEffect(() => {
    let cancelled = false;
    if (getAuthMode() === "dev") {
      const stored = window.localStorage.getItem("tcai.userId");
      // eslint-disable-next-line react-hooks/set-state-in-effect
      if (stored) setUserIdState(stored);
      return;
    }
    getCurrentUser()
      .then((u) => {
        if (!cancelled && u) setUserIdState(u.userId);
      })
      .catch(() => {
        /* not signed in -- the API client will redirect on the first 401 */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    listModels()
      .then((m) => {
        setModels(m);
        if (m.length > 0) setModelId(m[0].id);
      })
      .catch((e) => setErr(String(e)));
  }, []);

  // Hydrate the workflow-mode preference after mount (avoids SSR mismatch).
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (window.localStorage.getItem("tcai.useWorkflow") === "1") setUseWorkflow(true);
  }, []);

  const toggleWorkflow = useCallback((next: boolean) => {
    setUseWorkflow(next);
    try {
      window.localStorage.setItem("tcai.useWorkflow", next ? "1" : "0");
    } catch {
      /* ignore */
    }
  }, []);

  const refreshSessions = useCallback(() => {
    if (!userId) {
      setSessions([]);
      return Promise.resolve();
    }
    return listSessions()
      .then((list) => setSessions(list.items))
      .catch((e) => setErr(String(e)));
  }, [userId]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    refreshSessions();
  }, [refreshSessions]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // Auto-grow textarea.
  useEffect(() => {
    const ta = textareaRef.current;
    if (!ta) return;
    ta.style.height = "0px";
    const next = Math.min(ta.scrollHeight, 240);
    ta.style.height = `${next}px`;
  }, [input]);

  // --- Handlers (unchanged behaviour) --------------------------------------

  function applyUserId(next: string) {
    const trimmed = next.trim();
    setUserIdState(trimmed);
    setUserId(trimmed || null);
    setActiveSessionId(null);
    setMessages([]);
    setQuota(null);
    setQuotaBlocked(false);
    setSessionFull(null);
    setSessionAttachments(null);
  }

  async function selectSession(id: string) {
    setErr(null);
    setSessionFull(null);
    try {
      const s = await getSession(id);
      setActiveSessionId(id);
      setModelId(s.modelId);
      setMessages(s.messages.map((m) => ({ role: m.role, content: m.content })));
      setSessionAttachments(s.attachments);
    } catch (e) {
      setErr(String(e));
    }
  }

  async function startNewChat() {
    if (!userId) {
      setErr("Set a user id first");
      return;
    }
    setActiveSessionId(null);
    setMessages([]);
    setAttachments([]);
    setSessionAttachments(null);
    setErr(null);
    setSessionFull(null);
  }

  async function onRenameSession(id: string, currentTitle: string) {
    const next = window.prompt("Rename session", currentTitle);
    if (!next || !next.trim() || next === currentTitle) return;
    try {
      await renameSession(id, next.trim());
      await refreshSessions();
    } catch (e) {
      setErr(String(e));
    }
  }

  async function onDeleteSession(id: string) {
    if (!window.confirm("Delete this session?")) return;
    try {
      await deleteSession(id);
      if (activeSessionId === id) {
        setActiveSessionId(null);
        setMessages([]);
        setSessionAttachments(null);
      }
      await refreshSessions();
    } catch (e) {
      setErr(String(e));
    }
  }

  async function onPickFiles(e: React.ChangeEvent<HTMLInputElement>) {
    setErr(null);
    const files = Array.from(e.target.files ?? []);
    if (fileInputRef.current) fileInputRef.current.value = "";

    const next: Attachment[] = [...attachments];
    let totalBytes = next.reduce((s, a) => s + a.sizeBytes, 0);

    for (const f of files) {
      if (next.length >= ATTACHMENT_LIMITS.maxCount) {
        setErr(`At most ${ATTACHMENT_LIMITS.maxCount} attachments`);
        break;
      }
      const ext = fileExt(f.name);
      if (!ATTACHMENT_LIMITS.allowedExtensions.includes(ext)) {
        setErr(`'${f.name}': type '${ext || "unknown"}' not allowed (text files only)`);
        continue;
      }
      if (f.size > ATTACHMENT_LIMITS.maxBytesPerFile) {
        setErr(`'${f.name}' exceeds per-file limit (${formatBytes(ATTACHMENT_LIMITS.maxBytesPerFile)})`);
        continue;
      }
      if (totalBytes + f.size > ATTACHMENT_LIMITS.maxBytesTotal) {
        setErr(`Adding '${f.name}' exceeds total size limit (${formatBytes(ATTACHMENT_LIMITS.maxBytesTotal)})`);
        continue;
      }
      try {
        const content = await readFileAsText(f);
        next.push({
          name: f.name,
          mimeType: f.type || "text/plain",
          sizeBytes: f.size,
          content,
        });
        totalBytes += f.size;
      } catch (ex) {
        setErr(`Failed to read '${f.name}': ${String(ex)}`);
      }
    }
    setAttachments(next);
  }

  function removeAttachment(idx: number) {
    setAttachments((a) => a.filter((_, i) => i !== idx));
  }

  async function refreshSessionAttachments(sid: string) {
    try {
      const list = await listSessionAttachments(sid);
      setSessionAttachments(list);
    } catch (e) {
      setErr(String(e));
    }
  }

  async function onPickSessionFiles(e: React.ChangeEvent<HTMLInputElement>) {
    setErr(null);
    const files = Array.from(e.target.files ?? []);
    if (sessionFileInputRef.current) sessionFileInputRef.current.value = "";
    if (files.length === 0) return;
    if (!userId) {
      setErr("Set a user id first");
      return;
    }
    if (!modelId) {
      setErr("Pick a model first");
      return;
    }
    // Eagerly create the server-side session if the user hasn't sent a
    // message yet — otherwise the first file the user picks would be
    // silently dropped with a "send a message first" error.
    let sessionId = activeSessionId;
    setUploadingSessionFile(true);
    try {
      if (!sessionId) {
        try {
          const created = await createSession(modelId);
          sessionId = created.id;
          setActiveSessionId(sessionId);
          await refreshSessions();
        } catch (ex) {
          setErr(`Could not create session: ${String(ex)}`);
          return;
        }
      }
      for (const f of files) {
        const ext = fileExt(f.name);
        if (!ATTACHMENT_LIMITS.allowedExtensions.includes(ext)) {
          setErr(`'${f.name}': type '${ext || "unknown"}' not allowed (text files only)`);
          continue;
        }
        if (f.size > ATTACHMENT_LIMITS.maxBytesPerFile) {
          setErr(`'${f.name}' exceeds per-file limit (${formatBytes(ATTACHMENT_LIMITS.maxBytesPerFile)})`);
          continue;
        }
        try {
          const content = await readFileAsText(f);
          const res = await uploadSessionAttachment(sessionId, {
            name: f.name,
            mimeType: f.type || "text/plain",
            sizeBytes: f.size,
            content,
          });
          setSessionAttachments(res.library);
        } catch (ex) {
          const anyE = ex as { status?: number; bodyText?: string; message?: string };
          let msg = `Failed to upload '${f.name}': ${String(ex)}`;
          if (anyE?.bodyText) {
            try {
              const parsed = JSON.parse(anyE.bodyText);
              if (parsed?.detail?.message) msg = parsed.detail.message;
            } catch {
              /* leave default msg */
            }
          }
          setErr(msg);
        }
      }
    } finally {
      setUploadingSessionFile(false);
    }
  }

  async function onRemoveSessionAttachment(attachmentId: string) {
    if (!activeSessionId) return;
    try {
      await deleteSessionAttachment(activeSessionId, attachmentId);
      await refreshSessionAttachments(activeSessionId);
    } catch (e) {
      setErr(String(e));
    }
  }

  async function onSend() {
    if ((!input.trim() && attachments.length === 0) || !modelId || sending) return;
    if (!userId) {
      setErr("Set a user id first");
      return;
    }
    setErr(null);
    setQuotaBlocked(false);
    setSessionFull(null);
    const userMsg: UiMessage = {
      role: "user",
      content: input,
      attachmentNames: attachments.map((a) => a.name),
    };
    setMessages((m) => [...m, userMsg]);
    setInput("");
    const sentAttachments = attachments;
    setAttachments([]);
    setSending(true);
    const previousActive = activeSessionId;
    try {
      // Route to the guardrail-workflow endpoint when enabled — but only if
      // there are no attachments (that path doesn't support them yet); otherwise
      // fall back to /api/chat so the send still succeeds.
      const routeWorkflow = useWorkflow && sentAttachments.length === 0;
      const res: ChatResponse = routeWorkflow
        ? await sendWorkflowChat(
            modelId,
            { role: "user", content: userMsg.content },
            previousActive,
          )
        : await sendChat(
            modelId,
            { role: "user", content: userMsg.content },
            previousActive,
            sentAttachments,
          );
      if (!previousActive && res.sessionId) {
        setActiveSessionId(res.sessionId);
      }
      setQuota(res.quota);
      if (res.sessionAttachments !== undefined) {
        setSessionAttachments(res.sessionAttachments);
      }
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          content: res.reply,
          guardrails: res.guardrails,
          blocked: res.guardrails.promptBlocked || res.guardrails.responseBlocked,
        },
      ]);
      await refreshSessions();
    } catch (e) {
      const anyE = e as { status?: number; bodyText?: string; message?: string };
      if (anyE?.status === 429) {
        setQuotaBlocked(true);
        try {
          const parsed = JSON.parse(anyE.bodyText ?? "{}");
          if (parsed?.detail?.quota) setQuota(parsed.detail.quota as QuotaReport);
          setErr(parsed?.detail?.message ?? "Token quota exceeded");
        } catch {
          setErr("Token quota exceeded");
        }
      } else if (anyE?.status === 409) {
        try {
          const parsed = JSON.parse(anyE.bodyText ?? "{}");
          const cap = Number(parsed?.detail?.cap) || 0;
          setSessionFull({ cap });
          setErr(parsed?.detail?.message ?? "Session is full");
        } catch {
          setSessionFull({ cap: 0 });
          setErr("Session is full");
        }
      } else {
        setErr(String(e));
      }
    } finally {
      setSending(false);
    }
  }

  function onKey(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      onSend();
    }
  }

  // --- Render ---------------------------------------------------------------

  const hasMessages = messages.length > 0;
  const composerDisabled = sending || !userId || !!sessionFull;

  return (
    <div
      className="flex flex-col h-screen"
      style={{ background: "var(--surface-canvas)", color: "var(--text-primary)" }}
    >
      {/* ─── Navy header ──────────────────────────────────────────────────── */}
      <header
        className="flex items-center gap-3 px-4 h-12 shrink-0 text-white"
        style={{
          background: "linear-gradient(180deg, var(--surface-chrome) 0%, var(--surface-chrome-2) 100%)",
          borderBottom: "1px solid rgba(255,255,255,0.06)",
        }}
        data-no-print="true"
      >
        <button
          type="button"
          onClick={() => setSidebarCollapsed((v) => !v)}
          aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
          className="inline-flex items-center justify-center w-8 h-8 rounded-md text-white/80 hover:bg-white/10"
        >
          <span aria-hidden>≡</span>
        </button>
        <div className="flex items-center gap-2.5">
          <BrandMark size={26} />
          <div className="leading-tight">
            <div className="text-[13.5px] font-semibold tracking-tight">TCU AI Concierge</div>
            <div className="text-[10px] uppercase tracking-[0.08em] text-white/55">
              Internal · Confidential
            </div>
          </div>
        </div>
        <div className="flex-1 flex justify-center">
          <GuardrailPill status={guardrailStatus} />
        </div>
        <div className="flex items-center gap-1.5">
          <ThemeToggle />
          <div className="hidden sm:flex items-center gap-2 pl-2 ml-1 border-l border-white/10">
            <div
              className="w-7 h-7 rounded-full flex items-center justify-center text-[11px] font-semibold text-white"
              style={{ background: "var(--brand-gradient)" }}
              title={userId || "Sign in (dev: set user id in sidebar)"}
            >
              {(userId || "?").slice(0, 1).toUpperCase()}
            </div>
            <span className="text-[12px] text-white/80 max-w-[160px] truncate">
              {userId || "no user"}
            </span>
          </div>
        </div>
      </header>

      {/* Print-only attribution banner */}
      <div className="hidden print-only px-6 py-2 text-[10pt] border-b border-black">
        TCU AI Concierge · Model: {activeModel?.displayName ?? modelId ?? "—"} · Session:{" "}
        {activeSessionId ?? "—"} · Printed {new Date().toISOString()}
      </div>

      <div className="flex flex-1 min-h-0">
        {/* ─── Sidebar ─────────────────────────────────────────────────── */}
        <aside
          data-no-print="true"
          className={`shrink-0 flex flex-col transition-[width] duration-200 ease-out ${
            sidebarCollapsed ? "w-0 overflow-hidden" : "w-[280px]"
          }`}
          style={{
            background: "var(--surface-sidebar)",
            borderRight: "1px solid var(--border-subtle)",
          }}
        >
          {/* New chat CTA */}
          <div className="p-3">
            <button
              onClick={startNewChat}
              className="w-full inline-flex items-center justify-center gap-2 text-[13px] font-medium px-3 h-9 rounded-md text-white shadow-sm transition"
              style={{
                background: "var(--brand-gradient)",
                boxShadow: "var(--shadow-1)",
              }}
            >
              <span aria-hidden className="text-base leading-none">+</span>
              New chat
            </button>
          </div>

          {/* Sessions list */}
          <nav className="flex-1 overflow-y-auto px-2 pb-3" aria-label="Conversations">
            {!userId ? (
              <EmptySidebarHint
                text={
                  getAuthMode() === "dev"
                    ? "Set a user id below to load sessions."
                    : "Signing in…"
                }
              />
            ) : sessions.length === 0 ? (
              <EmptySidebarHint text="No conversations yet." />
            ) : (
              groupedSessions.map((bucket) => (
                <div key={bucket.label} className="mb-3">
                  <div
                    className="px-2 pt-2 pb-1 text-[10px] font-semibold uppercase tracking-[0.08em]"
                    style={{ color: "var(--text-muted)" }}
                  >
                    {bucket.label}
                  </div>
                  <ul className="space-y-0.5">
                    {bucket.items.map((s) => (
                      <SessionRow
                        key={s.id}
                        s={s}
                        active={activeSessionId === s.id}
                        onSelect={() => selectSession(s.id)}
                        onRename={() => onRenameSession(s.id, s.title)}
                        onDelete={() => onDeleteSession(s.id)}
                      />
                    ))}
                  </ul>
                </div>
              ))
            )}
          </nav>

          {/* Identity panel — dev login control in dev mode, sign-out link
              in easyauth mode. NEXT_PUBLIC_AUTH_MODE selects between them. */}
          {getAuthMode() === "dev" ? (
            <div
              className="p-3 text-[11px]"
              style={{ borderTop: "1px solid var(--border-subtle)", color: "var(--text-secondary)" }}
            >
              <div
                className="mb-1.5 uppercase tracking-[0.08em] font-semibold text-[10px]"
                style={{ color: "var(--text-muted)" }}
              >
                Developer · User identity
              </div>
              <input
                value={userId}
                onChange={(e) => setUserIdState(e.target.value)}
                onBlur={() => applyUserId(userId)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") applyUserId(userId);
                }}
                placeholder="e.g. alice@tcu"
                className="w-full h-8 px-2 rounded-md text-[12px] outline-none"
                style={{
                  background: "var(--surface-card)",
                  border: "1px solid var(--border-subtle)",
                  color: "var(--text-primary)",
                }}
              />
              <div className="mt-1 text-[10px]" style={{ color: "var(--text-muted)" }}>
                Replaced by Entra SSO in production (set NEXT_PUBLIC_AUTH_MODE=easyauth).
              </div>
            </div>
          ) : (
            <div
              className="p-3 text-[11px]"
              style={{ borderTop: "1px solid var(--border-subtle)", color: "var(--text-secondary)" }}
            >
              <div
                className="mb-1.5 uppercase tracking-[0.08em] font-semibold text-[10px]"
                style={{ color: "var(--text-muted)" }}
              >
                Signed in
              </div>
              <div className="truncate text-[12px]" style={{ color: "var(--text-primary)" }}>
                {userId || "loading…"}
              </div>
              <a
                href="#"
                onClick={(e) => {
                  e.preventDefault();
                  void signOut();
                }}
                className="mt-2 inline-block text-[11px] underline"
                style={{ color: "var(--text-secondary)" }}
              >
                Sign out
              </a>
            </div>
          )}
        </aside>

        {/* ─── Main column ────────────────────────────────────────────── */}
        <div className="flex-1 flex flex-col min-w-0">
          {/* Conversation toolbar */}
          <div
            className="flex items-center gap-3 px-6 h-11 shrink-0"
            style={{
              background: "var(--surface-card)",
              borderBottom: "1px solid var(--border-subtle)",
            }}
            data-no-print="true"
          >
            <div className="flex-1 min-w-0">
              <div
                className="text-[13px] font-semibold truncate"
                style={{ color: "var(--text-primary)" }}
              >
                {activeSession?.title ?? "Untitled chat"}
              </div>
              {activeSession && (
                <div className="text-[11px]" style={{ color: "var(--text-muted)" }}>
                  {activeSession.turnCount} turn{activeSession.turnCount === 1 ? "" : "s"} ·{" "}
                  {formatTokens(
                    activeSession.totalPromptTokens + activeSession.totalCompletionTokens,
                  )}{" "}
                  tokens · updated {relativeTime(activeSession.updatedAt)}
                </div>
              )}
            </div>
            <WorkflowToggle enabled={useWorkflow} onChange={toggleWorkflow} />
            <ModelPicker
              models={models}
              modelId={modelId}
              onChange={setModelId}
              disabled={!!activeSessionId}
            />
          </div>

          {/* Inline banners (replaces top-bar amber strip) */}
          {quota && (quota.warning || quotaBlocked) && (
            <QuotaBanner quota={quota} blocked={quotaBlocked} />
          )}
          {sessionFull && (
            <Banner tone="warn" title="Session is full">
              {sessionFull.cap > 0
                ? `This conversation has reached the ${sessionFull.cap}-turn limit. `
                : "This conversation has reached its turn limit. "}
              <button
                type="button"
                onClick={startNewChat}
                className="underline underline-offset-2 font-medium"
              >
                Start a new chat
              </button>{" "}
              to continue.
            </Banner>
          )}

          {/* Messages */}
          <main className="flex-1 overflow-y-auto">
            <div className="max-w-[760px] mx-auto px-6 py-8 space-y-5">
              {!hasMessages ? (
                <HeroEmptyState
                  userId={userId}
                  onPick={(prompt) => {
                    setInput(prompt);
                    setTimeout(() => textareaRef.current?.focus(), 0);
                  }}
                />
              ) : (
                messages.map((m, i) => <MessageRow key={i} msg={m} />)
              )}
              {sending && <TypingIndicator />}
              <div ref={endRef} />
            </div>
          </main>

          {/* Toast-style error */}
          {err && (
            <div
              role="alert"
              className="px-6 py-2 text-[12.5px]"
              style={{
                background: "var(--danger-soft)",
                color: "var(--danger)",
                borderTop: "1px solid var(--border-subtle)",
              }}
              data-no-print="true"
            >
              <strong className="font-semibold">Error:</strong> {err}{" "}
              <button
                type="button"
                onClick={() => setErr(null)}
                className="ml-2 underline underline-offset-2"
              >
                dismiss
              </button>
            </div>
          )}

          {/* Composer */}
          <footer
            data-no-print="true"
            className="shrink-0"
            style={{
              background: "var(--surface-card)",
              boxShadow: "var(--shadow-composer)",
            }}
          >
            <div className="max-w-[760px] mx-auto px-6 py-4 space-y-2.5">
              {(sessionAttachments && sessionAttachments.items.length > 0) ||
              activeSessionId ||
              (userId && modelId) ? (
                <SessionFilesPanel
                  library={sessionAttachments}
                  disabled={sending || uploadingSessionFile || !userId || !modelId || useWorkflow}
                  onRemove={onRemoveSessionAttachment}
                  onPickFiles={() => sessionFileInputRef.current?.click()}
                  hasActiveSession={!!activeSessionId}
                  uploading={uploadingSessionFile}
                />
              ) : null}
              <input
                ref={sessionFileInputRef}
                type="file"
                multiple
                accept={ATTACHMENT_LIMITS.allowedExtensions.join(",")}
                onChange={onPickSessionFiles}
                className="hidden"
              />

              {/* Pending (one-turn) attachment chips */}
              {attachments.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {attachments.map((a, i) => (
                    <span
                      key={i}
                      className="inline-flex items-center gap-1.5 text-[11.5px] rounded-full px-2.5 h-6"
                      style={{
                        background: "var(--surface-subtle)",
                        border: "1px solid var(--border-subtle)",
                        color: "var(--text-secondary)",
                      }}
                      title={`${a.name} · ${formatBytes(a.sizeBytes)}`}
                    >
                      <span aria-hidden>📎</span>
                      <span className="truncate max-w-[180px]">{a.name}</span>
                      <span style={{ color: "var(--text-muted)" }}>
                        {formatBytes(a.sizeBytes)}
                      </span>
                      <button
                        onClick={() => removeAttachment(i)}
                        aria-label={`Remove ${a.name}`}
                        className="ml-0.5 inline-flex items-center justify-center w-4 h-4 rounded-full hover:bg-black/5"
                        style={{ color: "var(--text-muted)" }}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              )}

              {/* Composer row */}
              <div
                className="flex items-end gap-2 rounded-xl p-2"
                style={{
                  background: "var(--surface-card)",
                  border: "1px solid var(--border-subtle)",
                  boxShadow: "var(--shadow-1)",
                }}
              >
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  accept={ATTACHMENT_LIMITS.allowedExtensions.join(",")}
                  onChange={onPickFiles}
                  className="hidden"
                />
                <button
                  onClick={() => fileInputRef.current?.click()}
                  disabled={sending || useWorkflow || attachments.length >= ATTACHMENT_LIMITS.maxCount}
                  title={
                    useWorkflow
                      ? "Attachments aren't supported in guardrail workflow mode"
                      : "Attach text files (.txt, .md, .csv, .json, .log, .tsv, .yaml)"
                  }
                  aria-label="Attach file"
                  className="inline-flex items-center justify-center w-9 h-9 rounded-md transition disabled:opacity-40 disabled:cursor-not-allowed"
                  style={{ color: "var(--text-secondary)" }}
                >
                  <span aria-hidden className="text-lg leading-none">📎</span>
                </button>
                <textarea
                  ref={textareaRef}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={onKey}
                  rows={1}
                  placeholder={
                    userId
                      ? "Ask the concierge…  (Enter to send · Shift+Enter for newline)"
                      : "Set a user id in the sidebar to begin"
                  }
                  className="flex-1 resize-none bg-transparent outline-none text-[14px] leading-[22px] py-2 px-1"
                  style={{
                    color: "var(--text-primary)",
                    minHeight: "36px",
                    maxHeight: "240px",
                  }}
                  disabled={composerDisabled}
                />
                <button
                  onClick={onSend}
                  disabled={
                    sending ||
                    (!input.trim() && attachments.length === 0) ||
                    !modelId ||
                    !userId ||
                    !!sessionFull
                  }
                  className="inline-flex items-center gap-1.5 h-9 px-3.5 rounded-md text-[13px] font-semibold text-white transition disabled:opacity-50 disabled:cursor-not-allowed"
                  style={{
                    background: sending
                      ? "var(--brand-primary-hover)"
                      : "var(--brand-gradient)",
                  }}
                >
                  {sending ? (
                    <>
                      <span className="tcai-pulse" aria-hidden>●</span> Sending
                    </>
                  ) : (
                    <>
                      Send <span aria-hidden>↵</span>
                    </>
                  )}
                </button>
              </div>

              {/* Quota meter + meta */}
              <div className="flex items-center justify-between gap-3 text-[11px]" style={{ color: "var(--text-muted)" }}>
                <QuotaMeter quota={quota} />
                <div>
                  Prompts and attachments are scanned for PII before they leave this app.
                </div>
              </div>
            </div>
          </footer>
        </div>
      </div>
    </div>
  );
}

// ============================================================================
// Sidebar pieces
// ============================================================================

function EmptySidebarHint({ text }: { text: string }) {
  return (
    <div
      className="px-3 py-4 text-[12px] rounded-md mx-1"
      style={{ color: "var(--text-muted)" }}
    >
      {text}
    </div>
  );
}

function SessionRow({
  s,
  active,
  onSelect,
  onRename,
  onDelete,
}: {
  s: SessionInfo;
  active: boolean;
  onSelect: () => void;
  onRename: () => void;
  onDelete: () => void;
}) {
  return (
    <li>
      <div
        onClick={onSelect}
        role="button"
        tabIndex={0}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onSelect();
          }
        }}
        className="group flex flex-col gap-0.5 px-2.5 py-2 rounded-md cursor-pointer transition relative"
        style={{
          background: active ? "var(--brand-primary-soft)" : "transparent",
          color: active ? "var(--text-primary)" : "var(--text-secondary)",
          boxShadow: active ? "inset 3px 0 0 0 var(--brand-primary)" : undefined,
        }}
      >
        <div className="text-[13px] font-medium truncate" style={{ color: "var(--text-primary)" }}>
          {s.title}
        </div>
        <div className="flex items-center justify-between text-[11px]" style={{ color: "var(--text-muted)" }}>
          <span>
            {s.turnCount} turn{s.turnCount === 1 ? "" : "s"} · {relativeTime(s.updatedAt)}
          </span>
          <span className="opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 flex gap-1.5 transition">
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onRename();
              }}
              className="hover:underline"
              aria-label={`Rename ${s.title}`}
            >
              rename
            </button>
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onDelete();
              }}
              className="hover:underline"
              style={{ color: "var(--danger)" }}
              aria-label={`Delete ${s.title}`}
            >
              delete
            </button>
          </span>
        </div>
      </div>
    </li>
  );
}

// ============================================================================
// Guardrail workflow toggle
// ============================================================================

function WorkflowToggle({
  enabled,
  onChange,
}: {
  enabled: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={enabled}
      onClick={() => onChange(!enabled)}
      title={
        enabled
          ? "Guardrail workflow ON — sends run through POST /api/workflow-chat. Attachments are disabled."
          : "Route sends through the guardrail workflow endpoint (POST /api/workflow-chat)."
      }
      className="inline-flex items-center gap-2 h-8 px-2.5 rounded-md text-[12px] transition"
      style={{
        background: enabled ? "var(--brand-primary-soft)" : "var(--surface-subtle)",
        border: `1px solid ${enabled ? "var(--brand-primary)" : "var(--border-subtle)"}`,
        color: "var(--text-secondary)",
      }}
    >
      <span
        aria-hidden
        className="inline-flex items-center w-7 h-4 rounded-full p-0.5 transition"
        style={{ background: enabled ? "var(--brand-primary)" : "var(--border-strong)" }}
      >
        <span
          className="w-3 h-3 rounded-full bg-white transition-transform"
          style={{ transform: enabled ? "translateX(12px)" : "translateX(0)" }}
        />
      </span>
      <span className="font-medium" style={{ color: "var(--text-primary)" }}>
        Workflow
      </span>
      <span className="text-[10px] uppercase tracking-[0.06em]" style={{ color: "var(--text-muted)" }}>
        beta
      </span>
    </button>
  );
}

// ============================================================================
// Model picker
// ============================================================================

function ModelPicker({
  models,
  modelId,
  onChange,
  disabled,
}: {
  models: ModelInfo[];
  modelId: string;
  onChange: (id: string) => void;
  disabled?: boolean;
}) {
  return (
    <label
      className="inline-flex items-center gap-2 h-8 px-2 rounded-md text-[12px]"
      style={{
        background: "var(--surface-subtle)",
        border: "1px solid var(--border-subtle)",
        color: "var(--text-secondary)",
        opacity: disabled ? 0.7 : 1,
      }}
      title={disabled ? "Model is fixed for an existing session" : "Select model"}
    >
      <span className="font-medium" style={{ color: "var(--text-muted)" }}>Model</span>
      <select
        value={modelId}
        onChange={(e) => onChange(e.target.value)}
        disabled={disabled}
        className="bg-transparent outline-none text-[12.5px] font-medium pr-1"
        style={{ color: "var(--text-primary)" }}
      >
        {models.map((m) => (
          <option key={m.id} value={m.id}>
            {m.displayName}
          </option>
        ))}
      </select>
    </label>
  );
}

// ============================================================================
// Hero empty state
// ============================================================================

function HeroEmptyState({
  userId,
  onPick,
}: {
  userId: string;
  onPick: (prompt: string) => void;
}) {
  return (
    <div className="mt-10 mb-6 flex flex-col items-center text-center">
      <div
        className="relative mb-5 rounded-full p-2"
        style={{
          background:
            "radial-gradient(closest-side, rgba(139,92,246,0.18), rgba(40,153,245,0.10) 70%, transparent 100%)",
        }}
      >
        <BrandMark size={88} variant="hero" />
      </div>
      <h2
        className="text-[26px] font-semibold tracking-tight leading-tight"
        style={{ color: "var(--text-primary)" }}
      >
        How can the concierge help today?
      </h2>
      <p className="mt-2 text-[13.5px] max-w-[460px]" style={{ color: "var(--text-secondary)" }}>
        Internal use only. Every prompt is scanned for PII and policy violations, and the full
        exchange is logged for compliance review.
      </p>

      {!userId && (
        <div
          className="mt-5 rounded-md px-3 py-2 text-[12.5px]"
          style={{
            background: "var(--warn-soft)",
            color: "var(--warn)",
            border: "1px solid var(--border-subtle)",
          }}
        >
          Set a user id in the sidebar to begin.
        </div>
      )}

      <div className="mt-7 grid grid-cols-1 sm:grid-cols-3 gap-3 w-full">
        {STARTER_PROMPTS.map((p) => (
          <button
            key={p.title}
            type="button"
            onClick={() => onPick(p.prompt)}
            className="text-left rounded-lg p-4 transition hover:-translate-y-[1px] disabled:opacity-50"
            disabled={!userId}
            style={{
              background: "var(--surface-card)",
              border: "1px solid var(--border-subtle)",
              boxShadow: "var(--shadow-1)",
              color: "var(--text-primary)",
            }}
          >
            <div className="text-[13.5px] font-semibold mb-1">{p.title}</div>
            <div className="text-[12px]" style={{ color: "var(--text-secondary)" }}>
              {p.subtitle}
            </div>
          </button>
        ))}
      </div>

      <a
        href="#"
        onClick={(e) => e.preventDefault()}
        className="mt-6 text-[11.5px] underline underline-offset-2"
        style={{ color: "var(--text-muted)" }}
      >
        Review the Acceptable Use Policy →
      </a>
    </div>
  );
}

function TypingIndicator() {
  return (
    <div className="flex items-center gap-2 px-1 py-2 text-[12px]" style={{ color: "var(--text-muted)" }}>
      <span className="inline-flex gap-1">
        <span className="tcai-pulse" aria-hidden>●</span>
        <span className="tcai-pulse" aria-hidden style={{ animationDelay: "120ms" }}>●</span>
        <span className="tcai-pulse" aria-hidden style={{ animationDelay: "240ms" }}>●</span>
      </span>
      Generating response…
    </div>
  );
}

// ============================================================================
// Banners
// ============================================================================

function Banner({
  tone,
  title,
  children,
}: {
  tone: "warn" | "info" | "danger";
  title: string;
  children: React.ReactNode;
}) {
  const map = {
    warn:   { bg: "var(--warn-soft)",   fg: "var(--warn)",   icon: "▲" },
    info:   { bg: "var(--info-soft)",   fg: "var(--info)",   icon: "ⓘ" },
    danger: { bg: "var(--danger-soft)", fg: "var(--danger)", icon: "●" },
  } as const;
  const c = map[tone];
  return (
    <div
      className="px-6 py-2 text-[12.5px] flex items-start gap-2"
      style={{
        background: c.bg,
        color: c.fg,
        borderBottom: "1px solid var(--border-subtle)",
      }}
      data-no-print="true"
    >
      <span aria-hidden className="mt-[2px]">{c.icon}</span>
      <div>
        <strong className="font-semibold">{title}.</strong>{" "}
        <span style={{ color: "var(--text-secondary)" }}>{children}</span>
      </div>
    </div>
  );
}

function QuotaBanner({ quota, blocked }: { quota: QuotaReport; blocked: boolean }) {
  return (
    <Banner
      tone={blocked ? "danger" : "warn"}
      title={blocked ? "Token quota reached" : "Approaching token quota"}
    >
      Daily {formatTokens(quota.daily.used)} / {formatTokens(quota.daily.cap)} · Monthly{" "}
      {formatTokens(quota.monthly.used)} / {formatTokens(quota.monthly.cap)}.
      {blocked && " Further requests will be rejected until the window resets."}
    </Banner>
  );
}

function QuotaMeter({ quota }: { quota: QuotaReport | null }) {
  if (!quota) return <span>No quota data yet</span>;
  const segs: { label: string; used: number; cap: number }[] = [
    { label: "Daily", used: quota.daily.used, cap: quota.daily.cap },
    { label: "Monthly", used: quota.monthly.used, cap: quota.monthly.cap },
  ];
  return (
    <div className="flex items-center gap-3">
      {segs.map((s) => {
        const pct = s.cap > 0 ? Math.min(100, (s.used / s.cap) * 100) : 0;
        const color =
          pct >= 95 ? "var(--danger)" : pct >= 80 ? "var(--warn)" : "var(--brand-primary)";
        return (
          <div key={s.label} className="flex items-center gap-1.5" title={`${s.label}: ${s.used}/${s.cap} tokens`}>
            <span className="font-medium" style={{ color: "var(--text-secondary)" }}>{s.label}</span>
            <div
              className="h-1 w-20 rounded-full overflow-hidden"
              style={{ background: "var(--surface-subtle)" }}
            >
              <div className="h-full" style={{ width: `${pct}%`, background: color }} />
            </div>
            <span>{formatTokens(s.used)}/{formatTokens(s.cap)}</span>
          </div>
        );
      })}
    </div>
  );
}

// ============================================================================
// Session files panel
// ============================================================================

function SessionFilesPanel({
  library,
  disabled,
  onRemove,
  onPickFiles,
  hasActiveSession,
  uploading,
}: {
  library: SessionAttachmentList | null;
  disabled: boolean;
  onRemove: (attachmentId: string) => void;
  onPickFiles: () => void;
  hasActiveSession: boolean;
  uploading: boolean;
}) {
  const items = library?.items ?? [];
  const totalBytes = library?.totalBytes ?? 0;
  const budget = library?.budgetBytes ?? null;
  const evicted = library?.evictedCount ?? 0;
  return (
    <div
      className="rounded-lg px-3 py-2 text-[12px]"
      style={{
        background: "var(--surface-subtle)",
        border: "1px solid var(--border-subtle)",
        color: "var(--text-secondary)",
      }}
    >
      <div className="flex items-center justify-between gap-2 mb-1.5">
        <div
          className="font-semibold uppercase tracking-[0.08em] text-[10px]"
          style={{ color: "var(--text-muted)" }}
        >
          Session files · persist across turns
        </div>
        <button
          type="button"
          onClick={onPickFiles}
          disabled={disabled}
          title={
            hasActiveSession
              ? "Save a text file to this session — it will be re-injected on every turn (within the budget) until you remove it."
              : "Save a text file. A new session will be created and your file kept for every turn (within the budget) until you remove it."
          }
          className="text-[11px] px-2 h-6 rounded-md transition disabled:opacity-50 disabled:cursor-not-allowed"
          style={{
            background: "var(--surface-card)",
            border: "1px solid var(--border-subtle)",
            color: "var(--text-secondary)",
          }}
        >
          {uploading ? "Uploading…" : "+ Add file"}
        </button>
      </div>
      {items.length === 0 ? (
        <div className="text-[11.5px]" style={{ color: "var(--text-muted)" }}>
          {hasActiveSession
            ? "No files saved to this session yet."
            : "Files saved to a session stay available on every turn of that session."}
        </div>
      ) : (
        <ul className="space-y-1">
          {items.map((a) => (
            <li
              key={a.id}
              className="flex items-center justify-between gap-2 rounded-md px-2 py-1"
              style={{
                background: "var(--surface-card)",
                border: "1px solid var(--border-subtle)",
              }}
              title={
                a.redactedFields.length > 0
                  ? `Redacted: ${summarizeRedactions(a.redactedFields).join(", ")}`
                  : undefined
              }
            >
              <span className="truncate flex items-center gap-1.5 text-[12px]">
                <span aria-hidden>📎</span>
                <span className="truncate" style={{ color: "var(--text-primary)" }}>{a.name}</span>
                <span style={{ color: "var(--text-muted)" }}>{formatBytes(a.sizeBytes)}</span>
                {a.redactedFields.length > 0 && (
                  <span style={{ color: "var(--warn)" }}>· redacted</span>
                )}
              </span>
              <button
                type="button"
                onClick={() => onRemove(a.id)}
                disabled={disabled}
                className="inline-flex items-center justify-center w-5 h-5 rounded-full hover:bg-black/5 disabled:opacity-40"
                style={{ color: "var(--text-muted)" }}
                aria-label={`Remove ${a.name}`}
              >
                ×
              </button>
            </li>
          ))}
        </ul>
      )}
      {(budget !== null || evicted > 0) && (
        <div className="mt-1.5 text-[10.5px]" style={{ color: "var(--text-muted)" }}>
          {budget !== null && (
            <>
              Context budget: {formatBytes(Math.min(totalBytes, budget))} of{" "}
              {formatBytes(budget)} in prompt
            </>
          )}
          {evicted > 0 && (
            <span style={{ color: "var(--warn)" }}>
              {budget !== null ? " · " : ""}
              {evicted} older file{evicted === 1 ? "" : "s"} evicted from context
            </span>
          )}
        </div>
      )}
    </div>
  );
}

// ============================================================================
// Markdown + code rendering (lightly restyled, semantics unchanged)
// ============================================================================

function CopyButton({ getText, label = "Copy" }: { getText: () => string; label?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(getText());
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        } catch {
          /* ignore */
        }
      }}
      className="text-[10.5px] px-2 py-0.5 rounded border border-white/15 text-white/85 bg-white/5 hover:bg-white/10"
    >
      {copied ? "Copied" : label}
    </button>
  );
}

function CodeBlock({ children }: { children: React.ReactNode }) {
  const ref = useRef<HTMLPreElement>(null);
  return (
    <div className="relative group my-2">
      <div className="absolute top-2 right-2 opacity-0 group-hover:opacity-100 transition-opacity">
        <CopyButton getText={() => ref.current?.innerText ?? ""} />
      </div>
      <pre
        ref={ref}
        className="rounded-lg p-3 overflow-x-auto text-[12.5px] font-mono leading-[1.55]"
        style={{ background: "#1F1F1F", color: "#F5F5F5" }}
      >
        {children}
      </pre>
    </div>
  );
}

const markdownSanitizeSchema = {
  ...defaultSchema,
  attributes: {
    ...defaultSchema.attributes,
    code: [...(defaultSchema.attributes?.code ?? []), ["className"]],
    span: [...(defaultSchema.attributes?.span ?? []), ["className"]],
  },
};

function MarkdownContent({ content }: { content: string }) {
  return (
    <div className="markdown-body space-y-2 leading-relaxed break-words">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[
          [rehypeSanitize, markdownSanitizeSchema],
          [rehypeHighlight, { detect: true, ignoreMissing: true }],
        ]}
        components={{
          p: ({ children }) => <p className="whitespace-pre-wrap">{children}</p>,
          h1: ({ children }) => <h1 className="text-[18px] font-semibold mt-3 mb-1.5">{children}</h1>,
          h2: ({ children }) => <h2 className="text-[16px] font-semibold mt-3 mb-1.5">{children}</h2>,
          h3: ({ children }) => <h3 className="text-[14px] font-semibold mt-2 mb-1">{children}</h3>,
          ul: ({ children }) => <ul className="list-disc pl-5 space-y-1">{children}</ul>,
          ol: ({ children }) => <ol className="list-decimal pl-5 space-y-1">{children}</ol>,
          li: ({ children }) => <li className="whitespace-normal">{children}</li>,
          a: ({ href, children }) => (
            <a
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              className="underline underline-offset-2"
              style={{ color: "var(--brand-primary)" }}
            >
              {children}
            </a>
          ),
          blockquote: ({ children }) => (
            <blockquote
              className="border-l-4 pl-3 italic"
              style={{ borderColor: "var(--border-strong)", color: "var(--text-secondary)" }}
            >
              {children}
            </blockquote>
          ),
          code: ({ className, children, ...props }) => {
            const isBlock = /language-/.test(className ?? "");
            if (isBlock) {
              return (
                <code className={`${className ?? ""} block`} {...props}>
                  {children}
                </code>
              );
            }
            return (
              <code
                className="rounded px-1 py-0.5 text-[0.85em] font-mono"
                style={{ background: "var(--surface-subtle)", color: "var(--text-primary)" }}
                {...props}
              >
                {children}
              </code>
            );
          },
          pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
          table: ({ children }) => (
            <div className="overflow-x-auto">
              <table className="min-w-full border-collapse text-left">{children}</table>
            </div>
          ),
          th: ({ children }) => (
            <th
              className="px-2 py-1 font-semibold text-[12px]"
              style={{
                borderBottom: "1px solid var(--border-subtle)",
                background: "var(--surface-subtle)",
                color: "var(--text-primary)",
              }}
            >
              {children}
            </th>
          ),
          td: ({ children }) => (
            <td
              className="px-2 py-1 align-top text-[12.5px]"
              style={{ borderBottom: "1px solid var(--border-subtle)" }}
            >
              {children}
            </td>
          ),
          hr: () => <hr style={{ borderColor: "var(--border-subtle)" }} />,
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}

// ============================================================================
// Message rendering
// ============================================================================

function MessageRow({ msg }: { msg: UiMessage }) {
  const isUser = msg.role === "user";
  const renderAsMarkdown = !isUser && !msg.blocked;
  if (isUser) {
    return (
      <div className="flex justify-end">
        <div
          className="max-w-[78%] rounded-2xl rounded-br-md px-4 py-2.5 text-[13.5px] whitespace-pre-wrap"
          style={{
            background: "var(--brand-primary-soft)",
            color: "var(--text-primary)",
            border: "1px solid var(--border-subtle)",
          }}
        >
          {msg.content}
          {msg.attachmentNames && msg.attachmentNames.length > 0 && (
            <div className="mt-1.5 text-[11px]" style={{ color: "var(--text-muted)" }}>
              📎 {msg.attachmentNames.join(", ")}
            </div>
          )}
        </div>
      </div>
    );
  }
  // Assistant: full-width card.
  return (
    <article
      role="article"
      aria-label="Assistant response"
      className="group rounded-xl px-4 py-3.5 text-[13.5px]"
      style={{
        background: msg.blocked ? "var(--warn-soft)" : "var(--surface-card)",
        border: `1px solid ${msg.blocked ? "var(--warn)" : "var(--border-subtle)"}`,
        color: "var(--text-primary)",
        boxShadow: "var(--shadow-1)",
      }}
    >
      {renderAsMarkdown ? (
        <MarkdownContent content={msg.content} />
      ) : (
        <div className="whitespace-pre-wrap" style={{ color: msg.blocked ? "var(--warn)" : undefined }}>
          {msg.content}
        </div>
      )}
      {msg.attachmentNames && msg.attachmentNames.length > 0 && (
        <div className="mt-2 text-[11px]" style={{ color: "var(--text-muted)" }}>
          📎 {msg.attachmentNames.join(", ")}
        </div>
      )}
      {msg.guardrails && <GuardrailFooter g={msg.guardrails} />}
      <div className="mt-2 flex items-center gap-2 opacity-0 group-hover:opacity-100 transition" data-no-print="true">
        <button
          type="button"
          onClick={() => navigator.clipboard?.writeText(msg.content).catch(() => {})}
          className="text-[11px] px-2 h-6 rounded-md"
          style={{
            border: "1px solid var(--border-subtle)",
            color: "var(--text-secondary)",
            background: "var(--surface-card)",
          }}
          aria-label="Copy response"
        >
          Copy
        </button>
      </div>
    </article>
  );
}

const REDACTION_LABELS: Record<string, string> = {
  person: "Name",
  personname: "Name",
  persontype: "Name",
  name: "Name",
  email: "Email",
  emailaddress: "Email",
  phone: "Phone",
  phonenumber: "Phone",
  ssn: "SSN",
  ussocialsecuritynumber: "SSN",
  account: "Account",
  accountnumber: "Account",
  card: "Card",
  creditcardnumber: "Card",
  dob: "Date of birth",
  dateofbirth: "Date of birth",
  date: "Date",
  passport: "Passport",
  passportnumber: "Passport",
  uspassportnumber: "Passport",
  address: "Address",
  organization: "Organization",
  url: "URL",
  ipaddress: "IP address",
  ip: "IP address",
};

function summarizeRedactions(fields: string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of fields) {
    if (!raw) continue;
    const stripped = raw.replace(/^LANG_/i, "");
    const key = stripped.toLowerCase().replace(/[\s_-]/g, "");
    const label =
      REDACTION_LABELS[key] ??
      stripped.charAt(0).toUpperCase() + stripped.slice(1).toLowerCase();
    const dedupeKey = label.toLowerCase();
    if (seen.has(dedupeKey)) continue;
    seen.add(dedupeKey);
    out.push(label);
  }
  return out;
}

function GuardrailFooter({ g }: { g: GuardrailReport }) {
  const items: string[] = [];
  if (g.redactedFields.length > 0) {
    items.push(`Redacted: ${summarizeRedactions(g.redactedFields).join(", ")}`);
  }
  if (g.jailbreakDetected) items.push("Jailbreak detected");
  if (g.blockReason) items.push(g.blockReason);
  const maxSev = Math.max(
    0,
    ...Object.values(g.promptSeverities),
    ...Object.values(g.responseSeverities),
  );
  if (maxSev > 0 && !g.blockReason) items.push(`max severity ${maxSev}`);

  const attachmentLines = (g.attachments ?? [])
    .map((a) => {
      const bits: string[] = [];
      if (a.redactedFields.length > 0) bits.push("redacted");
      if (a.blocked) bits.push(`blocked: ${a.blockReason ?? "policy"}`);
      return bits.length > 0 ? `📎 ${a.name} — ${bits.join("; ")}` : null;
    })
    .filter((x): x is string => x !== null);

  if (items.length === 0 && attachmentLines.length === 0) return null;
  const blocked = g.promptBlocked || g.responseBlocked;
  return (
    <div
      className="mt-3 pt-2 text-[11px] space-y-0.5"
      style={{
        borderTop: "1px solid var(--border-subtle)",
        color: blocked ? "var(--warn)" : "var(--text-muted)",
      }}
    >
      {items.length > 0 && <div>🛡 {items.join(" · ")}</div>}
      {attachmentLines.map((l, i) => (
        <div key={i}>{l}</div>
      ))}
    </div>
  );
}
