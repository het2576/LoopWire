"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import QrCode from "@/components/QrCode";
import { issueTelegramCode, telegramConnected } from "@/lib/actions";
import type { ConnectionCode } from "@/lib/api";

type Phase = "loading" | "ready" | "connected" | "error" | "idle";

const POLL_MS = 2000;
// An idle tab stops minting fresh codes after this many automatic refreshes
// (~1h) and waits for a click instead of polling forever.
const MAX_AUTO_REFRESHES = 4;

function formatCode(code: string) {
  return `${code.slice(0, 4)}-${code.slice(4)}`;
}

function formatClock(ms: number) {
  const s = Math.max(0, Math.ceil(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** Scan → tap Start → done. Mints a single-use t.me deep link, shows it as a
 * QR code (desktop) or an "Open in Telegram" button (phone), and watches for
 * the bot to redeem it so the page flips to connected on its own. */
export default function TelegramConnect() {
  const router = useRouter();
  const [phase, setPhase] = useState<Phase>("loading");
  const [link, setLink] = useState<ConnectionCode | null>(null);
  const [expiresAt, setExpiresAt] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const [copied, setCopied] = useState(false);
  const request = useRef(0);
  const refreshes = useRef(0);

  const issue = useCallback(async () => {
    const id = ++request.current;
    const res = await issueTelegramCode().catch(() => null);
    if (id !== request.current) return; // a newer code superseded this one
    if (!res) {
      setPhase("error");
      return;
    }
    setLink(res);
    // Count down from receipt, not the server clock, so skew can't make a
    // fresh code look expired.
    setExpiresAt(Date.now() + res.expires_in_minutes * 60_000 - 5_000);
    setPhase("ready");
  }, []);

  useEffect(() => {
    const pending = request;
    // issue() only sets state after awaiting the server action - a fetch on mount.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void issue();
    // Bumping the counter drops any in-flight response after unmount (and the
    // first of React's two dev-mode effect runs, whose code is already stale).
    return () => {
      pending.current++;
    };
  }, [issue]);

  // Countdown + automatic refresh when the code lapses.
  useEffect(() => {
    if (phase !== "ready") return;
    const t = setInterval(() => {
      const n = Date.now();
      setNow(n);
      if (n >= expiresAt) {
        if (refreshes.current < MAX_AUTO_REFRESHES && document.visibilityState === "visible") {
          refreshes.current++;
          void issue();
        } else {
          setPhase("idle");
        }
      }
    }, 1000);
    return () => clearInterval(t);
  }, [phase, expiresAt, issue]);

  // Watch for the bot to redeem the code. Checks immediately on returning to
  // the tab - the usual path on a phone is Telegram → back to the browser.
  useEffect(() => {
    if (phase !== "ready") return;
    let busy = false;
    const check = async () => {
      if (busy || document.visibilityState !== "visible") return;
      busy = true;
      const linked = await telegramConnected().catch(() => null);
      busy = false;
      if (linked) {
        setPhase("connected");
        setTimeout(() => router.refresh(), 2200);
      }
    };
    const t = setInterval(check, POLL_MS);
    document.addEventListener("visibilitychange", check);
    return () => {
      clearInterval(t);
      document.removeEventListener("visibilitychange", check);
    };
  }, [phase, router]);

  async function copyCommand() {
    if (!link) return;
    try {
      await navigator.clipboard.writeText(`/connect ${link.code}`);
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      /* clipboard blocked - the code is visible to type anyway */
    }
  }

  if (phase === "connected") {
    return (
      <div className="tg-connected flex items-start gap-4 rounded-2xl border border-ok/30 bg-ok/10 p-5" role="status">
        <span className="tg-check flex h-11 w-11 shrink-0 items-center justify-center rounded-full bg-ok text-xl font-bold text-white" aria-hidden>
          ✓
        </span>
        <div>
          <p className="font-mono text-[15px] font-semibold text-ok">Telegram is connected.</p>
          <p className="mt-1 text-[14px] leading-relaxed text-ink/70">
            Loopwire just said hi in Telegram. Send it any link and it lands in your next dispatch.
          </p>
        </div>
      </div>
    );
  }

  if (phase === "error" || phase === "idle") {
    return (
      <div className="rounded-2xl border border-ink/15 bg-black/5 p-5">
        <p className="font-mono text-[13px] font-semibold text-ink">
          {phase === "error" ? "Couldn’t reach Loopwire to make a code." : "That code expired while you were away."}
        </p>
        <p className="mt-1 text-[13px] text-ink/60">
          {phase === "error" ? "The backend may be waking up — this usually takes a few seconds." : "Get a fresh one to connect."}
        </p>
        <button
          type="button"
          onClick={() => {
            refreshes.current = 0;
            setPhase("loading");
            void issue();
          }}
          className="mt-4 min-h-11 rounded-xl bg-ink-deep px-4 text-[13px] font-semibold text-white transition-colors hover:bg-signal"
        >
          {phase === "error" ? "Try again" : "New QR code"}
        </button>
      </div>
    );
  }

  const remaining = expiresAt - now;
  return (
    <div className="grid items-center gap-6 sm:grid-cols-[auto_1fr] sm:gap-8">
      {/* QR: for scanning from a phone while on a computer */}
      <div className="hidden sm:block">
        <div className="tg-qr-frame relative rounded-[22px] p-2">
          {link ? (
            <QrCode value={link.deep_link} label={`QR code linking to @${link.bot_username} on Telegram`} />
          ) : (
            <div className="tg-qr-skeleton h-[208px] w-[208px] rounded-2xl" aria-label="Making your QR code" />
          )}
        </div>
      </div>

      <div className="flex min-w-0 flex-col gap-5">
        <ol className="flex flex-col gap-3 text-[14px] leading-snug">
          <li className="flex gap-3">
            <span className="tg-step">1</span>
            <span>
              <span className="hidden sm:inline">Scan the code with your phone’s camera.</span>
              <span className="sm:hidden">Tap <b>Open in Telegram</b> above.</span>
            </span>
          </li>
          <li className="flex gap-3">
            <span className="tg-step">2</span>
            <span>
              Tap <b>Start</b> in the chat with{" "}
              <span className="font-mono text-ink">@{link?.bot_username ?? "loopwirexbot"}</span>.
            </span>
          </li>
          <li className="flex gap-3">
            <span className="tg-step">3</span>
            <span>That’s it — this page updates by itself.</span>
          </li>
        </ol>

        {/* On a phone this button *is* the flow, so it leads there. */}
        <div className="order-first flex flex-wrap items-center gap-3 sm:order-none">
          <a
            href={link?.deep_link ?? "#"}
            target="_blank"
            rel="noopener noreferrer"
            aria-disabled={!link}
            className={`inline-flex min-h-12 w-full items-center justify-center gap-2 rounded-xl sm:min-h-11 sm:w-auto bg-[#229ed9] px-4 text-[13px] font-semibold text-white transition-[filter] hover:brightness-110 ${link ? "" : "pointer-events-none opacity-50"}`}
          >
            <TelegramGlyph />
            Open in Telegram
          </a>
          <span className="flex items-center gap-2 text-[12px] text-ink/55" role="status" aria-live="polite">
            <span className="signal-dot h-2 w-2 rounded-full bg-signal" aria-hidden />
            {phase === "loading" ? "Making your code…" : "Waiting for Telegram…"}
          </span>
        </div>

        {link && (
          <details className="tg-manual text-[13px] text-ink/60">
            <summary className="cursor-pointer select-none font-semibold text-ink/70 hover:text-signal">
              Telegram on another device? Type the code instead
            </summary>
            <div className="mt-3 flex flex-wrap items-center gap-3">
              <code className="rounded-lg border border-ink/15 bg-black/5 px-3 py-2 font-mono text-[15px] font-bold tracking-[0.12em] text-ink">
                /connect {formatCode(link.code)}
              </code>
              <button
                type="button"
                onClick={copyCommand}
                className="min-h-10 rounded-lg border border-ink/15 px-3 text-[12px] font-semibold text-ink/70 hover:border-signal hover:text-signal"
              >
                {copied ? "Copied ✓" : "Copy"}
              </button>
            </div>
          </details>
        )}

        {phase === "ready" && (
          <p className="-mt-2 font-mono text-[11px] text-ink/45">
            Single-use code · refreshes in {formatClock(remaining)}
          </p>
        )}
      </div>
    </div>
  );
}

function TelegramGlyph() {
  return (
    <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden fill="currentColor">
      <path d="M21.9 4.3 18.6 20c-.2 1.1-.9 1.4-1.8.9l-5-3.7-2.4 2.3c-.3.3-.5.5-1 .5l.4-5.1 9.2-8.3c.4-.4-.1-.6-.6-.2L6 13.6l-4.9-1.5c-1.1-.3-1.1-1 .2-1.5L20.5 3c.9-.3 1.7.2 1.4 1.3Z" />
    </svg>
  );
}
