# ADR-0009: Web search (ddgs), the fetch SSRF guard, the grounding guard; SearXNG later

Status: accepted (Phase 3a, 2026-12-18).

## Context
JARVIS should answer current questions ("any Dune 3 leaks?", "who won the last F1
race?") from the web, and should read a page the user gives it. There is no paid
search API and no account, and it all has to run on the laptop next to qwen3:8b and
Whisper (8 GB GPU). Page text from the web is untrusted (ADR-0008). A local 8B model
answering from search results sometimes fills gaps from memory, so grounding has to be
enforced in code, not just asked for in the prompt.

## Decision

### Search: ddgs (MIT), news and web in parallel
- `ddgs` 9.16 runs a news search and a web search at the same time, with a 5 s
  timeout. When one list returns, the other gets a 1 s grace period, then it is
  dropped.
  - Links that aren't http(s) are dropped; some engines return relative redirect links.
  - News results carry the outlet's name and date; both are shown to the model.
- Searching both was needed: on its own, either list often came back empty (10 of 14
  searches in the first eval returned "No results").
- **The query goes to the public engines ddgs uses** (Brave, DuckDuckGo, Mojeek,
  Startpage, Wikipedia, Yahoo and others, chosen by ddgs). `/capabilities` and
  SECURITY.md say so. Yahoo sometimes returns 429.
- **SearXNG later:** a self-hosted SearXNG in Docker would give one stable JSON API
  and engine choice (SUGGESTIONS S19). It isn't needed yet.

### web_search reads the top results itself
A snippet rarely holds the answer, and the model seldom chose to call `web_fetch` on
its own. So `web_search` does the reading itself:
- Page reads start as soon as each result list arrives.
- They stop at 2 good pages, or 4 s after the first read started. The other results
  stay as snippets.
- Each page goes through `web_fetch`'s path, with the same guard and limits.
- A failed or blocked page is skipped, and the next result is tried.
- Pages on the skip-list (`tools.web.read_skip_domains`, default `msn.com`, whose pages
  have no readable text) aren't read.
- The output is numbered `[n] Site, date: title / url / snippet / page text`. It has
  up to 2,500 characters a page and 6,000 in total, all as untrusted content.
- The Face always shows the sources (up to 5, read pages first). The reply never reads
  URLs out loud. Markdown and any "Sources:" list are stripped before display and
  speech, whatever the model writes.

**User-agent finding:** some sites block `User-Agent: JARVIS/0.1`. Seen: Wikipedia,
AP and The Mac Observer (403), Reuters (401), Ars Technica (405). JARVIS keeps an
honest user agent rather than pretending to be a browser. The read falls through to
the next result, and the snippet is still there.

### web_fetch and the SSRF guard
- Only http/https URLs, and only to public addresses. Loopback, private, link-local,
  CGNAT, multicast and reserved ranges are refused, including IPv4-mapped and 6to4
  forms.
- Every connection is resolved, checked and then made **to the checked IP**. The TLS
  name stays the hostname, so DNS rebinding can't swap the address after the check.
- Redirects are followed by hand, at most 3, and each hop is checked again.
- Limits: 10 s timeout, 2 MB download, text content types only (HTML, plain text,
  XHTML), no cookies.
- Text is extracted with trafilatura (Apache-2.0): main text, title and site name.

### Grounding: a date line, prompt rules, and a guard in code
- Every request carries a "Current date and time: Friday 18 December 2026, 14:03, IST
  (UTC+05:30)" line, so "latest" and "this week" mean something.
- The prompt says: for anything current, answer only from the results; if they don't
  say, say you couldn't confirm it; credit sources by name; never read URLs.
- **The grounding guard (`brain/grounding.py`)** runs on every answer that follows
  `web_search` or `web_fetch`:
  1. Text is released a sentence at a time. Each sentence is checked when it's
     complete; the first one can be released while the rest is still being written.
  2. **Claims checked:**
     - numbers, prices, versions and percentages;
     - scores ("2-1" must appear as a pair);
     - dates (month and day);
     - proper names: capitalised words that aren't the first word of a sentence, a
       list item or a clause, and aren't common words.
  3. **The match is against** the full text the model was shown, the user's words and
     the date line.
     - Case is ignored. Currency signs, thousands separators (Indian or Western) and
       "$45k" are normalised, and "Dec 6", "6 December" and "2026-12-06" match each
       other.
     - A name may also match a result's host: "The Guardian" matches theguardian.com.
  4. The first sentence with an unsupported claim is held back, and the stream stops.
     The answer is regenerated once with "These are not in the results: <list>.
     Remove them or say you couldn't confirm them." If some sentences were already
     released, the note says what was said and asks only for the rest. A repeat is
     dropped, and a continuation starts a new sentence.
  5. Any sentence of the second attempt that still fails is dropped, and "I couldn't
     confirm the rest." is added. If nothing at all is left: "I couldn't confirm that
     from what I found."
  6. Audit: `tool.grounding {guard_triggered, retry, dropped_count, hold_ms,
     retry_ms}`. These are counts only, never the claims, because they're web text.
- **Why the guard exists:** prompt rules, a worked example, thinking on the answer
  turn, and two other models all left 2 or more ungrounded answers in 15 by manual
  read (table below). Examples: Bitcoin at "$45,600" (in no result), "Real Madrid
  defeated Arsenal" (the results were about PSG), "Python 3.11" from memory. The guard
  removes that class of error mechanically.
- **What the guard can't catch:** a claim that uses words from the results but
  contradicts them. The one ungrounded answer left in the final run said "the newest
  iPhone is the iPhone 18", while the result said "there was no new 'iPhone 18'". It
  also can't catch stale results presented as the latest (see Consequences).

### Model and thinking: qwen3:8b, think off (the bake-off)
Every run used the 30-prompt `scripts/tool_eval.py` with Whisper `small` loaded on the
GPU, plus a full manual grounding read. "Ungrounded" means at least one number, date
or name in no result.

| Model | Think on answer turn | Guard | Decisions | Ungrounded auto / manual (of 15) | Misattributions | Names a source | Median / p90 answer | VRAM peak (with Whisper) |
|---|---|---|---|---|---|---|---|---|
| qwen3:8b (earlier pipeline) | off | no | 30/30 | 1 / 2 | 0 | 20% | 11.6 / 16.2 s | 6.2 GB, 100% GPU |
| qwen3.5:4b | off | no | 30/30 | 6 / 6 | 0 | 27% | 7.0 / 10.2 s | 4.5 GB, 100% GPU |
| qwen3.5:4b | on | no | 30/30 | 6 / 5 | 1 | 20% | 10.3 / 15.1 s | 4.5 GB, 100% GPU |
| qwen3.5:9b | off | no | 28/30 | 5 / 3 | 0 | 27% | 7.9 / 17.2 s | 7.0 GB, 100% GPU |
| qwen3.5:9b | on | no | 28/30 | 8 / 3 | 1 | 36% | 14.9 / 33.5 s | 7.0 GB, 100% GPU |
| **qwen3:8b (shipped)** | **off** | **yes** | **30/30** | **0 / 1** | **0** | **7%** | **6.8 / 9.2 s** | **6.2 GB, 100% GPU** |

Notes:
- Misattributions are by manual read; the automated check had false positives.
- The qwen3:8b think-on run on the earlier pipeline found 7 ungrounded answers
  automatically and at least 2 by hand, with a median of 12.3 s.
- STT latency didn't change in any run: no model spilled to the CPU, so Whisper stayed
  on the GPU.
- qwen3.5:9b answered 2 "read this URL" prompts from memory without fetching them.
- In the shipped setup the guard fired on 2 of 15 web answers. Each time it dropped a
  sentence after the retry. A triggered answer took 8.5 s at the median, against
  6.6 s for one that wasn't. The retry itself took 1.7 s at the median. Holding back
  the first sentence costs a median 0.4 s before text appears; speech waits for a
  whole sentence anyway.

**Source naming** (an answer that credits a source by name) is reported, not gated. It
was 7% in the shipped run; the range across all runs was 7–53%. The sources are always
in the Face; the spoken credit ("Fortune says…") is a style nicety.

## Consequences
- Answers can still be **grounded but stale**. If the results only hold the Qatar GP
  (28 November), "who won the last race" gets the Qatar winner. Fixing that is a
  retrieval-freshness job (date-sorted news, SearXNG), not a grounding one.
- **When the guard drops the claim that mattered, the answer can be thin.** One gold
  price answer was left as "This price is based on real-time data from reliable
  sources. I couldn't confirm the rest." It is honest but unhelpful.
- Guard false positives cost about 1–2 s and a regenerated answer. Real names that
  appear in no result are held back by design.
- No account, key or paid API is needed. The query does leave the laptop for the
  ddgs engines.

## Alternatives considered
- **A paid search API** (Brave, Tavily, Bing): better results and stable JSON, but an
  account, a key and per-query cost. Deferred.
- **SearXNG now:** needs Docker and maintenance; S19.
- **A bigger model:** doesn't fit in 8 GB next to Whisper. qwen3.5:9b fit, but
  grounded no better.
- **A second model as an LLM judge of grounding:** slower, and needs another model in
  VRAM. The rule-based guard is deterministic and fast.

## Addendum: Phase 3a.1 search polish (2026-12-23)

Status: accepted. Fixes the weak spots the 3a and 4 runs left: answers with no figure
(the Pune weather case), stale "latest" answers, silence while searching, thin answers
after the guard, plus a load-crash retry. Built and verified without owner testing: unit
tests, `scripts/tool_eval.py` and the real Bridge driven over its WebSocket.

### Needs-data reads
- `tools/intent.py` classifies the query in code, with no model call: a needs-data query
  asks for a temperature, price or rate, score, clock time, or count (keyword lists:
  weather, price, cost, rate, score, when, how much, how many and others).
- Each intent has a figure pattern: a temperature ("29 °C", "35.1 degrees"), a price
  ("$94,210", "Rs.119626", "92.85 INR"), a score ("2-1", "6 wickets"), a clock time
  ("07:15", "7.15 am", "7 pm"; not a date: "cancelled till July 17" isn't a departure
  time). "A numeral" alone was too weak: nearly every page and snippet has a year.
- The figure must sit within 200 characters of a subject word of the question (the
  query minus generic words: "ethereum", "pune", "india"). Without that, a Grokipedia
  list of crypto YouTube channels "had" the Ethereum price.
- If no page was read, or no read page, title or snippet holds the figure, `web_search`
  reads up to 2 more results: 3 s of extra budget, the whole search under 8 s. Same
  SSRF guard and limits as every read. Pages with the figure are listed first; per-page
  text shrinks when more than 2 were read, so the 6,000-character total holds.
- Data-rich sites (`tools.web.data_domains`) come first among the extra reads. The
  results often held no such site at all (no INR result for "USD to INR"), so a
  needs-data query also runs a web search limited to those sites, in parallel with the
  main one (it takes 2.6–3.3 s, too long to start afterwards). Its results are used only
  when the figure is missing, only if they name a subject word (no CoinMarketCap pages
  for a PS5 question), and shown only if their page was read (in runs 2–3 their empty
  snippets pushed the main results that held the figure out of the list).
- The default sites are ones a plain fetch with `User-Agent: JARVIS/0.1` can read.
  Measured: xe.com, coinmarketcap.com, holiday-weather.com, espn.in and railyatri.in
  yes; timeanddate.com, climate-data.org, weather-atlas.com, espncricinfo.com and
  coingecko.com answer 403; cricbuzz.com and x-rates.com give no text.
- Still missing: the results say "None of these gives the figure asked for.", and the
  prompt says to say so plainly and never guess. The guard already stops invented
  numbers.

### Recency
- Recency intent: latest, most recent, last, newest, today, this week, yesterday,
  current, right now; "who won" or "score" without a year.
- ddgs 9.16's news search takes `timelimit` "d", "w", "m" or "y" (checked in the
  installed code: DuckDuckGo news sends `df`, Bing news `qft` intervals, Yahoo news
  `btf`). Recency queries use "m".
