import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { KillState } from "../api/types";
import { fmtDateTime } from "../lib/format";

export const CONFIRM_WORD = "KILL";
const NO_CONFIRM_MS = 8000;

/**
 * Kill switch. There is deliberately NO reset control anywhere in this UI: resetting a
 * killed system is a CLI-only action (BRIEF §5, CLAUDE.md).
 */
export function KillSwitch(props: { kill: KillState; tz: string; disabled?: boolean }) {
  const [open, setOpen] = useState(false);
  const [requestedAt, setRequestedAt] = useState<number | null>(null);
  const [noConfirm, setNoConfirm] = useState(false);

  useEffect(() => {
    if (requestedAt === null || props.kill.killed) {
      setNoConfirm(false);
      return;
    }
    const t = setTimeout(() => setNoConfirm(true), NO_CONFIRM_MS);
    return () => clearTimeout(t);
  }, [requestedAt, props.kill.killed]);

  if (props.kill.killed) {
    return (
      <section className="panel kill kill-fired" role="alert" data-testid="kill-fired">
        <div className="kill-title">SYSTEM KILLED</div>
        <div className="kill-sub">
          {props.kill.reason ?? "no reason recorded"}
          {props.kill.ts_ns > 0 ? ` - ${fmtDateTime(props.kill.ts_ns, props.tz)}` : ""}
        </div>
        <div className="kill-sub dim">Trading stays halted until it is reset from the command line.</div>
      </section>
    );
  }

  return (
    <section className="panel kill">
      <button
        type="button"
        className="kill-btn"
        data-testid="kill-open"
        disabled={props.disabled}
        onClick={() => setOpen(true)}
      >
        KILL SWITCH
        <span>close everything and halt trading</span>
      </button>
      {noConfirm ? (
        <div className="kill-warn" role="alert" data-testid="kill-no-confirm">
          Kill was requested but the engine has not confirmed. Check the engine NOW.
        </div>
      ) : null}
      {open ? (
        <KillDialog
          onClose={() => setOpen(false)}
          onRequested={() => {
            setRequestedAt(Date.now());
            setOpen(false);
          }}
        />
      ) : null}
    </section>
  );
}

export function KillDialog(props: { onClose(): void; onRequested(): void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const ok = text === CONFIRM_WORD;

  useEffect(() => {
    input.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") props.onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [props]);

  const submit = async () => {
    if (!ok || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.kill();
      props.onRequested();
    } catch (e) {
      setError(e instanceof Error ? e.message : "request failed");
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && props.onClose()}>
      <div className="modal" role="dialog" aria-modal="true" aria-labelledby="kill-title">
        <h3 id="kill-title">Fire the kill switch?</h3>
        <p>
          This closes every position, cancels every order and blocks all trading until it is reset from the command
          line. Type <code>{CONFIRM_WORD}</code> to confirm.
        </p>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <input
            ref={input}
            value={text}
            onChange={(e) => setText(e.target.value)}
            aria-label={`Type ${CONFIRM_WORD} to confirm`}
            autoComplete="off"
            autoCapitalize="characters"
            autoCorrect="off"
            spellCheck={false}
            placeholder={CONFIRM_WORD}
            data-testid="kill-input"
          />
          {error ? (
            <div className="kill-warn" role="alert">
              {error}
            </div>
          ) : null}
          <div className="modal-actions">
            <button type="button" className="btn" onClick={props.onClose}>
              Cancel
            </button>
            <button type="submit" className="btn btn-danger" disabled={!ok || busy} data-testid="kill-confirm">
              {busy ? "Sending..." : "Fire kill switch"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
