import { useState } from "react";
import type { SessionSummary } from "../protocol";

interface Props {
  sessions: SessionSummary[];
  activeId: string | null;
  busy: Record<string, boolean>;
  onSelect: (id: string) => void;
  onNew: () => void;
  onDelete: (id: string) => void;
  onRename?: (id: string, title: string) => void;
  memoryEnabled?: boolean;
}

export const DELETE_NOTE =
  "Delete this chat and its messages? A summary JARVIS keeps of it stays in Memory until you delete it there.";

export function SessionList({
  sessions,
  activeId,
  busy,
  onSelect,
  onNew,
  onDelete,
  onRename,
  memoryEnabled = false,
}: Props) {
  const [editing, setEditing] = useState<{ id: string; title: string } | null>(null);

  const commit = () => {
    if (editing && editing.title.trim() && onRename) onRename(editing.id, editing.title.trim());
    setEditing(null);
  };

  return (
    <nav className="sessions" aria-label="Sessions">
      <button className="sessions__new" onClick={onNew}>
        + New chat
      </button>
      <ul>
        {sessions.map((s) => (
          <li key={s.id} className={s.id === activeId ? "active" : ""}>
            {editing?.id === s.id ? (
              <input
                className="sessions__rename"
                value={editing.title}
                maxLength={100}
                autoFocus
                aria-label="Chat title"
                onChange={(e) => setEditing({ id: s.id, title: e.target.value })}
                onBlur={commit}
                onKeyDown={(e) => {
                  if (e.key === "Enter") commit();
                  if (e.key === "Escape") setEditing(null);
                }}
              />
            ) : (
              <button
                className="sessions__item"
                onClick={() => onSelect(s.id)}
                onDoubleClick={() => onRename && setEditing({ id: s.id, title: s.title })}
                title={onRename ? `${s.title} (double-click to rename)` : s.title}
              >
                {busy[s.id] && <span className="dot" aria-label="busy" />}
                {s.title}
              </button>
            )}
            <button
              className="sessions__delete"
              onClick={() => {
                if (!memoryEnabled || s.message_count === 0 || window.confirm(DELETE_NOTE)) {
                  onDelete(s.id);
                }
              }}
              aria-label={`Delete ${s.title}`}
              title={memoryEnabled ? "Delete (its summary in Memory is kept)" : "Delete"}
            >
              ×
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
