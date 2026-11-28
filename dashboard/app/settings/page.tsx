import { redirect } from "next/navigation";
import TelegramConnect from "@/components/TelegramConnect";
import TelegramDisconnect from "@/components/TelegramDisconnect";
import { getMe, updateInterestProfile } from "@/lib/api";

async function saveProfile(formData: FormData) {
  "use server";
  const text = (formData.get("profile_text") as string) ?? "";
  await updateInterestProfile(text.trim());
  redirect("/settings?saved=1");
}

export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ saved?: string }>;
}) {
  const { saved } = await searchParams;
  const me = await getMe();

  return (
    <div className="flex flex-col gap-7">
      <div><p className="page-kicker">Your preferences</p><h1 className="page-title mt-3">Make it yours.</h1><p className="page-intro mt-4">Tell Loopwire what you care about, then connect where your best links arrive.</p></div>

      {/* Interest profile */}
      <section className="paper-sheet">
        <div className="grid sm:grid-cols-[190px_1fr]"><div className="border-b border-white/10 px-6 py-6 sm:border-b-0 sm:border-r sm:px-7"><div className="flex h-9 w-9 items-center justify-center rounded-xl bg-signal/20 text-lg text-signal">✦</div><p className="mt-4 font-mono text-sm font-semibold">Your interests</p><p className="mt-2 text-[12px] leading-relaxed text-ink/50">This informs every summary.</p></div><div className="px-6 py-6 sm:px-8">
        <p className="text-[14px] leading-relaxed text-ink/60">
          A short paragraph describing what you care about — shapes how new links are summarized and scored.
        </p>
        <form action={saveProfile} className="mt-4">
          <textarea
            name="profile_text"
            defaultValue={me?.interest_profile_text ?? ""}
            rows={4}
            placeholder="e.g. I'm a backend engineer interested in distributed systems, AI/LLM tooling, and indie startups."
            className="w-full resize-y rounded-xl border border-white/10 bg-black/20 px-4 py-3 text-[14px] leading-relaxed text-ink placeholder:text-ink/35 focus:border-signal focus:outline-none"
          />
          <div className="mt-3 flex items-center gap-3">
            <button
              type="submit"
              className="min-h-11 rounded-xl bg-ink-deep px-4 py-2.5 text-[12px] font-semibold text-white transition-colors hover:bg-signal"
            >
              Save profile
            </button>
            {saved && <span className="font-mono text-[12px] text-ok">Saved ✓</span>}
          </div>
        </form>
        </div></div>
      </section>

      {/* Telegram connection */}
      <section className="paper-sheet">
        <div className="grid sm:grid-cols-[190px_1fr]"><div className="border-b border-white/10 px-6 py-6 sm:border-b-0 sm:border-r sm:px-7"><div className="flex h-9 w-9 items-center justify-center rounded-xl bg-blue/20 text-lg text-blue">↗</div><p className="mt-4 font-mono text-sm font-semibold">Telegram</p><p className="mt-2 text-[12px] leading-relaxed text-ink/50">Your capture inbox.</p></div><div id="telegram" className="scroll-mt-24 px-6 py-6 sm:px-8">

        {me?.telegram_chat_id ? (
          <div className="flex flex-col gap-4">
            <p className="text-[14px] leading-relaxed text-ink/70">
              <span className="mr-2 inline-block h-1.5 w-1.5 rounded-full bg-ok align-middle" aria-hidden />
              Connected — forward links to{" "}
              <a href="https://t.me/loopwirexbot" target="_blank" rel="noopener noreferrer" className="font-mono text-ink underline decoration-ink/20 hover:text-signal">
                @loopwirexbot
              </a>{" "}
              to start saving.
            </p>
            <TelegramDisconnect />
          </div>
        ) : (
          <TelegramConnect />
        )}
        </div></div>
      </section>

      {me?.email && (
        <p className="text-[12px] text-wire">Signed in as {me.email}</p>
      )}
    </div>
  );
}
