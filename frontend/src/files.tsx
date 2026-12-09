// A generated file under a reply: collapsed to one line (its path, what kind of file it is and
// its length) until opened, then shown as highlighted code so it reads as code, not chat text.
import { useState } from "react";
import type { ReactNode } from "react";
import type { GeneratedFile } from "./api";
import { downloadFile } from "./download";
import { Icon, fileIcon } from "./icons";

/** What the file is, in words: the label next to its path. */
export function fileKind(path: string, content: string): string {
  const name = path.split("/").pop() ?? path;
  if (/^\.github\/workflows\/.+\.ya?ml$/.test(path)) return "GitHub Actions workflow";
  if (/\.ya?ml$/.test(name) && content.includes("AWSTemplateFormatVersion")) return "CloudFormation template";
  if (/\.ya?ml$/.test(name) && /^kind:\s/m.test(content)) return "Kubernetes manifest";
  if (/\.ya?ml$/.test(name)) return "YAML";
  if (name === "Dockerfile" || name.endsWith(".Dockerfile")) return "Dockerfile";
  if (name === ".dockerignore") return "Docker ignore list";
  if (name.endsWith(".json")) return "JSON";
  return "Text";
}

type Token = { text: string; cls?: string };

const VALUE = /(!(?:Ref|GetAtt|Sub|Join|If|Equals|Not|And|Or|Select|Split|FindInMap|GetAZs|ImportValue|Base64|Cidr|Condition)\b)|("(?:[^"\\]|\\.)*"|'[^']*')|(\$\{\{[^}]*\}\}|\$\{[^}]*\})|(\b(?:true|false|null|yes|no)\b|-?\b\d+(?:\.\d+)?\b)/g;

function values(text: string): Token[] {
  const out: Token[] = [];
  let last = 0;
  for (const m of text.matchAll(VALUE)) {
    if (m.index! > last) out.push({ text: text.slice(last, m.index) });
    const cls = m[1] ? "tok-fn" : m[2] ? "tok-str" : m[3] ? "tok-var" : "tok-num";
    out.push({ text: m[0], cls });
    last = m.index! + m[0].length;
  }
  if (last < text.length) out.push({ text: text.slice(last) });
  return out;
}

/** Where a trailing "# comment" starts, ignoring a "#" inside quotes. */
function commentAt(line: string): number {
  let quote: string | null = null;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (quote) {
      if (c === quote) quote = null;
    } else if (c === '"' || c === "'") {
      quote = c;
    } else if (c === "#" && (i === 0 || /\s/.test(line[i - 1]))) {
      return i;
    }
  }
  return -1;
}

function yamlLine(line: string): Token[] {
  const hash = commentAt(line);
  const code = hash < 0 ? line : line.slice(0, hash);
  const out: Token[] = [];
  const key = /^(\s*(?:-\s+)?)([\w$./-]+|"[^"]*")(:)(?=\s|$)/.exec(code);
  if (key) {
    out.push({ text: key[1] }, { text: key[2], cls: "tok-key" }, { text: key[3] });
    out.push(...values(code.slice(key[0].length)));
  } else {
    out.push(...values(code));
  }
  if (hash >= 0) out.push({ text: line.slice(hash), cls: "tok-comment" });
  return out;
}

function dockerLine(line: string): Token[] {
  if (/^\s*#/.test(line)) return [{ text: line, cls: "tok-comment" }];
  const m = /^(\s*)([A-Z]+)(\b.*)$/.exec(line);
  return m ? [{ text: m[1] }, { text: m[2], cls: "tok-key" }, ...values(m[3])] : values(line);
}

export function highlight(path: string, content: string): ReactNode[] {
  const name = path.split("/").pop() ?? path;
  const yaml = /\.ya?ml$/.test(name);
  const docker = name === "Dockerfile" || name.endsWith(".Dockerfile");
  return content.split("\n").map((line, i) => {
    const tokens = yaml ? yamlLine(line) : docker ? dockerLine(line) : [{ text: line }];
    return (
      <span className="code-line" key={i}>
        {tokens.map((t, j) => (t.cls ? <span className={t.cls} key={j}>{t.text}</span> : t.text))}
        {"\n"}
      </span>
    );
  });
}

export function FileBlock({ file }: { file: GeneratedFile }) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const lines = file.content.replace(/\n$/, "").split("\n").length;

  async function copy() {
    try {
      await navigator.clipboard.writeText(file.content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  }

  return (
    <figure className={`file-block ${open ? "file-block-open" : ""}`}>
      <figcaption>
        <button type="button" className="file-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
          <span className="file-chevron" aria-hidden="true">{open ? "▾" : "▸"}</span>
          <Icon name={fileIcon(file.path, file.content)} size={15} />
          <code>{file.path}</code>
          <span className="file-kind">{fileKind(file.path, file.content)}</span>
          <span className="file-lines">{lines} lines</span>
        </button>
        <span className="file-actions">
          <button type="button" className="copy-button" onClick={copy}>
            {copied ? "Copied" : "Copy"}
          </button>
          <button type="button" className="copy-button" onClick={() => downloadFile(file)}>
            Download
          </button>
        </span>
      </figcaption>
      {open && (
        <pre className="code-view">
          <code>{highlight(file.path, file.content)}</code>
        </pre>
      )}
    </figure>
  );
}
