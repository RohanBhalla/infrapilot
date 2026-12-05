// Download generated files, one at a time or all together as a .zip, built in the browser.
// The zip is "stored" (no compression): the files are small text, and it keeps this short
// with no extra library.
import type { ChatMessage, GeneratedFile, Plan } from "./api";

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(data: Uint8Array): number {
  let c = 0xffffffff;
  for (const byte of data) c = CRC_TABLE[(c ^ byte) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

/** Paths are kept as given, but never absolute or with "..", so unzipping stays in one folder. */
export function safePath(path: string): string {
  const parts = path.replace(/\\/g, "/").split("/").filter((p) => p && p !== "." && p !== "..");
  return parts.join("/") || "file.txt";
}

export function zipFiles(files: { path: string; content: string }[]): Blob {
  const enc = new TextEncoder();
  const local: Uint8Array[] = [];
  const central: Uint8Array[] = [];
  let offset = 0;
  // 2026-01-01 00:00 in DOS time, so the same files give the same zip.
  const time = 0;
  const date = ((2026 - 1980) << 9) | (1 << 5) | 1;

  for (const file of files) {
    const name = enc.encode(safePath(file.path));
    const data = enc.encode(file.content);
    const crc = crc32(data);

    const header = new DataView(new ArrayBuffer(30));
    header.setUint32(0, 0x04034b50, true);
    header.setUint16(4, 20, true); // version needed
    header.setUint16(6, 0x0800, true); // names are UTF-8
    header.setUint16(8, 0, true); // stored
    header.setUint16(10, time, true);
    header.setUint16(12, date, true);
    header.setUint32(14, crc, true);
    header.setUint32(18, data.length, true);
    header.setUint32(22, data.length, true);
    header.setUint16(26, name.length, true);
    local.push(new Uint8Array(header.buffer), name, data);

    const entry = new DataView(new ArrayBuffer(46));
    entry.setUint32(0, 0x02014b50, true);
    entry.setUint16(4, (3 << 8) | 20, true); // made by Unix, so the file mode below is used
    entry.setUint16(6, 20, true);
    entry.setUint16(8, 0x0800, true);
    entry.setUint16(10, 0, true);
    entry.setUint16(12, time, true);
    entry.setUint16(14, date, true);
    entry.setUint32(16, crc, true);
    entry.setUint32(20, data.length, true);
    entry.setUint32(24, data.length, true);
    entry.setUint16(28, name.length, true);
    entry.setUint32(38, (0o100644 << 16) >>> 0, true); // a normal file, readable by everyone
    entry.setUint32(42, offset, true);
    central.push(new Uint8Array(entry.buffer), name);

    offset += 30 + name.length + data.length;
  }

  const centralSize = central.reduce((n, part) => n + part.length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, files.length, true);
  end.setUint16(10, files.length, true);
  end.setUint32(12, centralSize, true);
  end.setUint32(16, offset, true);
  return new Blob([...local, ...central, new Uint8Array(end.buffer)], { type: "application/zip" });
}

/** A short README for the zip: what this is and how to use it. */
export function readme(message: ChatMessage, plan?: Plan): string {
  const lines = ["# InfraPilot files", ""];
  lines.push(plan?.summary || message.content, "");
  lines.push("## Files", "", ...(message.files ?? []).map((f) => `- \`${safePath(f.path)}\``), "");
  if (plan?.setup.length) lines.push("## Setup", "", ...plan.setup.map((s, i) => `${i + 1}. ${s}`), "");
  if (plan?.notes.length) lines.push("## Notes", "", ...plan.notes.map((n) => `- ${n}`), "");
  if (plan?.estimated_cost_note) lines.push("## Cost", "", plan.estimated_cost_note, "");
  lines.push("Unzip this into the root of your repository; each file is already at its path.", "");
  return lines.join("\n");
}

/** The zip's files: the generated ones plus a README (unless one was generated). */
export function bundleFiles(message: ChatMessage, plan?: Plan): { path: string; content: string }[] {
  const files = message.files ?? [];
  const taken = new Set(files.map((f) => safePath(f.path).toLowerCase()));
  const name = taken.has("readme.md") ? "INFRAPILOT.md" : "README.md";
  return [...files, { path: name, content: readme(message, plan) }];
}

export function save(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function downloadFile(file: GeneratedFile) {
  const name = safePath(file.path).split("/").pop() || "file.txt";
  save(new Blob([file.content], { type: "text/plain;charset=utf-8" }), name);
}

export function downloadAll(message: ChatMessage, plan?: Plan) {
  save(zipFiles(bundleFiles(message, plan)), `infrapilot-${message.id.slice(0, 8)}.zip`);
}
