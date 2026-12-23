import { useEffect, useState } from "react";
import type { Approval } from "../reducer";

interface Props {
  approval: Approval;
  onAnswer: (id: string, approve: boolean) => void;
}

const TOOL_LABEL: Record<string, string> = {
  open_url: "Open a web page in your browser",
  memory_save: "Remember this",
  memory_forget: "Forget these memories",
  web_search: "Search the web",
  web_fetch: "Read a web page",
};

/** Why a web call is asking (Phase 5a.1), shown above the full query or address. */
export const REASON_TEXT: Record<string, string> = {
  memory_text:
    "This contains words from what JARVIS remembers about you, and you didn't type them " +
    "just now. A page may be trying to send them out.",
  new_url_after_web:
    "After reading web content, JARVIS wants to open an address you didn't give and that " +
    "wasn't in this search's results. A page may be steering it.",
};

interface Listed {
  id: number;
  kind: string;
  text: string;
}

function listedMemories(args: Record<string, unknown>): Listed[] | null {
  const m = args.memories;
  return Array.isArray(m) ? (m as Listed[]) : null;
}

/** Seconds left before the Bridge treats silence as "deny". */
export function secondsLeft(a: Approval, now: number): number {
  return Math.max(0, Math.ceil(a.timeoutS - (now - a.receivedAt) / 1000));
}

export function ApprovalCard({ approval: a, onAnswer }: Props) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(id);
  }, []);
  const left = secondsLeft(a, now);
  return (
    <div className="approval" role="alertdialog" aria-label="Approval needed">
      <div className="approval__head">
        <span className="approval__level">{a.level}</span>
        <span className="approval__title">{TOOL_LABEL[a.tool] ?? a.tool}</span>
        <span className="approval__timer" title="No answer counts as Deny">
          {left}s
        </span>
      </div>
      {a.afterUntrusted && (
        <div className="approval__warn">
          Requested after reading web content. A page may be trying to make JARVIS do this.
        </div>
      )}
      {a.privateData && (
        <div className="approval__warn">
          File contents are in this conversation. Check the full query or address below: it
          will leave your computer.
        </div>
      )}
      {a.reason && REASON_TEXT[a.reason] && (
        <div className="approval__warn">{REASON_TEXT[a.reason]}</div>
      )}
      {/* Plain text only: React escapes it. */}
      {a.tool === "memory_forget" && listedMemories(a.args) ? (
        <ul className="approval__memories" aria-label="Memories that will be deleted">
          {listedMemories(a.args)!.map((m) => (
            <li key={m.id}>
              <span className="approval__kind">{m.kind}</span> {m.text}
            </li>
          ))}
        </ul>
      ) : a.tool === "memory_save" && typeof a.args.text === "string" ? (
        <div className="approval__args">
          <span className="approval__kind">{String(a.args.kind ?? "")}</span> {a.args.text}
        </div>
      ) : (
        <pre className="approval__args">{JSON.stringify(a.args, null, 2)}</pre>
      )}
      <div className="approval__buttons">
        <button type="button" className="approval__deny" onClick={() => onAnswer(a.id, false)}>
          Deny
        </button>
        <button
          type="button"
          className="approval__approve"
          disabled={left === 0}
          onClick={() => onAnswer(a.id, true)}
        >
          Approve
        </button>
      </div>
    </div>
  );
}
