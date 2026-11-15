import { memo, type ReactNode } from "react";
import Markdown, { defaultUrlTransform, type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import "./MarkdownMessage.css";

// Keep parsing options stable across stream updates and memoize saved messages.
const plugins = [remarkGfm];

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

const components: Components = {
  a: MarkdownLink,
  // Uploaded/generated assets already have authenticated previews. Markdown
  // images are explicit links, so rendering a reply never fetches remote pixels.
  img: ({ src, alt, title }) => <MarkdownLink href={src} title={title}>图片：{alt || "查看图片"}</MarkdownLink>,
  table: ({ children }) => <div className="daily-markdown-table" tabIndex={0} role="region" aria-label="表格，可横向滚动">
    <table>{children}</table>
  </div>,
  pre: ({ children }) => <pre tabIndex={0} aria-label="代码块，可横向滚动">{children}</pre>,
};

/** CommonMark accepts unfinished fences; keep the same tree while text grows. */
export default memo(function MarkdownMessage({ content }: { content: string }) {
  return <div className="daily-message-content daily-markdown">
    <Markdown remarkPlugins={plugins} components={components} urlTransform={safeUrl} skipHtml>
      {content}
    </Markdown>
  </div>;
});
