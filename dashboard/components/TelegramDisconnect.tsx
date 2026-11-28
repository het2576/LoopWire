"use client";

import { useRouter } from "next/navigation";
import { useState, useTransition } from "react";
import { disconnectTelegram } from "@/lib/actions";

/** Two-step so a stray tap can't silently stop link capture. */
export default function TelegramDisconnect() {
  const router = useRouter();
  const [armed, setArmed] = useState(false);
  const [failed, setFailed] = useState(false);
  const [pending, startTransition] = useTransition();

  return (
    <div className="flex flex-wrap items-center gap-3">
      {armed ? (
        <>
          <button
            type="button"
            disabled={pending}
            onClick={() =>
              startTransition(async () => {
                const ok = await disconnectTelegram();
                setFailed(!ok);
                if (ok) router.refresh();
              })
            }
            className="min-h-10 rounded-lg border border-alert/40 bg-alert/10 px-3 text-[12px] font-semibold text-alert hover:bg-alert/20 disabled:opacity-50"
          >
            {pending ? "Disconnecting…" : "Yes, disconnect"}
          </button>
          <button type="button" onClick={() => setArmed(false)} className="text-[12px] font-semibold text-ink/55 hover:text-ink">
            Cancel
          </button>
        </>
      ) : (
        <button
          type="button"
          onClick={() => setArmed(true)}
          className="min-h-10 rounded-lg border border-ink/15 px-3 text-[12px] font-semibold text-ink/60 hover:border-alert hover:text-alert"
        >
          Disconnect
        </button>
      )}
      {failed && <span role="alert" className="text-[12px] text-alert">Couldn’t disconnect — try again.</span>}
    </div>
  );
}
