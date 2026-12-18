/** Clean a model reply for display: no Markdown syntax and no "Sources:" list
 * (sources are shown under the answer from the tool results). Plain text out. */
const SOURCES_HEAD =
  /^\s*(?:[#>*_-]+\s*)*(?:\*\*)?(?:sources?|references?|citations?|links?|read more)(?:\*\*)?\s*:/i;

export function cleanForDisplay(text: string): string {
  const lines: string[] = [];
  let inCode = false;
  for (const raw of text.split("\n")) {
    if (/^\s*(```|~~~)/.test(raw)) {
      inCode = !inCode;
      continue;
    }
    if (inCode) {
      lines.push(raw);
      continue;
    }
    if (SOURCES_HEAD.test(raw)) break; // the rest is a source list
    let line = raw;
    // A "Sources: ..." sentence later in the line ends the reply too.
    const mid = line.search(/(?<=[.!?])\s+(?:\*\*)?(?:sources?|references?)(?:\*\*)?\s*:/i);
    const cut = mid >= 0 ? line.slice(0, mid) : null;
    line = cut ?? line;
    line = line
      .replace(/^\s{0,3}#{1,6}\s+/, "") // headings
      .replace(/^(\s*)[-*+]\s+/, "$1• ") // bullets
      .replace(/^\s*>\s?/, "") // quotes
      .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1") // images -> alt text
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1") // links -> text
      .replace(/(\*\*|__)(.+?)\1/g, "$2") // bold
      .replace(/(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?!\w)/g, "$1") // *italic*
      .replace(/(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)/g, "$1") // _italic_
      .replace(/`([^`]*)`/g, "$1") // inline code
      .replace(/~~(.+?)~~/g, "$1");
    lines.push(line.replace(/\s+$/, ""));
    if (cut !== null) break;
  }
  return lines.join("\n").replace(/\n{3,}/g, "\n\n").trim();
}
