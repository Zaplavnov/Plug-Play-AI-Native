import { HttpAgent } from "@ag-ui/client";
import {
  AssistantRuntimeProvider,
  ComposerPrimitive,
  ErrorPrimitive,
  MessagePrimitive,
  ThreadPrimitive,
  useAuiState,
} from "@assistant-ui/react";
import {
  useAgUiInterrupts,
  useAgUiRuntime,
  useAgUiSubmitInterruptResponses,
} from "@assistant-ui/react-ag-ui";
import type { AgUiInterrupt } from "@assistant-ui/react-ag-ui";
import { createContext, useContext, useEffect, useMemo, useRef, useState } from "react";
import styles from "./styles.css?inline";

export type AssistantWidgetProps = {
  /** URL of the runtime agent endpoint, proxied by the application. */
  endpoint?: string;
  /** Public application ID for shared runtime routing. */
  appId?: string;
  /** Extra request headers, for applications that authorize with a token. */
  headers?: Record<string, string>;
  title?: string;
  placeholder?: string;
  greeting?: string;
  defaultOpen?: boolean;
  /** Called after the assistant changed data in the application: refresh what the page shows. */
  onDataChanged?: (change: DataChange) => void;
};

/** An operation of the assistant that changed the application's data. */
export type DataChange = { operation: string };

/** Name of the window event sent after every such operation, for code that does not render the widget. */
export const DATA_CHANGED_EVENT = "pnp-ai:data-changed";

const reported = new Set<string>();

