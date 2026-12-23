import { useEffect, useState } from "react";
import type { MemoryItem, MemoryKind } from "../protocol";
import { ApiError, type MemoryApi } from "../useBridge";

interface Props {
  api: MemoryApi;
  paused: boolean;
  rev: number; // bumps on every memory change: reload
  onClose: () => void;
}

const KIND_LABEL: Record<MemoryKind, string> = {
  fact: "Fact",
  preference: "Preference",
  person: "Person",
  episode: "Summary",
};

const SOURCE_LABEL: Record<MemoryItem["source"], string> = {
  user_said: "you said",
  user_edited: "you edited",
  summary: "summary of a chat",
};

export function formatDay(epochS: number): string {
  return new Date(epochS * 1000).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

function reason(e: unknown): string {
  if (e instanceof ApiError && e.detail) return e.detail;
  return "The Bridge didn't accept that. Try again.";
}

/** Everything JARVIS remembers, with full control: nothing here is hidden. */
export function MemoryPanel({ api, paused, rev, onClose }: Props) {
  const [q, setQ] = useState("");
  const [kind, setKind] = useState<MemoryKind | "">("");
  const [items, setItems] = useState<MemoryItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<{ id: number; text: string } | null>(null);
  const [draft, setDraft] = useState("");
  const [draftKind, setDraftKind] = useState<MemoryKind>("fact");

  useEffect(() => {
    let live = true;
    const t = setTimeout(() => {
      api
        .list(q, kind)
        .then((m) => live && setItems(m))
        .catch(() => live && setError("Couldn't load memories from the Bridge."));
    }, 200);
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [api, q, kind, rev]);

  const run = (p: Promise<void>, after?: () => void) => {
    setError(null);
    p.then(after).catch((e: unknown) => setError(reason(e)));
  };

  return (
    <aside className="memory" role="dialog" aria-label="Memory">
      <div className="memory__head">
        <h2>Memory</h2>
        <button type="button" className="memory__close" onClick={onClose} aria-label="Close">
          ×
        </button>
      </div>
      <p className="memory__note">
        What JARVIS remembers about you, stored only on this laptop (memory.db). Replaced items stay
        here as history and are no longer used.
      </p>
      <label className="memory__pause">
        <input
          type="checkbox"
          checked={paused}
          onChange={(e) => run(api.setPaused(e.target.checked))}
        />
        Pause memory (nothing new is saved or summarised; what's saved is still used)
      </label>
      <div className="memory__filters">
        <input
          type="search"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Search memories"
          aria-label="Search memories"
        />
        <select
          value={kind}
          onChange={(e) => setKind(e.target.value as MemoryKind | "")}
          aria-label="Kind"
        >
          <option value="">All kinds</option>
          {(Object.keys(KIND_LABEL) as MemoryKind[]).map((k) => (
            <option key={k} value={k}>
              {KIND_LABEL[k]}
            </option>
          ))}
        </select>
      </div>
      <form
        className="memory__add"
        onSubmit={(e) => {
          e.preventDefault();
          if (draft.trim().length < 2) return;
          run(api.add(draft.trim(), draftKind), () => setDraft(""));
        }}
      >
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="Add something to remember"
          aria-label="New memory"
          maxLength={500}
        />
        <select
          value={draftKind}
          onChange={(e) => setDraftKind(e.target.value as MemoryKind)}
          aria-label="New memory kind"
        >
          <option value="fact">Fact</option>
          <option value="preference">Preference</option>
          <option value="person">Person</option>
        </select>
        <button type="submit" disabled={paused || draft.trim().length < 2}>
          Add
        </button>
      </form>
      {error && <div className="memory__error">{error}</div>}
      <ul className="memory__list">
        {items === null && <li className="memory__empty">Loading…</li>}
        {items?.length === 0 && <li className="memory__empty">Nothing here yet.</li>}
        {items?.map((m) => {
          const replaced = m.superseded_by !== null;
          const isEditing = editing?.id === m.id;
          return (
            <li key={m.id} className={`memory__item${replaced ? " memory__item--replaced" : ""}`}>
              <div className="memory__meta">
                <span className={`memory__kind memory__kind--${m.kind}`}>{KIND_LABEL[m.kind]}</span>
                {m.pinned && <span className="memory__pinned">Pinned</span>}
                {replaced && <span className="memory__replaced">Replaced</span>}
                <span className="memory__date">
                  {formatDay(m.created_at)} · {SOURCE_LABEL[m.source]}
                </span>
              </div>
              {isEditing ? (
                <form
                  className="memory__edit"
                  onSubmit={(e) => {
                    e.preventDefault();
                    run(api.edit(m.id, { text: editing.text.trim() }), () => setEditing(null));
                  }}
                >
                  <textarea
                    value={editing.text}
                    onChange={(e) => setEditing({ id: m.id, text: e.target.value })}
                    rows={2}
                    maxLength={500}
                    aria-label="Edit memory"
                  />
                  <div className="memory__actions">
                    <button type="button" onClick={() => setEditing(null)}>
                      Cancel
                    </button>
                    <button type="submit" disabled={editing.text.trim().length < 2}>
                      Save
                    </button>
                  </div>
                </form>
              ) : (
                // Plain text only: React escapes it.
                <div className="memory__text">{m.text}</div>
              )}
              {!isEditing && (
                <div className="memory__actions">
                  {!replaced && (
                    <>
                      <button
                        type="button"
                        onClick={() => run(api.edit(m.id, { pinned: !m.pinned }))}
                        title="Pinned memories are always given to JARVIS"
                      >
                        {m.pinned ? "Unpin" : "Pin"}
                      </button>
                      <button type="button" onClick={() => setEditing({ id: m.id, text: m.text })}>
                        Edit
                      </button>
                    </>
                  )}
                  <button
                    type="button"
                    className="memory__delete"
                    onClick={() => run(api.remove(m.id))}
                  >
                    Delete
                  </button>
                </div>
              )}
            </li>
          );
        })}
      </ul>
      <div className="memory__foot">
        <button type="button" onClick={() => run(api.exportAll())}>
          Export (JSON)
        </button>
      </div>
    </aside>
  );
}
