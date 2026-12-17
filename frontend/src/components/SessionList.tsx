import type { SessionSummary } from "../protocol";

interface Props {
  sessions: SessionSummary[];
  activeId: string | null;
  busy: Record<string, boolean>;
  onSelect: (id: string) => void;
  onNew: () => void;
  onDelete: (id: string) => void;
}

export function SessionList({ sessions, activeId, busy, onSelect, onNew, onDelete }: Props) {
  return (
    <nav className="sessions" aria-label="Sessions">
      <button className="sessions__new" onClick={onNew}>
        + New chat
      </button>
      <ul>
        {sessions.map((s) => (
          <li key={s.id} className={s.id === activeId ? "active" : ""}>
            <button className="sessions__item" onClick={() => onSelect(s.id)} title={s.title}>
              {busy[s.id] && <span className="dot" aria-label="busy" />}
              {s.title}
            </button>
            <button
              className="sessions__delete"
              onClick={() => onDelete(s.id)}
              aria-label={`Delete ${s.title}`}
              title="Delete"
            >
              ×
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