/** The runtime marks the result of an operation that changed data; report each of them once. */
function reportChange(toolCallId: string, operation: string, result: unknown) {
  if (result === undefined || reported.has(toolCallId)) return;
  // The mark is the first field of the result, so it survives a result the runtime had to cut.
  const text = typeof result === "string" ? result : JSON.stringify(result);
  if (!/^\{\s*"changed"\s*:\s*true\b/.test(text)) return;
  reported.add(toolCallId);
  window.dispatchEvent(new CustomEvent<DataChange>(DATA_CHANGED_EVENT, { detail: { operation } }));
}

type ActionRequest = { name: string; args: Record<string, unknown>; description?: string };

/** Actions awaiting consent, as the runtime's human-in-the-loop step reports them. */
function actionRequests(interrupt: AgUiInterrupt): ActionRequest[] {
  const langgraph = interrupt.metadata?.langgraph as { raw?: { action_requests?: ActionRequest[] } } | undefined;
  return langgraph?.raw?.action_requests ?? [];
}

function useStyles() {
  useEffect(() => {
    const id = "pnp-ai-react-styles";
    if (document.getElementById(id)) return;
    const element = document.createElement("style");
    element.id = id;
    element.textContent = styles;
    document.head.appendChild(element);
  }, []);
}

/** Accept only web links and same-origin absolute paths from assistant Markdown. */
function safeLink(href: string): string | undefined {
  if (href.startsWith("/") && !href.startsWith("//") && !href.startsWith("/\\")) return href;
  try {
    const url = new URL(href);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : undefined;
  } catch {
    return undefined;
  }
}

/** Render the small Markdown subset used in assistant replies without injecting HTML. */
function inline(text: string) {
  const token = /\[([^\]\n]+)\]\(([^\s)]+)\)|(\*\*[^*\n]+\*\*|`[^`\n]+`)/g;
  const nodes: React.ReactNode[] = [];
  let start = 0;
  let match: RegExpExecArray | null;
  while ((match = token.exec(text))) {
    if (match.index > start) nodes.push(text.slice(start, match.index));
    if (match[1] !== undefined) {
      const href = safeLink(match[2]);
      nodes.push(href ? <a key={match.index} href={href} target="_blank" rel="noopener noreferrer">{match[1]}</a> : match[1]);
    } else {
      const piece = match[3];
      nodes.push(piece.startsWith("**")
        ? <strong key={match.index}>{piece.slice(2, -2)}</strong>
        : <code key={match.index}>{piece.slice(1, -1)}</code>);
    }
    start = token.lastIndex;
  }
  if (start < text.length) nodes.push(text.slice(start));
  return nodes;
}

function TextPart({ text }: { text: string }) {
  return text ? <div className="pnp-text">{inline(text)}</div> : null;
}

/** Names of the assistant's actions in the user's words, as the runtime reports them. */
const Titles = createContext<Record<string, string>>({});

function useTitles(endpoint: string, headers?: Record<string, string>) {
  const [titles, setTitles] = useState<Record<string, string>>({});
  useEffect(() => {
    let current = true;
    fetch(endpoint.replace(/\/agent\/?$/, "/health"), { headers })
      .then((reply) => (reply.ok ? reply.json() : {}))
      .then((health: { titles?: Record<string, string> }) => current && setTitles(health.titles ?? {}))
      .catch(() => undefined);
    return () => {
      current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [endpoint, headers]);
  return titles;
}

function ToolPart({ toolCallId, toolName, result }: { toolCallId: string; toolName: string; result?: unknown }) {
  const title = useContext(Titles)[toolName] ?? (toolName === "current_user" ? "Проверяю, кто вы" : "Действие в приложении");
  useEffect(() => reportChange(toolCallId, toolName, result), [toolCallId, toolName, result]);
  const running = useAuiState((state) => state.thread.isRunning);
  const paused = useAgUiInterrupts().length > 0;
  // A call paused for consent comes again after the answer; the first copy never gets a result.
  if (result === undefined && !running && !paused) return null;
  return <div className="pnp-tool">{result === undefined ? "⏳" : "✓"} {title}</div>;
}

function Arguments({ args }: { args: [string, unknown][] }) {
  return (
    <ul className="pnp-confirm-args">
      {args.map(([name, value]) => (
        <li key={name}>{name}: {String(value)}</li>
      ))}
    </ul>
  );
}

function UserMessage() {
  return (
    <MessagePrimitive.Root className="pnp-message pnp-user">
      <MessagePrimitive.Parts />
    </MessagePrimitive.Root>
  );
}

function AssistantMessage() {
  return (
    <MessagePrimitive.Root className="pnp-message pnp-assistant">
      <MessagePrimitive.Parts components={{ Text: TextPart, tools: { Fallback: ToolPart } }} />
      <MessagePrimitive.Error>
        <ErrorPrimitive.Root className="pnp-error">
          <ErrorPrimitive.Message />
        </ErrorPrimitive.Root>
      </MessagePrimitive.Error>
    </MessagePrimitive.Root>
  );
}

function Confirmations() {
  const interrupts = useAgUiInterrupts();
  const submit = useAgUiSubmitInterruptResponses();
  const [busy, setBusy] = useState(false);
  if (interrupts.length === 0) return null;

  const answer = async (type: "approve" | "reject") => {
    setBusy(true);
    try {
      await submit(
        interrupts.map((interrupt) => ({
          interruptId: interrupt.id,
          status: "resolved" as const,
          payload: { decisions: actionRequests(interrupt).map(() => ({ type })) },
        })),
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="pnp-confirm" role="alertdialog" aria-label="Подтверждение действия">
      {interrupts.flatMap(actionRequests).map((request, index) => (
        <div key={index}>
          <div className="pnp-confirm-title">{request.description ?? request.name}</div>
          {/* What it is about is said by the assistant in the message above; the exact values are one click away. */}
          {Object.keys(request.args).length > 0 && (
            <details className="pnp-confirm-more">
              <summary>Подробности</summary>
              <Arguments args={Object.entries(request.args)} />
            </details>
          )}
        </div>
      ))}
      <div className="pnp-confirm-actions">
        <button className="pnp-button pnp-button-primary" disabled={busy} onClick={() => answer("approve")}>
          Подтвердить
        </button>
        <button className="pnp-button" disabled={busy} onClick={() => answer("reject")}>
          Отменить
        </button>
      </div>
    </div>
  );
}

function Thread({ placeholder, greeting }: { placeholder: string; greeting: string }) {
  return (
    <ThreadPrimitive.Root className="pnp-thread">
      <ThreadPrimitive.Viewport className="pnp-viewport">
        <ThreadPrimitive.Empty>
          <div className="pnp-empty">{greeting}</div>
        </ThreadPrimitive.Empty>
        <ThreadPrimitive.Messages components={{ UserMessage, AssistantMessage }} />
        <Confirmations />
      </ThreadPrimitive.Viewport>
      <ComposerPrimitive.Root className="pnp-composer">
        <ComposerPrimitive.Input className="pnp-input" rows={1} placeholder={placeholder} />
        <ThreadPrimitive.If running={false}>
          <ComposerPrimitive.Send className="pnp-button pnp-button-primary">➤</ComposerPrimitive.Send>
        </ThreadPrimitive.If>
        <ThreadPrimitive.If running>
          <ComposerPrimitive.Cancel className="pnp-button">■</ComposerPrimitive.Cancel>
        </ThreadPrimitive.If>
      </ComposerPrimitive.Root>
    </ThreadPrimitive.Root>
  );
}

/** Floating chat with the application's AI assistant. */
export function AssistantWidget({
  appId,
  endpoint = "/ai/agent",
  headers,
  title = "Ассистент",
  placeholder = "Напишите сообщение…",
  greeting = "Чем помочь?",
  defaultOpen = false,
  onDataChanged,
}: AssistantWidgetProps) {
  useStyles();
  useEffect(() => {
    if (!onDataChanged) return;
    const listener = (event: Event) => onDataChanged((event as CustomEvent<DataChange>).detail);
    window.addEventListener(DATA_CHANGED_EVENT, listener);
    return () => window.removeEventListener(DATA_CHANGED_EVENT, listener);
  }, [onDataChanged]);
  const [open, setOpen] = useState(defaultOpen);
  const headersKey = JSON.stringify(headers ?? {});
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const [sessionId] = useState(() => {
    if (!globalThis.crypto) return undefined;
    const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  });
  const requestHeaders = useMemo(() => {
    const result = new Headers(JSON.parse(headersKey || "{}"));
    if (appId) result.set("X-PNP-App-ID", appId);
    if (appId && sessionId) result.set("X-PNP-Session-ID", sessionId);
    return Object.fromEntries(result.entries());
  }, [headersKey, appId, sessionId]);
  const agent = useMemo(() => new HttpAgent({ url: endpoint, headers: requestHeaders }), [endpoint, requestHeaders]);
  const runtime = useAgUiRuntime({ agent, joinAdjacentAssistantMessages: true });
  const titles = useTitles(endpoint, requestHeaders);

  // A modal dialog of the application (MUI, Radix and others) pulls focus back into itself when it sees
  // focus land outside. The chat is not part of the dialog, so keep its focus events to itself.
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const element = root.current;
    const keep = (event: Event) => event.stopPropagation();
    element?.addEventListener("focusin", keep);
    return () => element?.removeEventListener("focusin", keep);
  }, []);

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <Titles.Provider value={titles}>
      <div className="pnp-root" ref={root}>
        {open && (
          <section className="pnp-panel" aria-label={title}>
            <header className="pnp-header">
              <span>{title}</span>
              <button className="pnp-close" aria-label="Закрыть" onClick={() => setOpen(false)}>×</button>
            </header>
            <Thread placeholder={placeholder} greeting={greeting} />
          </section>
        )}
        <button className="pnp-launcher" aria-label={title} aria-expanded={open} onClick={() => setOpen(!open)}>
          💬
        </button>
      </div>
      </Titles.Provider>
    </AssistantRuntimeProvider>
  );
}
