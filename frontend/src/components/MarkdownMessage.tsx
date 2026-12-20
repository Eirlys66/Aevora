import { Children, cloneElement, isValidElement, memo, useMemo, type ReactNode } from "react";
import Markdown, { defaultUrlTransform, type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { splitStreamingMarkdown } from "../ui/streamingMarkdownBlocks";
import StudioShareCard from "./StudioShareCard";
import "./MarkdownMessage.css";

// Keep parsing options stable across stream updates and memoize saved messages.
const plugins = [remarkGfm];
const STUDIO_CARD_RE = /(\[\[studio-card:[A-Za-z0-9_-]{4,80}\]\])/g;
const STUDIO_CARD_EXACT_RE = /^\[\[studio-card:([A-Za-z0-9_-]{4,80})\]\]$/;

function safeUrl(value: string): string {
  const safe = defaultUrlTransform(value);
  if (!safe || /[\u0000-\u0020\u007f-\u009f]/.test(safe)) return "";
  try {
    const url = new URL(safe, "https://aevora.invalid/");
    return ["http:", "https:", "mailto:"].includes(url.protocol) ? safe : "";
  } catch {
    return "";
  }
}

function MarkdownLink({ href, title, children }: { href?: string; title?: string; children?: ReactNode }) {
  if (!href) return <span>{children}</span>;
  return <a href={href} title={title} target={href.startsWith("#") ? undefined : "_blank"}
    rel="noopener noreferrer">{children}</a>;
}

/**
 * Replace `[[studio-card:<id>]]` ONLY inside plain text nodes of allowed prose containers,
 * skipping `code`, `pre`, and `a` elements so fenced code blocks, inline code, and links stay literal.
 */
function transformProseChildren(children: ReactNode): { nodes: ReactNode; hasCard: boolean } {
  let hasCard = false;
  const nodes = Children.map(children, (child, idx) => {
    if (typeof child === "string") {
      if (!child.includes("[[studio-card:")) return child;
      const parts = child.split(STUDIO_CARD_RE);
      return parts.map((part, pIdx) => {
        const m = part.match(STUDIO_CARD_EXACT_RE);
        if (m) {
          hasCard = true;
          return <StudioShareCard key={`card-${idx}-${pIdx}-${m[1]}`} creationId={m[1]} />;
        }
        return part || null;
      });
    }
    if (isValidElement(child)) {
      const tag = typeof child.type === "string" ? child.type.toLowerCase() : "";
      if (tag === "code" || tag === "pre" || tag === "a" || child.type === MarkdownLink) {
        return child;
      }
      const props = child.props as { children?: ReactNode };
      if (props && props.children !== undefined) {
        const inner = transformProseChildren(props.children);
        if (inner.hasCard) {
          hasCard = true;
          return cloneElement(child, undefined, inner.nodes);
        }
      }
    }
    return child;
  });
  return { nodes, hasCard };
}

const baseComponents: Components = {
  a: MarkdownLink,
  // Uploaded/generated assets already have authenticated previews. Markdown
  // images are explicit links, so rendering a reply never fetches remote pixels.
  img: ({ src, alt, title }) => <MarkdownLink href={src} title={title}>图片：{alt || "查看图片"}</MarkdownLink>,
  table: ({ children }) => <div className="daily-markdown-table" tabIndex={0} role="region" aria-label="表格，可横向滚动">
    <table>{children}</table>
  </div>,
  pre: ({ children }) => <pre tabIndex={0} aria-label="代码块，可横向滚动">{children}</pre>,
};

const cardAwareComponents: Components = {
  ...baseComponents,
  p: ({ children }) => {
    const { nodes, hasCard } = transformProseChildren(children);
    return hasCard ? <div className="daily-markdown-card-block">{nodes}</div> : <p>{nodes}</p>;
  },
  li: ({ children }) => {
    const { nodes } = transformProseChildren(children);
    return <li>{nodes}</li>;
  },
  blockquote: ({ children }) => {
    const { nodes } = transformProseChildren(children);
    return <blockquote>{nodes}</blockquote>;
  },
};

const MarkdownBlock = memo(function MarkdownBlock({
  content,
  allowCards = false,
}: {
  content: string;
  allowCards?: boolean;
}) {
  return <Markdown
    remarkPlugins={plugins}
    components={allowCards ? cardAwareComponents : baseComponents}
    urlTransform={safeUrl}
    skipHtml
  >
    {content}
  </Markdown>;
});

/** CommonMark accepts unfinished fences; keep the same tree while text grows. */
export default memo(function MarkdownMessage({ content, streaming = false }: { content: string; streaming?: boolean }) {
  const split = useMemo(
    () => (streaming ? splitStreamingMarkdown(content) : null),
    [content, streaming],
  );
  if (split && !split.fallback && split.blocks.length > 1) {
    return <div className="daily-message-content daily-markdown">
      {split.blocks.map((block, index) => <MarkdownBlock key={index} content={block} allowCards={false} />)}
    </div>;
  }
  return <div className="daily-message-content daily-markdown">
    <MarkdownBlock key="full" content={content} allowCards={!streaming} />
  </div>;
});