- Results are sorted newest first; undated (web) results follow. Dated results over 30
  days old are dropped when at least 2 newer ones exist. A read page's own date
  (trafilatura metadata) is shown when the result has none. If none is dated within 30
  days, the results say so.
- The prompt asks the model to say when the event happened. It mostly didn't (runs 1–5),
  so the agent adds it in code: a "latest" answer that states no date (no day, month,
  today or yesterday) and doesn't say it found nothing ends with "That's from a BBC
  Sport report on 7 December." (or "That's from a report on 7 December." when the site
  is unknown). The source is the result whose headline and snippet share the most words
  with the answer, else the top source. It names the report's date on purpose: a first
  version said "That was on 22 December." about a race run on 6 December. Audited as
  `tool.grounding dated`.

### Spoken filler
- In voice replies, one of "Let me check.", "One sec.", "Looking that up.", "Give me a
  moment." plays in turn (never the same twice in a row). The four are synthesised once
  at startup (Kokoro) and queued straight to the player; the filler and the answer are
  one utterance.
- Early filler: when the message is a needs-data or recency question, or asks to
  search, look up or check (`search_intent`), the filler plays 300 ms after the turn
  ends if no reply text has come yet, before the model's tool decision. The model takes
  1.2–3.1 s to emit a tool call; a filler that waited for it gave a 1.86 s median to
  first audio, against the 1.5 s gate. If the model then answers without a tool, the
  answer follows the filler as usual.
