import { PRODUCT_NAME } from "../brand";
import { TernMark } from "../brand/TernMark";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Icon } from "../shell/Icon";
import { UnrestrictedBadge } from "../settings/UnrestrictedMode";
import { ConnectorLogo } from "../settings/ConnectorLogo";
import { decisionNeeded, workspaceCopy, WorkspaceText, workspaceTime } from "../ui";
import { ActionCard, ReceiptView } from "./ActionCard";
import {
  AssistantError, call, isReview, UNAVAILABLE, post, summaryOf, supplierNamesFor, transcribe,
  type Brief, type ChatAction, type Context, type InputMode, type Reply,
  type Routine, type StoredMessage, type Suggestion, type Thread,
} from "./assistant";
import { ArrowDownGlyph, CircleButton, StopGlyph } from "./CircleButton";
import { ConnectModelLink } from "./ConnectModelLink";
import { useVoiceSession } from "./useVoiceSession";
import { VoicePill } from "./VoicePill";
import { VoiceSim } from "./VoiceSim";

const CONNECTOR_NAMES: Record<string, string> = { gmail: "Gmail", m365: "Outlook", slack: "Slack", jira: "Jira", linear: "Linear", custom: "custom server" };
const connectorName = (id: string) => CONNECTOR_NAMES[id] ?? id;

type Turn = {
  id: string;
  question: string;
  context: Context;
  inputMode: InputMode;
  answer?: Reply;
  error?: string;
  routine?: Routine;
};
type Session = { draft: string; draftMode?: InputMode; turns: Turn[]; threadId?: string };
const emptySession: Session = { draft: "", turns: [] };
const homeSuggestions: Suggestion[] = [
  { label: "Brief me", prompt: "Brief me on what needs attention" },
  { label: `What has ${PRODUCT_NAME} done?`, prompt: `What has ${PRODUCT_NAME} done?` },
];
const jobSuggestions = (explain: string): Suggestion[] => [
  { label: "Explain it to me", prompt: explain },
  { label: "What’s changed?", prompt: "What has changed on this job?" },
];
const motion = { duration: 420, easing: "cubic-bezier(.2,.8,.2,1)" };
const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const threadInset = 12;

function chatCopy(text: string) {
  return text.replace(/\bNo services are reporting\b/gi, "Connection status is unavailable");
}

function restore(messages: StoredMessage[]): Turn[] {
  const turns: Turn[] = [];
  for (const message of messages) {
    if (message.role === "user") {
      turns.push({
        id: message.id ?? message.message_id ?? crypto.randomUUID(),
        question: (typeof message.content === "string" ? message.content : message.message) ?? "",
        context: message.page_context ?? { view: "chat", job_id: null },
        inputMode: message.input_mode ?? "text",
      });
    } else if (message.role === "assistant") {
      const reply = message.reply ?? (typeof message.content === "object" ? message.content : message);
      const executed = reply.executed ?? [];
      const embedded = (reply.actions ?? []).flatMap(({ receipt }) =>
        receipt && !executed.some((item) => item.action_id === receipt.action_id) ? [receipt] : []);
      const answer = {
        ...reply,
        ...(typeof message.content === "string" && !summaryOf(reply) ? { summary: message.content } : {}),
        ...(embedded.length ? { executed: [...executed, ...embedded] } : {}),
      };
      const turn = turns.at(-1);
      if (turn && !turn.answer) {
        turn.answer = answer;
        turn.context = answer.page_context ?? turn.context;
      }
      else turns.push({
        id: message.id ?? message.message_id ?? crypto.randomUUID(),
        question: "",
        context: answer.page_context ?? { view: "chat", job_id: null },
        inputMode: "text",
        answer,
      });
    }
  }
  return turns.map((turn) => turn.answer ? turn : { ...turn, error: "No response was recorded." });
}

function Chips({ items, disabled, onSend }: { items: Suggestion[]; disabled: boolean; onSend(prompt: string): void }) {
  return <div className="chat-chips">{items.map(({ label, prompt }, index) => (
    <button type="button" key={`${index}:${prompt}`} className="btn small assistant-action chat-chip" disabled={disabled} onClick={() => onSend(prompt)}>
      <span><WorkspaceText text={label} /></span><Icon name="arrow" />
    </button>
  ))}</div>;
}

