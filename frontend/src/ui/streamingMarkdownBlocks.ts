/**
 * Conservative, grammar-aware top-level block splitter for streaming Markdown.
 *
 * Goal: allow streaming <MarkdownMessage streaming /> to memoize already-closed
 * top-level blocks (paragraphs, headings, closed fenced code blocks, closed GFM
 * tables) so each stream flush only re-parses the growing tail block.
 *
 * Safety rule: whenever cross-block constructs (reference link definitions,
 * footnotes) appear or a container (fence, list, blockquote, indented block,
 * setext underline) may continue across a blank line, we refuse to split or
 * fall back to full-document single-tree rendering.
 */

export interface StreamingMarkdownSplit {
  blocks: string[];
  fallback: boolean;
}

const MIN_SPLIT_LENGTH = 1024;
const LINK_DEF_RE = /^[ ]{0,3}\[[^\]]+\]:/m;
const FOOTNOTE_RE = /\[\^[^\]]+\]/;
const FENCE_OPEN_RE = /^[ ]{0,3}(`{3,}|~{3,})/;
const LIST_MARKER_RE = /^[ ]{0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)/;
const BLOCKQUOTE_RE = /^[ ]{0,3}>/;
const SETEXT_UNDERLINE_RE = /^[ ]{0,3}(?:=+|-+)[ \t]*$/;
const INDENTED_RE = /^(?:[ ]{2,}|\t)/;
// CommonMark HTML block types 1-5 can span blank lines (comments, pre/script/style/textarea, PI, decl, CDATA).
const HTML_MULTI_BLOCK_RE = /^[ ]{0,3}(?:<!--|<\?|<!\[CDATA\[|<![A-Za-z]|<(?:pre|script|style|textarea)(?:[\s>]|$))/i;

export function splitStreamingMarkdown(content: string): StreamingMarkdownSplit {
  if (content.length < MIN_SPLIT_LENGTH) {
    return { blocks: [content], fallback: false };
  }
  if (LINK_DEF_RE.test(content) || FOOTNOTE_RE.test(content)) {
    return { blocks: [content], fallback: true };
  }

  const blocks: string[] = [];
  let blockStart = 0;
  let fenceChar = "";
  let fenceLen = 0;
  let inBlockquote = false;
  let inList = false;
  let pendingBlank = false;
  let hasContentInBlock = false;

  let pos = 0;
  const len = content.length;

  while (pos < len) {
    const nl = content.indexOf("\n", pos);
    const lineEnd = nl === -1 ? len : nl + 1;
    const rawLine = content.slice(pos, nl === -1 ? len : nl);
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;

    if (fenceLen > 0) {
      // Inside a fenced code block: only a matching closing fence exits.
      const trimmed = line.replace(/^[ ]{0,3}/, "");
      if (trimmed.startsWith(fenceChar.repeat(fenceLen))) {
        let k = fenceLen;
        while (k < trimmed.length && trimmed[k] === fenceChar) k += 1;
        if (trimmed.slice(k).trim() === "") {
          fenceChar = "";
          fenceLen = 0;
        }
      }
      hasContentInBlock = true;
      pos = lineEnd;
      continue;
    }

    if (line.trim() === "") {
      if (hasContentInBlock) pendingBlank = true;
      pos = lineEnd;
      continue;
    }

    // Non-blank line outside fence. Check if a previous blank line can safely
    // terminate the prior top-level block before this line starts.
    if (pendingBlank) {
      const startsList = LIST_MARKER_RE.test(line);
      const startsBlockquote = BLOCKQUOTE_RE.test(line);
      const isIndented = INDENTED_RE.test(line);
      const isSetext = SETEXT_UNDERLINE_RE.test(line);

      const canContinueContainer =
        isIndented ||
        isSetext ||
        (inList && startsList) ||
        (inBlockquote && startsBlockquote);

      if (!canContinueContainer && pos > blockStart) {
        blocks.push(content.slice(blockStart, pos));
        blockStart = pos;
        inBlockquote = false;
        inList = false;
        hasContentInBlock = false;
      }
      pendingBlank = false;
    }

    // Conservative fallback: HTML blocks that may span blank lines must render as one document.
    if (HTML_MULTI_BLOCK_RE.test(line)) {
      return { blocks: [content], fallback: true };
    }

    // Update container state for current line.
    const fenceMatch = FENCE_OPEN_RE.exec(line);
    if (fenceMatch) {
      const marker = fenceMatch[1];
      const ch = marker[0];
      const rest = line.slice(fenceMatch[0].length);
      // CommonMark: backtick info strings cannot contain backticks.
      if (ch !== "`" || !rest.includes("`")) {
        fenceChar = ch;
        fenceLen = marker.length;
      }
    } else {
      if (BLOCKQUOTE_RE.test(line)) inBlockquote = true;
      if (LIST_MARKER_RE.test(line)) inList = true;
    }

    hasContentInBlock = true;
    pos = lineEnd;
  }

  if (blockStart < len) {
    blocks.push(content.slice(blockStart));
  }

  return { blocks: blocks.length ? blocks : [content], fallback: false };
}
