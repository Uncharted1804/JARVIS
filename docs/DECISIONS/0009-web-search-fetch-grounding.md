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
