import { useEffect, useState } from "react";
import type { Approval } from "../reducer";

interface Props {
  approval: Approval;
  onAnswer: (id: string, approve: boolean) => void;
}

const TOOL_LABEL: Record<string, string> = {
  open_url: "Open a web page in your browser",
};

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
      {/* Plain text only: React escapes it. */}
      <pre className="approval__args">{JSON.stringify(a.args, null, 2)}</pre>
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