export function Conversation({ visible, drawer, context, jobTitle, historySlot, explainNonce = 0, onClose, onAction, onReopen, onWorkspaceChanged }: {
  visible: boolean;
  drawer: boolean;
  context: Context;
  jobTitle?: string;
  historySlot: HTMLElement | null;
  /** Bumped by every "Explain it to me" entry point; each bump sends one explain request. */
  explainNonce?: number;
  onClose(): void;
  onAction(action: ChatAction): void;
  onReopen(action: ChatAction): void;
  onWorkspaceChanged?(): void;
}) {
  const key = context.job_id || "workspace";
  const [sessions, setSessions] = useState<Record<string, Session>>({});
  const [brief, setBrief] = useState<Brief | null>(null);
  const [briefError, setBriefError] = useState("");
  const [historyError, setHistoryError] = useState("");
  const [threads, setThreads] = useState<Thread[]>([]);
  const [routines, setRoutines] = useState<Routine[]>([]);
  const [railOpen, setRailOpen] = useState(false);
  const [voiceThread, setVoiceThread] = useState(false);
  const [busy, setBusy] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const [revision, setRevision] = useState(0);
  const [actions, setActions] = useState<Record<string, Parameters<typeof ActionCard>[0]["progress"]>>({});
  const controller = useRef<AbortController | null>(null);
  const historyLoad = useRef<AbortController | null>(null);
  const railRef = useRef<HTMLElement>(null);
  const mobileHistory = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const pendingVoice = useRef<HTMLDivElement>(null);
  const pendingHovered = useRef(false);
  const pendingFocused = useRef(false);
  const scroll = useRef<HTMLDivElement>(null);
  const newestReply = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const [awayFromLatest, setAwayFromLatest] = useState(false);
  const origin = useRef<{ composer: DOMRect } | null>(null);
  const sendVoice = useRef<(text: string) => void>(() => {});
  const explainSeen = useRef(explainNonce);
  const voice = useVoiceSession({ transcribe, onSend: (text) => sendVoice.current(text) });
  const session = sessions[key] ?? emptySession;
  const inThread = session.turns.length > 0 || voiceThread;
  const available = brief?.status?.chat.available !== false;
  const pending = busy || !available;
  const suppliers = supplierNamesFor(brief?.requests ?? [], context.job_id);

  const patch = (update: (old: Session) => Session, target = key) =>
    setSessions((old) => ({ ...old, [target]: update(old[target] ?? emptySession) }));

  useEffect(() => {
    if (!visible) return;
    let active = true;
    let request = 0;
    const load = () => {
      const current = ++request;
      const query = new URLSearchParams({ view: context.view });
      if (context.job_id) query.set("job", context.job_id);
      void call<Brief>(`brief?${query}`).then((data) => {
        if (active && current === request) {
          setBrief(data);
          setBriefError("");
        }
      }).catch((error: Error) => {
        if (active && current === request) setBriefError(error.message);
      });
    };
    setBrief(null);
    setBriefError("");
    load();
    const timer = window.setInterval(load, 8000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [visible, context.job_id, context.view, revision]);

  useEffect(() => {
    if (!visible || drawer) return;
    const abort = new AbortController();
    const load = async () => {
      const list = await call<Thread[]>("threads?limit=4", { signal: abort.signal });
      if (abort.signal.aborted) return;
      setThreads(list.slice(0, 4));
      setHistoryError("");
      if (list.length === 0) { setRoutines([]); return; }
      try {
        const saved = await call<Routine[]>("routines", { signal: abort.signal });
        if (!abort.signal.aborted) setRoutines(saved);
      } catch (error) {
        if (!abort.signal.aborted && error instanceof AssistantError && error.status === 404) setRoutines([]);
        else if (!abort.signal.aborted) setHistoryError((error as Error).message);
      }
    };
    void load().catch((error: Error) => {
      if (abort.signal.aborted) return;
      if (error instanceof AssistantError && error.status === 404) {
        setThreads([]);
        setRoutines([]);
      } else setHistoryError(error.message);
    });
    return () => abort.abort();
  }, [visible, drawer, revision]);

  useEffect(() => {
    const element = dialog.current;
    if (visible && drawer && !element?.open) element?.showModal();
    return () => { if (element?.open) element.close(); };
  }, [visible, drawer]);

  useEffect(() => () => {
    controller.current?.abort();
    historyLoad.current?.abort();
  }, []);
  useEffect(() => {
    if (!railOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!railRef.current?.contains(event.target as Node) && !mobileHistory.current?.contains(event.target as Node)) {
        setRailOpen(false);
      }
    };
    const onEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      setRailOpen(false);
      const mobile = mobileHistory.current;
      if (mobile?.getClientRects().length) mobile.focus();
      else railRef.current?.querySelector<HTMLButtonElement>(".history-rail-toggle")?.focus();
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onEscape);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onEscape);
    };
  }, [railOpen]);
  const voiceCleanup = useRef(voice);
  voiceCleanup.current = voice;
  // Barge-in: Escape anywhere, or the first key typed into the composer, cuts the spoken reply at once.
  useEffect(() => {
    if (voice.state !== "speaking") return;
    const onKey = (event: KeyboardEvent) => {
      const typing = event.key.length === 1 && !event.metaKey && !event.ctrlKey && !event.altKey;
      if (event.key !== "Escape" && !typing) return;
      voiceCleanup.current.stopSpeaking();
      if (event.key === "Escape") event.stopPropagation();
    };
    document.addEventListener("keydown", onKey, true);
    return () => document.removeEventListener("keydown", onKey, true);
  }, [voice.state]);
  useEffect(() => {
    if (visible) return () => {
      const current = voiceCleanup.current;
      current.cancelPending();
      current.stop();
      current.stopSpeaking();
      setVoiceThread(false);
      setRailOpen(false);
      setAnnouncement("");
    };
  }, [visible, key, drawer]);

  function rememberLayout() {
    if (!inThread && form.current && !reducedMotion()) {
      origin.current = { composer: form.current.getBoundingClientRect() };
    }
  }

  useLayoutEffect(() => {
    if (voice.heardSpeech && visible && !inThread) {
      rememberLayout();
      setVoiceThread(true);
    }
  }, [voice.heardSpeech, visible, inThread]);

  useLayoutEffect(() => {
    const before = origin.current;
    origin.current = null;
    if (!inThread || !before || reducedMotion() || !form.current) return;
    const to = form.current.getBoundingClientRect();
    form.current.animate(
      [{ transform: `translate(${before.composer.x - to.x}px,${before.composer.y - to.y}px)` }, { transform: "none" }],
      motion,
    );
  }, [inThread]);

  useLayoutEffect(() => {
    const mic = form.current?.querySelector<HTMLButtonElement>(".voice-gem-button");
    if (voice.state !== "pending-send") {
      pendingHovered.current = false;
      // The strip empties when the message goes or is dropped: keep keyboard focus on the mic, not <body>.
      const active = document.activeElement;
      if (pendingFocused.current && (!active || active === document.body || pendingVoice.current?.contains(active))) {
        mic?.focus({ preventScroll: true });
      }
      pendingFocused.current = false;
      return;
    }
    const hovered = Boolean(pendingVoice.current?.matches(":hover"));
    pendingHovered.current = hovered;
    if (hovered) voice.pausePending(true);
    // Keyboard users land on the strip (Enter sends now, Esc cancels, Tab reaches Cancel/Edit/Send). Focus on the
    // strip itself does not hold the countdown, so finishing with Enter still auto-sends.
    if (document.activeElement === mic && mic?.matches(":focus-visible")) {
      pendingVoice.current?.focus({ preventScroll: true });
    }
  }, [voice.state]);

  useLayoutEffect(() => {
    if (railOpen && document.activeElement === mobileHistory.current) {
      railRef.current?.querySelector<HTMLButtonElement>(".history-items button")?.focus();
    }
  }, [railOpen]);

  useLayoutEffect(() => {
    const element = input.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${element.scrollHeight}px`;
  }, [session.draft, visible, drawer, inThread]);

  function latestPosition() {
    const viewport = scroll.current;
    const reply = newestReply.current;
    if (!viewport || !reply) return 0;
    return viewport.scrollTop + reply.getBoundingClientRect().top - viewport.getBoundingClientRect().top - threadInset;
  }

  function followLatest() {
    scroll.current?.scrollTo({ top: latestPosition(), behavior: "instant" });
  }

  function updateFollow() {
    const viewport = scroll.current;
    if (!viewport) return;
    follow.current = viewport.scrollTop >= latestPosition() - 24;
    setAwayFromLatest(!follow.current);
  }

  function jumpToLatest() {
    follow.current = true;
    setAwayFromLatest(false);
    followLatest();
    newestReply.current?.focus({ preventScroll: true });
  }

  const lastTurn = session.turns.at(-1);
  useLayoutEffect(() => {
    const viewport = scroll.current;
    if (!visible || !viewport) return;
    const size = () => viewport.style.setProperty("--chat-follow-height", `${viewport.clientHeight - 2 * threadInset}px`);
    size();
    const observer = new ResizeObserver(size);
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [visible, inThread]);
  useLayoutEffect(() => {
    if (visible && follow.current) followLatest();
  }, [visible, lastTurn, actions]);

  async function openThread(thread: Thread) {
    if (controller.current) return;
    const abort = new AbortController();
    historyLoad.current?.abort();
    historyLoad.current = abort;
    setHistoryError("");
    try {
      const data = await call<{ id: string; messages: StoredMessage[] }>(`threads/${encodeURIComponent(thread.id)}`, { signal: abort.signal });
      if (abort.signal.aborted) return;
      rememberLayout();
      follow.current = true;
      setAwayFromLatest(false);
      patch(() => ({ draft: "", threadId: data.id, turns: restore(data.messages) }));
      setAnnouncement("");
      setRailOpen(false);
      input.current?.focus({ preventScroll: true });
    } catch (error) {
      if (!abort.signal.aborted) setHistoryError((error as Error).message);
    } finally {
      if (historyLoad.current === abort) historyLoad.current = null;
    }
  }

  async function refreshActionStates(threadId: string) {
    try {
      const { messages } = await call<{ messages: StoredMessage[] }>(`threads/${encodeURIComponent(threadId)}`);
      const updates = restore(messages).flatMap((entry) => entry.answer?.actions ?? [])
        .filter((action) => action.state === "stale" || action.state === "expired");
      if (!updates.length) return;
      setActions((old) => {
        const next = { ...old };
        for (const action of updates) next[`${threadId}:${action.id}`] = { state: action.state };
        return next;
      });
    } catch {
      // A refresh failure cannot be used as proof that the review changed.
    }
  }

  async function send(text = session.draft, inputMode: InputMode = "text", retry?: Turn, routine?: Routine, page = context) {
    const message = text.trim();
    if (!message || controller.current || !available || !visible) return;
    historyLoad.current?.abort();
    if (inputMode === "text" && ["listening", "transcribing", "pending-send"].includes(voice.state)) {
      voice.stop();
    }
    const turn: Turn = {
      id: retry?.id ?? crypto.randomUUID(),
      question: message,
      context: retry?.context ?? { ...page },
      inputMode,
      routine,
    };
    const abort = new AbortController();
    controller.current = abort;
    rememberLayout();
    setBusy(true);
    setAnnouncement("");
    patch((s) => ({
      ...s,
      ...(!retry && !routine && text === s.draft ? { draft: "", draftMode: undefined } : {}),
      turns: retry ? s.turns.map((t) => t.id === retry.id ? turn : t) : [...s.turns, turn],
    }));
    try {
      const answer = routine
        ? await post<Reply>(`routines/${encodeURIComponent(routine.id)}/run`, { thread_id: session.threadId, input_mode: "text" }, abort.signal)
        : await post<Reply>("chat", {
          message,
          page_context: turn.context,
          thread_id: session.threadId,
          input_mode: inputMode,
          ...(session.threadId ? {} : {
            history: session.turns.filter((t) => t.answer).slice(-8).flatMap((t) => [
              { role: "user", content: t.question },
              { role: "assistant", content: summaryOf(t.answer!) },
            ]),
          }),
        }, abort.signal);
      patch((s) => ({
        ...s,
        threadId: answer.thread_id ?? s.threadId,
        turns: s.turns.map((t) => t.id === turn.id ? { ...t, answer } : t),
      }));
      if (voiceVisible.current === key) {
        const spoken = workspaceCopy(chatCopy(summaryOf(answer)), suppliers).replace(/\(SYNTHETIC\)/gi, "Synthetic");
        setAnnouncement([spoken, `${PRODUCT_NAME}’s reply is complete.`].filter(Boolean).join(" "));
      }
      for (const receipt of answer.executed ?? []) {
        if (typeof receipt.action_id === "string") {
          const actionKey = `${answer.thread_id ?? session.threadId}:${receipt.action_id}`;
          setActions((old) => ({ ...old, [actionKey]: { ...old[actionKey], state: "done", receipt } }));
        }
      }
      setRevision((old) => old + 1);
      const outcomeKind = answer.outcome?.kind;
      if (
        (answer.executed && answer.executed.length > 0) ||
        (outcomeKind && outcomeKind !== "none" && outcomeKind !== "staged")
      ) {
        onWorkspaceChanged?.();
      }
      if (inputMode === "text" && session.threadId) void refreshActionStates(session.threadId);
      if (inputMode === "voice" && voiceVisible.current === key) {
        const currentVoice = voiceCleanup.current;
        // An empty summary keeps a muted hands-free session moving without synthesizing speech.
        currentVoice.speak(currentVoice.muted ? "" : workspaceCopy(chatCopy(answer.spoken_summary ?? ""), suppliers));
      }
    } catch (error) {
      const errorMessage = abort.signal.aborted
        ? "Response stopped."
        : error instanceof AssistantError && error.status === 503
          ? UNAVAILABLE
          : (error as Error).message;
      patch((s) => ({ ...s, turns: s.turns.map((t) => t.id === turn.id ? { ...t, error: errorMessage } : t) }));
      if (!abort.signal.aborted && error instanceof AssistantError && error.code === "STALE") {
        setRevision((old) => old + 1);
        if (session.threadId) void refreshActionStates(session.threadId);
      }
    } finally {
      if (controller.current === abort) {
        controller.current = null;
        setBusy(false);
      }
    }
  }

  const voiceVisible = useRef<string | null>(null);
  voiceVisible.current = visible ? key : null;
  sendVoice.current = (text) => void send(text, "voice");
  const sendDraft = () => void send(session.draft, session.draftMode ?? "text");
  const activateVoice = () => {
    // Stopping talkback or a pending send must work even when transcription (STT) is not configured.
    if (voice.state === "speaking") voice.stopSpeaking();
    else if (voice.state === "pending-send") voice.cancelPending();
    else if (brief?.status?.voice.available === false) return;
    else if (voice.state === "listening") finishVoice();
    else if (!busy && voice.state !== "transcribing") voice.start();
  };
  const voiceCovered = voice.state === "listening" || voice.state === "transcribing";
  const openReview = (action: ChatAction) => {
    if (action.job_id) onAction(action);
  };
  const request = brief?.requests.find((item) => item.hitl_id === context.request_id);
  const job = jobTitle || brief?.jobs.find((item) => item.job_id === context.job_id)?.goal_text;
  const status = briefError || (brief
    ? brief.total_requests > 0
      ? `${brief.total_requests} ${brief.total_requests === 1 ? "request" : "requests"} to review`
      : "You’re caught up on reviews"
    : "Checking your workspace…");
  const home = !drawer && !inThread;
  const { receiptsByAction, reviewsByAction, lastReceiptTurn, lastActionTurn } = useMemo(() => {
    const receipts = new Map<string, NonNullable<Reply["executed"]>[number]>();
    const reviews = new Map<string, NonNullable<Reply["review"]>>();
    const receiptTurns = new Map<string, number>();
    const actionTurns = new Map<string, number>();
    session.turns.forEach((turn, turnIndex) => {
      for (const receipt of turn.answer?.executed ?? []) {
        if (typeof receipt.action_id === "string") {
          receipts.set(receipt.action_id, receipt);
          receiptTurns.set(receipt.action_id, turnIndex);
        }
      }
      const turnActions = turn.answer?.actions ?? [];
      turnActions.forEach((action) => actionTurns.set(action.id, turnIndex));
      if (turn.answer?.review) {
        const staged = turnActions.filter((item) => item.money && item.state === "staged");
        const money = turnActions.filter((item) => item.money);
        const target = staged.length === 1 ? staged[0] : (!staged.length && money.length === 1 ? money[0] : undefined);
        if (target) reviews.set(target.id, turn.answer.review);
      }
    });
    return { receiptsByAction: receipts, reviewsByAction: reviews, lastReceiptTurn: receiptTurns, lastActionTurn: actionTurns };
  }, [session.turns]);
  const resetConversation = () => {
    historyLoad.current?.abort();
    patch(() => emptySession);
    follow.current = true;
    setAwayFromLatest(false);
    voice.stop();
    setVoiceThread(false);
    setRailOpen(false);
    setAnnouncement("");
    input.current?.focus({ preventScroll: true });
  };
  // Tap: end the turn, then the short pending window (Cancel/Edit). Enter (sendNow): send as soon as transcribed.
  // Esc (cancelVoice) discards it.
  const finishVoice = (sendNow = false) => {
    voice.finish(sendNow);
    form.current?.querySelector<HTMLButtonElement>(".voice-gem-button, .voice-cover-hit")?.focus({ preventScroll: true });
  };
  const cancelVoice = () => {
    voice.stop();
    form.current?.querySelector<HTMLButtonElement>(".voice-gem-button, .voice-cover-hit")?.focus({ preventScroll: true });
  };
  // "Explain it to me": the page opens the chat and this sends the request at once, carrying the page context.
  const explainMessage = `Explain ${jobTitle || (context.job_id ? "this job" : "this page")}`;
  useEffect(() => {
    if (!visible || explainNonce === explainSeen.current) return;
    explainSeen.current = explainNonce;
    void send(explainMessage);
  }, [visible, explainNonce]);

  if (!visible) return null;

  const content = (
    <div className={`conversation ${inThread ? "is-thread" : "is-stage"}${drawer ? " is-contextual" : ""}`}
      onKeyDown={(event) => {
        const plainEnter = event.key === "Enter" && !event.shiftKey && !event.metaKey && !event.ctrlKey && !event.altKey;
        if (plainEnter && voice.state === "listening") {
          event.preventDefault();
          event.stopPropagation();
          finishVoice(true);
          return;
        }
        if (plainEnter && voice.state === "transcribing") {
          event.preventDefault();
          event.stopPropagation();
          voice.sendWhenReady();
          return;
        }
        // In the pending window, Enter sends now, except on the Cancel/Edit/Send buttons, which keep their own action.
        if (plainEnter && voice.state === "pending-send" && !(event.target instanceof HTMLButtonElement)) {
          event.preventDefault();
          event.stopPropagation();
          voice.sendPendingNow();
          return;
        }
        if (event.key === "Escape" && ["listening", "transcribing", "pending-send"].includes(voice.state)) {
          event.preventDefault();
          event.stopPropagation();
          cancelVoice();
        }
      }}>
      <div className="sr" aria-live="polite" aria-atomic="true" data-answer-announcement>{announcement}</div>
      {drawer && (
        <header className="context-chat-heading">
          <div><strong>{job || `Ask ${PRODUCT_NAME}`}</strong><p><WorkspaceText text={[{ hitl: "Requests", summary: "Job overview", citations: "Evidence", dag: "Workflow", actions: "Inbox" }[context.view] ?? context.view, request?.display_title || request?.title || (context.request_id ? "Review request" : "")].filter(Boolean).join(" · ")} suppliers={suppliers} /></p></div>
          <UnrestrictedBadge />
          <button type="button" className="btn ghost icon-only" aria-label="Close chat" onClick={onClose}><Icon name="close" /></button>
        </header>
      )}
      {!drawer && threads.length > 0 && historySlot && createPortal(
        <button ref={mobileHistory} type="button" className="btn ghost topbar-history" aria-label="History, recent chats"
          title="Recent chats" aria-expanded={railOpen} aria-controls="recent-chats" onClick={() => setRailOpen(!railOpen)}>
          <Icon name="clock" /><span>History</span>
        </button>, historySlot,
      )}
      {!drawer && (threads.length > 0 || inThread) && (
        <aside ref={railRef} id="recent-chats" className="history-rail" aria-label="Chat history" data-open={railOpen} data-thread={inThread} data-history={threads.length > 0}>
          <div className="history-controls">
            <CircleButton size="rail" className="history-new" tip="New conversation" aria-label="New conversation" disabled={busy} onClick={resetConversation}><Icon name="plus" /></CircleButton>
            {threads.length > 0 && <CircleButton size="rail" className="history-rail-toggle" tip="Recent chats" aria-label="Recent chats" aria-expanded={railOpen} onClick={() => setRailOpen(!railOpen)}><Icon name="clock" /></CircleButton>}
            {railOpen && <strong>Recent chats</strong>}
          </div>
          {railOpen && (
            <div className="history-drawer-body">
              <div className="history-items">
                {threads.map((thread) => (
                  <button key={thread.id} type="button" className="btn ghost" aria-current={thread.id === session.threadId ? "true" : undefined} disabled={busy} onClick={() => void openThread(thread)}>
                    <span><WorkspaceText text={thread.title} suppliers={suppliers} /></span>{thread.preview && <small><WorkspaceText text={thread.preview} suppliers={suppliers} /></small>}
                  </button>
                ))}
              </div>
              {routines.length > 0 && (
                <div className="routine-items">
                  <h2>Routines</h2>
                  {routines.map((routine) => (
                    <button key={routine.id} type="button" className="btn ghost routine-button" disabled={pending} onClick={() => {
                      setRailOpen(false);
                      void send(routine.prompt, "text", undefined, routine);
                    }}>
                      <span><strong>{routine.title}</strong><small>Saved prompt</small></span>
                      <span className="routine-run">Run again<Icon name="arrow" /></span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
        </aside>
      )}
      {!drawer && historyError && <p className="history-error chat-error" role="alert">{historyError}</p>}
      {home && (
        <div className="home-intro">
          <h1>How can I help?</h1>
          <p role="status">{status}</p>
        </div>
      )}
      {inThread && (
        <div className="chat-scroll" ref={scroll} onScroll={updateFollow}>
          <div className="chat-transcript" aria-label="Conversation">
            {session.turns.map((turn, turnIndex) => {
              const reply = turn.answer;
              const executed = reply?.executed ?? [];
              const tapped = (reply?.actions ?? []).flatMap((action) => {
                const progress = actions[`${reply?.thread_id ?? session.threadId}:${action.id}`];
                return progress?.receipt && !receiptsByAction.has(action.id) && lastActionTurn.get(action.id) === turnIndex
                  ? [{ receipt: progress.receipt, outcome: progress.outcome }] : [];
              });
              const receipts = [...executed
                .filter((receipt) => typeof receipt.action_id !== "string" || lastReceiptTurn.get(receipt.action_id) === turnIndex)
                .map((receipt, index) => ({ receipt, outcome: index === 0 ? reply?.outcome : undefined })), ...tapped];
              const result = receipts.find(({ receipt }) => receipt.kind === "approve")?.receipt;
              const outcomeOnly = !executed.length && !tapped.length && reply?.outcome?.receipt_ids?.length ? reply.outcome : undefined;
              const nextSteps: Suggestion[] | undefined = result ? [{
                label: result.purchase_order_draft ? "Review the draft and next steps" : "Check the approval result",
                prompt: result.purchase_order_draft ? "Summarize the purchase order draft and what I need to do next." : "What happened after this approval, and what should I do next?",
              }] : undefined;
              const nextContext = typeof result?.job_id === "string" ? { view: "detail", job_id: result.job_id } : context;
              return (
              <article className="chat-turn" key={turn.id}>
                {turn.question && <p className="user-message">{turn.question}</p>}
                <div className="chat-follow-target" tabIndex={turn === lastTurn ? -1 : undefined} ref={turn === lastTurn ? newestReply : undefined}>
                {turn.answer ? (
                  <div className="amber-message">
                    <header className="answer-meta"><TernMark size={24} /><strong>{PRODUCT_NAME}</strong></header>
                    {!!turn.answer.connectors_used?.length && (
                      <p className="connectors-used" aria-label="Connected apps used for this answer">
                        {turn.answer.connectors_used.map((u, i) => (
                          <span key={i} className={`connector-used-chip${u.ok ? "" : " failed"}`}>
                            <ConnectorLogo id={u.connector} label={connectorName(u.connector)} size="sm" />
                            Used {connectorName(u.connector)} · <span className="mono">{u.tool}</span>{u.ok ? "" : " (failed)"}
                          </span>
                        ))}
                      </p>
                    )}
                    {!executed.length && !tapped.length && !outcomeOnly && summaryOf(turn.answer) && <p className="answer-summary"><WorkspaceText text={chatCopy(summaryOf(turn.answer))} suppliers={suppliers} /></p>}
                    {receipts.map(({ receipt, outcome }, index) =>
                      <ReceiptView key={index} receipt={receipt} summary={outcome?.text || (receipt.status === "APPROVED" ? "Approval recorded." : undefined)} suppliers={suppliers} />)}
                    {outcomeOnly && <ReceiptView receipt={{ receipt_ids: outcomeOnly.receipt_ids }} summary={outcomeOnly.text} suppliers={suppliers} />}
                    {nextSteps && <Chips items={nextSteps} disabled={pending} onSend={(prompt) => void send(prompt, "text", undefined, undefined, nextContext)} />}
                    {turn.answer.actions?.map((action) => {
                      const actionKey = `${turn.answer?.thread_id ?? session.threadId}:${action.id}`;
                      const receipt = receiptsByAction.get(action.id);
                      const stagedActions = turn.answer?.actions?.filter((item) => item.money && item.state === "staged");
                      const moneyActions = turn.answer?.actions?.filter((item) => item.money);
                      const reviewTarget = stagedActions?.length === 1
                        ? stagedActions[0]
                        : (!stagedActions?.length && moneyActions?.length === 1 ? moneyActions[0] : undefined);
                      const review = (reviewTarget?.id === action.id ? turn.answer?.review : undefined)
                        ?? (action.money && action.state === "staged" ? reviewsByAction.get(action.id) : undefined);
                      return <ActionCard key={action.id} action={action} threadId={session.threadId} disabled={busy} review={review} suppliers={action.job_id ? supplierNamesFor(brief?.requests ?? [], action.job_id) : suppliers}
                        progress={receipt ? { ...actions[actionKey], state: "done", receipt } : actions[actionKey]}
                        onProgress={(value) => {
                          setActions((old) => ({ ...old, [actionKey]: value }));
                          setRevision((old) => old + 1);
                          if (value.state === "done" || value.receipt) {
                            if (value.outcome?.text) setAnnouncement(workspaceCopy(value.outcome.text, suppliers).replace(/\(SYNTHETIC\)/gi, "Synthetic"));
                            onWorkspaceChanged?.();
                          }
                        }} onOpen={openReview} onReopen={onReopen} />;
                    })}
                    {turn.answer.sections?.map((section, index) => {
                      const title = section.title ?? section.heading ?? "";
                      const body = <>
                        {section.body && <p><WorkspaceText text={chatCopy(section.body)} suppliers={suppliers} /></p>}
                        {!!section.bullets?.length && <ul>{section.bullets.map((item, index) => <li key={index}><WorkspaceText text={chatCopy(item)} suppliers={suppliers} /></li>)}</ul>}
                      </>;
                      return /^(technical (details|data)|raw (data|receipts?))$/i.test(title.trim())
                        ? <details className="chat-disclosure" key={index}><summary>{title}</summary>{body}</details>
                        : <section className="answer-section" key={index}>
                          {title && <h3><WorkspaceText text={chatCopy(title)} suppliers={suppliers} /></h3>}
                          {body}
                        </section>;
                    })}
                    <details className="chat-disclosure">
                      <summary>Context &amp; sources</summary>
                      <p>{(turn.answer.page_context ?? turn.context).job_id ? brief?.jobs.find((item) => item.job_id === (turn.answer?.page_context ?? turn.context).job_id)?.goal_text || (turn.answer.page_context ?? turn.context).job_id : "Visible workspace jobs"}</p>
                      {turn.answer.as_of && <p>Workspace snapshot <time dateTime={turn.answer.as_of}>{workspaceTime(turn.answer.as_of)}</time></p>}
                      {(turn.answer.page_context ?? turn.context).request_id && <p>Request {(turn.answer.page_context ?? turn.context).request_id}</p>}
                    </details>
                    {(() => {
                      const suggestions = nextSteps ? undefined : turn.answer.suggestions ?? turn.answer.follow_ups?.map((prompt) => ({ label: prompt, prompt }));
                      const routine = routines.find((item) => item.id === turn.answer?.routine_id);
                      if (!suggestions?.length && !routine) return null;
                      return <div className="chat-suggestions">
                        <h3>Suggested next</h3>
                        {routine && <button type="button" className="btn small" disabled={pending} onClick={() => void send(routine.prompt, "text", undefined, routine)}>Use your routine</button>}
                        {!!suggestions?.length && <Chips items={suggestions} disabled={pending} onSend={(prompt) => void send(prompt)} />}
                      </div>;
                    })()}
                  </div>
                ) : turn.error ? (
                  <div className="chat-error" role="alert">
                    <p>{turn.error}{turn.error === UNAVAILABLE && <> <ConnectModelLink /></>}</p>
                    <button type="button" className="btn small" disabled={pending} onClick={() => void send(turn.question, turn.inputMode, turn, turn.routine)}>Retry</button>
                  </div>
                ) : <p className="assistant-working" role="status"><span className="working-dot" />Reading your workspace…</p>}
                </div>
              </article>
              );
            })}
          </div>
        </div>
      )}
      {inThread && awayFromLatest && <div className="chat-jump">
        <CircleButton size="jump" tip="Jump to latest message" aria-label="Jump to latest message" onClick={jumpToLatest}><ArrowDownGlyph /></CircleButton>
      </div>}
      {drawer && !inThread && <div className="context-suggestions"><Chips items={jobSuggestions(explainMessage)} disabled={pending} onSend={(prompt) => void send(prompt)} /></div>}
      <form className="chat-composer" ref={form} data-voice-covered={voiceCovered ? "true" : "false"} data-pending={voice.state === "pending-send" ? "true" : "false"} data-tts-engine={voice.engine || undefined} onSubmit={(event) => { event.preventDefault(); sendDraft(); }}>
        <VoicePill
          size="gem"
          state={voice.state}
          level={voice.level}
          covered={voiceCovered}
          disabled={brief?.status?.voice.available === false && voice.state !== "speaking" && voice.state !== "pending-send"}
          onActivate={activateVoice}
          onStop={voice.state === "listening" ? () => finishVoice() : cancelVoice}
          composerRef={form}
        />
        <textarea ref={input} inert={voiceCovered} aria-hidden={voiceCovered || undefined} aria-label={`Message ${PRODUCT_NAME}`} placeholder={context.job_id ? "Ask about this job…" : `Message ${PRODUCT_NAME}…`} rows={1} maxLength={8000} value={session.draft}
          onChange={(event) => {
            const draft = event.currentTarget.value;
            patch((s) => ({ ...s, draft, draftMode: draft.trim() ? s.draftMode : undefined }));
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              sendDraft();
            }
          }}
        />
        <div ref={pendingVoice} className="voice-status" data-active={voice.state === "pending-send" ? "true" : undefined} inert={voiceCovered} aria-hidden={voiceCovered || undefined}
          tabIndex={voice.state === "pending-send" ? -1 : undefined}
          // Hold the countdown while a control inside the strip (Cancel/Edit/Send) has focus, or the pointer is over it.
          onFocus={(event) => {
            pendingFocused.current = true;
            if (event.target !== event.currentTarget) voice.pausePending(true);
          }}
          onBlur={(event) => {
            const next = event.relatedTarget;
            if (next && !event.currentTarget.contains(next)) pendingFocused.current = false;
            const controlFocused = next !== event.currentTarget && event.currentTarget.contains(next);
            if (!controlFocused && !pendingHovered.current) voice.pausePending(false);
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.repeat && event.target === event.currentTarget && voice.state === "pending-send") {
              event.preventDefault();
              event.stopPropagation();
              voice.sendPendingNow();
            }
          }}
          onPointerEnter={(event) => {
            if (event.pointerType === "touch") return;
            pendingHovered.current = true;
            voice.pausePending(true);
          }}
          onPointerLeave={(event) => {
            pendingHovered.current = false;
            const active = document.activeElement;
            if (active === event.currentTarget || !event.currentTarget.contains(active)) voice.pausePending(false);
          }}>
          <span className="voice-status-text" aria-live="polite" aria-atomic="true">{voice.state === "pending-send" ? `${voice.pendingPaused ? "Paused ·" : "Sending…"} ${voice.pendingText}` : ""}</span>
          {voice.state === "pending-send" && <>
            <button type="button" className="btn small" onClick={cancelVoice}>Cancel</button>
            <button type="button" className="btn small" onClick={() => {
              const text = voice.takePendingForEdit();
              patch((s) => ({ ...s, draftMode: "voice", draft: [s.draft.trim(), text].filter(Boolean).join(" ") }));
              requestAnimationFrame(() => input.current?.focus());
            }}>Edit</button>
            <button type="button" className="btn small" onClick={() => voice.sendPendingNow()}>Send</button>
          </>}
        </div>
        <div className="composer-controls" inert={voiceCovered} aria-hidden={voiceCovered || undefined}>
          {busy ? <CircleButton size="send" className="chat-stop" aria-label="Stop response" tip="Stop" onClick={() => {
            controller.current?.abort();
            voice.stop();
          }}><StopGlyph /></CircleButton>
            : <CircleButton size="send" tone="primary" type="submit" className="chat-send" disabled={!session.draft.trim() || !available} aria-label="Send message"><Icon name="send" /></CircleButton>}
        </div>
        {(!available || voice.error || brief?.status?.voice.available === false) && <p className="composer-note chat-error" role="status">
          {!available ? <ConnectModelLink /> : voice.error || "Voice is unavailable"}
        </p>}
      </form>
      <VoiceSim disabled={busy || !available} onSay={(said) => { voiceCleanup.current.stopSpeaking(); sendVoice.current(said); }} />
      {home && (
        <div className="home-work">
          {!!brief?.requests.length && !briefError && (
            <section aria-labelledby="needs-heading">
              <h2 id="needs-heading">{decisionNeeded}</h2>
              <div className="home-requests">
                {brief.requests.slice(0, 3).map((item) => {
                  const action = brief.actions.find((candidate) => candidate.request_id === item.hitl_id && isReview(candidate));
                  const label = item.display_title ?? item.title;
                  const jobGoal = brief.jobs.find((job) => job.job_id === item.job_id)?.goal_text;
                  return action ? (
                    <button type="button" className="home-request" key={item.hitl_id} onClick={() => openReview(action)}>
                      <span className="assistant-card-icon"><Icon name="inbox" /></span>
                      <span><strong><WorkspaceText text={label} suppliers={suppliers} /></strong>{jobGoal && <small>{jobGoal}</small>}</span>
                      <Icon name="arrow" />
                    </button>
                  ) : (
                    <article className="home-request" key={item.hitl_id}>
                      <span className="assistant-card-icon"><Icon name="inbox" /></span>
                      <div><h3><WorkspaceText text={label} suppliers={suppliers} /></h3>{jobGoal && <p>{jobGoal}</p>}</div>
                    </article>
                  );
                })}
              </div>
            </section>
          )}
          <Chips items={homeSuggestions} disabled={pending} onSend={(prompt) => void send(prompt)} />
        </div>
      )}
    </div>
  );

  return drawer ? <dialog ref={dialog} className="context-dialog" aria-label={`Ask ${PRODUCT_NAME} in context`} onCancel={onClose}>{content}</dialog> : content;
}