- Otherwise, when `web_search` or `web_fetch` starts with nothing said yet: 300 ms
  after the tool starts and never within 700 ms of the message; a tool that finishes
  first cancels it.
- One filler per turn. Typed chat gets none. Stop, Esc and barge-in cut it like any
  speech. `voice.search_filler` turns it off.

### Thin answers
- A web answer is held until it has 8 content words (articles, pronouns, auxiliaries and
  prepositions don't count; numbers do), then streams as before.
- If it ends thinner, for instance "This price is based on real-time data from reliable
  sources. I couldn't confirm the rest.", it becomes a fixed line from the top read
  source: "The latest I found is from Economic Times on 22 December: <headline>. I
  couldn't confirm more than that." Only the site, date and headline, never the page
  body; markdown and URLs stripped. "best match" replaces "latest" when the question
  isn't a recency one.
- One change from the plan: a thin answer holding a figure the guard verified keeps it
  and gets "That's from <site> on <date>." added. Replacing "Bitcoin is at $94,210, says
  CoinDesk." with a headline would drop the figure the user asked for.
- Fixed lines (a declined action, the tool-text line) are never replaced. Audited as
  `tool.grounding thin` ("replaced" or "sourced").

### Model-load retry
- A chat or warm-up whose request fails with a model-load or CUDA initialisation error,
  before any token or tool call, is retried once after 2 s; never after tokens were
  sent. A second failure gives the existing error and a `/health` `load_error` banner
  until a chat works. Audited as `brain.load_retry` (counts only).
- Seen during this phase's eval: "llama-server process no longer running: exit status
  0xc0000409 ... CUDA error: shared object initialization failed" at warm-up.

### Eval results (qwen3:8b, think off, guard on, Whisper on the GPU)
`scripts/tool_eval.py`: the 30 Phase 3a prompts plus 6 needs-data and 6 recency prompts.
Final two runs (6 and 7):

| Gate | Run 6 | Run 7 | Bar |
|---|---|---|---|
| Right tool decisions | 41/42 (original 30: 29/30) | 42/42 | ≥ 90% |
| Crashes | 0 | 0 | 0 |
| Ungrounded search answers | 0/15 | 0/15 | ≤ 1/15 |
| Misattributions | 0 | 0 | 0 |
| Median search answer | 5.8 s | 6.6 s | ≤ 12 s |
| Thin web answers | 0/26 | 0/27 | 0 |
| Needs-data: supported number or a plain "couldn't find it", 0 invented (manual read) | 5/6 (PS5 Pro) | 5/6 (Deccan Queen) | 6/6; accepted as known limits |
| Needs-data supported-number rate (information) | 0/6 (1/6 as first scored) | 4/6 | – |
| Recency: fresh or honest (manual read) | 5/6 | 5/6 | ≥ 5/6 |
| Recency: stale presented as current | 0 | 0 | 0 (hard gate) |

Run 6's automated "invented" and Pune "number" were scoring false alarms (dates read as
numbers); the scorer now takes dates out first, and re-scored runs 6 and 7 match the
manual read.

