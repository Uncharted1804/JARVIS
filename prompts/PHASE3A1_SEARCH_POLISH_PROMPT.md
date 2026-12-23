# Phase 3a.1: search quality and reliability polish (paste into Claude Code)

Work in `C:\Users\shaur\Desktop\JARVIS`.
- If PRs #6 and #7 are merged: `git checkout main`, `git pull`.
- Otherwise: `git checkout feat/phase4-memory`, `git pull`.

Then create `feat/phase3a1-search-polish` and say in your report which base you used.

**The owner can't test by hand right now.** Everything must be verifiable by automated tests and by
you driving the real Bridge over the WebSocket, as in Phases 3a and 4. Spoken output can be
measured from the TTS events and audio-start timestamps without a mic.

## Objective
Fix the known weak spots from 3a and 4 that make JARVIS feel worse than it is:
1. It answers "no idea" when the snippets lack the number asked for (the Pune weather case).
2. "Latest / most recent" answers can be weeks old.
3. 6–10 s of silence while it searches.
4. Guard-trimmed answers can end up empty ("I couldn't confirm the rest.").
5. The "call me Shaurya, not sir" supersede sometimes misses.
6. Three timing-sensitive tests are flaky.
7. One Ollama CUDA load crash ("shared object initialization failed").

## Read first
ADR-0008, ADR-0009, ADR-0010, `PROJECT_STATUS.md` (the 3a follow-up list),
`backend/jarvis/tools/web.py`, `backend/jarvis/brain/agent.py` (guards), `backend/jarvis/brain/ollama_provider.py`,
`backend/jarvis/memory/judge.py` (extractor), `backend/jarvis/voice/manager.py`, `scripts/tool_eval.py`,
`scripts/memory_eval.py`, and the three flaky tests named in PROJECT_STATUS.

## Changes

### 1. Read pages when the snippets lack what was asked
- Classify the query cheaply in code (no model call). It is a "needs data" query if it asks for a
  number, price, temperature, score, date or time, using keyword lists such as weather, price,
  cost, score, temperature, rate, how much, how many, when.
- For a needs-data query, if no page read succeeded **or** no read page or snippet contains a
  numeral, read up to 2 more results.
  - Extra budget: 3 s, inside an overall tool step cap of 8 s.
  - Prefer known data-rich domains for that intent, set in config, e.g. for weather:
    weather.com, accuweather.com, timeanddate.com, en.climate-data.org. Keep the list short and
    configurable.
  - Use the existing SSRF guard and limits.
- If still nothing, the answer says plainly that it couldn't find the figure. Don't guess.

### 2. Freshness for "latest" questions
- Recency intent: latest, most recent, last, newest, today, this week, yesterday, current, right
  now, and "who won" or "score" without a year.
- For those queries:
  - Use ddgs news with a time limit. Check the installed ddgs API for the exact parameter name and
    values; don't guess.
  - Sort by date, newest first, and drop results older than 30 days when at least 2 newer ones
    exist.
  - Each numbered source carries its date.
- Prompt rule plus guard: when the answer states an event, include when it happened ("on 18
  December"). The grounding guard already checks that dates appear in the results.

### 3. Spoken filler while searching
- In voice mode, when a `web_search` or `web_fetch` starts and no reply text has been spoken yet
  in this turn, speak one short filler immediately: "Let me check.", "One sec.", "Looking that
  up.", or "Give me a moment.". Rotate them and never use the same one twice in a row.
- Synthesise the fillers once at startup and cache them, so they play with no TTS delay.
- Don't use a filler for typed chat (the activity line covers that), or when the tool step
  finishes in under 700 ms. Delay the filler 300 ms and cancel it if the tool finishes first.
- Barge-in and Stop cut the filler like any speech.
- Measure: time from end of the user's speech (or message received) to the first audio on search
  turns, with and without the filler.

### 4. Thin answers
- After the guard, if the remaining answer has fewer than 8 content words, or is only the "couldn't
  confirm" line, replace it with a deterministic fallback built from the top read source. For
  example: "The latest I found is from Polygon on 18 December: <headline>. I couldn't confirm more
  than that."
  - Use the headline and date only, never the page body.
  - Strip markdown and URLs.
- Unit-test it with the exact "This price is based on real-time data from reliable sources. I
  couldn't confirm the rest." case.

### 5. Supersede for form-of-address changes
- Find out why "call me Shaurya, not sir" sometimes doesn't set `replaces_id`. Likely causes: a
  kind mismatch (preference vs person), or the shared-word rule.
- Fix it in validation: an address or name preference may replace an older address or name
  preference even with no shared word, if both match an "address-form" pattern (call me, address
  me as, don't call me).
- Add unit tests, then run memory_eval twice. The supersede gate must reach 3/3 in both runs.

### 6. Flaky tests: fix the cause, don't loosen them
- For each of the three timing-sensitive tests (the 4 s page-read budget, the 3 s mic deadline,
  test_closing_the_face_closes_the_mic):
  - Find what's racing.
  - Replace wall-clock waits with an injectable clock or explicit events.
- Keep every assertion as strict as it is now.
- Prove it: run each test 30 times in a loop with the CPU loaded (e.g. a background busy loop),
  and report the pass count.

### 7. Ollama load crash
- If a chat call fails with a model-load or CUDA initialisation error, retry once after 2 s.
  - If it fails again, return the existing friendly error and set the health banner.
  - Audit it as `brain.load_retry` (counts only).
- Never retry mid-stream after tokens have been sent.
- Test it with a fake client.

## Eval
Extend `scripts/tool_eval.py`, keeping the existing 30 prompts:
- 6 needs-data prompts: weather in a city this month, a currency rate, a stock or crypto price,
  the score of a recent match, a train or flight time-type question, a product price.
- 6 recency prompts: latest F1 race winner, India's latest cricket result, latest iPhone, newest
  Python release, this week's big tech news, the most recent Champions League winner.

Run it twice. Gates:
- everything from 3a still holds: decisions ≥ 90%, 0 crashes, ungrounded ≤ 1/15 on the original
  set (manual read), 0 misattributions, median ≤ 12 s
- needs-data answers that contain a supported number: ≥ 5/6
- recency answers whose event date is within 30 days of today, or that say they couldn't find
  anything recent: ≥ 5/6, with 0 stale answers presented as current
- thin answers (fewer than 8 content words): 0
- voice search turns: median time to first audio ≤ 1.5 s with the filler
- memory_eval twice: all Phase 4 gates, with supersede 3/3

If a gate fails because of the model, stop and report with numbers. Don't work around it in the
prompt.

## Tests and quality
Unit tests for the intent classifiers, the extra reads, recency sorting and filtering, filler
timing and cancel, the thin-answer fallback, the address-form supersede, and the load retry. The
full suite, ruff, Vitest, tsc, lint and the build must pass before each commit.

## Docs
- ADR-0009 addendum: needs-data reads, recency handling, the filler, and the thin-answer fallback,
  with before/after numbers.
- PROJECT_STATUS: close the items you fixed, and keep any that remain.
- CHANGELOG.
- SUGGESTIONS: update S19 (SearXNG) with what freshness still lacks, if anything.

## Git
- Small conventional commits on `feat/phase3a1-search-polish`.
- **No Co-Authored-By lines, no "Generated with" footers, and no Claude attribution of any kind.**
- When everything passes, push the branch. Don't open a PR and don't merge.