Voice, real Bridge, typed messages in voice mode, send → first audio on search turns:

| | Median | Range |
|---|---|---|
| No filler | 8.97 s | 6.27–12.75 s |
| Filler at tool start | 1.86 s | 1.60–3.48 s |
| Early filler (final), two passes of 7 | 1.04 s / 0.99 s | 0.95–1.09 s |

Before → after: needs-data had no extra reads (the Pune answer had no temperatures);
the eval now finds the rate for USD/INR and the Pune temperature in some runs. Voice
search turns were silent for ~9 s and now speak in ~1 s. memory_eval supersede went from
2/3 to 3/3 in both runs: a new form of address replaces the old one (ADR-0010,
Known limits).

How it got there: run 1 (needs-data 3/6) exposed the loose price pattern; runs 2–3
(1/6, 2/6) the site results crowding out the main ones; runs 4–5 (3/6, 2/6) the
date-as-time pattern and that most needs-data misses were the search returning no
source with the figure, not the model. After the owner's ruling (gate: a number or an
honest not-found), runs 6–7 above.

### Known limits (accepted)
- Needs-data misreads by the model:
  - PS5 Pro (run 6): "isn't currently available for purchase in India" with a Flipkart
    listing in the results (the listing showed Rs.119626 in an earlier run);
  - Deccan Queen (run 7): a July 2026 cancellation ("cancelled until July 17") given as
    current;
  - Deccan Queen (run 6): railyatri's "departs PUNE JN at 07:15" was in the results;
    the guard dropped the model's first sentence (the eval keeps only the final answer,
    so which claim failed is unknown), leaving "However, keep in mind that schedules can
    change… I couldn't confirm the rest."
- Champions League misreads: run 6 gave a league-phase match winner (Barcelona) as the
  competition's winner; run 7 read "Man Utd Champions League winner Teddy Sheringham" as
  "Manchester United won". Both from fresh results, so not stale, but wrong.
- The supported-number rate depends on what ddgs returns: 0/6 to 4/6 across runs, with
  the same prompt passing in one run and failing in the next. This is the reason to try
  SearXNG (SUGGESTIONS S19).
- The early filler can play before an answer that needs no tool ("What time is it?").
