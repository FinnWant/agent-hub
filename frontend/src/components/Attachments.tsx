import { useCallback, useEffect, useRef, useState } from "react";
import { api, attachmentUrl, type ApiError, type Attachment, type SystemInfo } from "../lib/api";
import { Icon } from "./ui";

/* Files sent with a prompt: screenshots and plain-text files. The checks here only give a
   quick answer; the server decides (it sniffs the bytes, rebuilds images, refuses the rest). */

const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
const TEXT_TYPES = /^(text\/|application\/(json|xml|javascript|x-javascript|x-yaml|yaml|toml|x-sh|x-python|sql)$)/;
export const ACCEPT = [...IMAGE_TYPES, "text/*", ".md", ".txt", ".log", ".json", ".csv", ".tsv", ".yaml", ".yml",
  ".toml", ".ini", ".env.example", ".py", ".ts", ".tsx", ".js", ".jsx", ".css", ".html", ".sql", ".sh", ".go",
  ".rs", ".java", ".rb", ".diff", ".patch"].join(",");

export interface Pending {
  key: string;
  name: string;
  kind: "image" | "text";
  size: number;
  /** A local preview of an image while it uploads (object URL, revoked on removal). */
  preview?: string;
  state: "uploading" | "ready" | "error";
  error?: string;
  upload?: Attachment;
}

export const fmtSize = (n: number) =>
  n >= 2 ** 20 ? `${(n / 2 ** 20).toFixed(1)} MB` : n >= 1024 ? `${Math.round(n / 1024)} KB` : `${n} B`;

function kindOf(file: File): "image" | "text" | null {
  if (IMAGE_TYPES.includes(file.type)) return "image";
  if (!file.type || TEXT_TYPES.test(file.type)) return "text";
  return null;
}

let counter = 0;

export function useAttachments(system: SystemInfo | null) {
  const limits = system?.uploads ?? { max_image: 20 * 2 ** 20, max_text: 2 ** 20, max_files: 10 };
  const [items, setItems] = useState<Pending[]>([]);
  const itemsRef = useRef(items);
  itemsRef.current = items;

  // Revoke local previews when the composer goes away.
  useEffect(() => () => itemsRef.current.forEach((i) => i.preview && URL.revokeObjectURL(i.preview)), []);

  const patch = (key: string, change: Partial<Pending>) =>
    setItems((list) => list.map((i) => (i.key === key ? { ...i, ...change } : i)));

  const add = useCallback((files: File[]) => {
    const room = limits.max_files - itemsRef.current.filter((i) => i.state !== "error").length;
    files.forEach((file, n) => {
      const key = `a${++counter}`;
      const name = file.name || (file.type.startsWith("image/") ? "pasted-image.png" : "pasted.txt");
      const kind = kindOf(file);
      const base: Pending = { key, name, kind: kind ?? "text", size: file.size, state: "uploading" };
      let error: string | null = null;
      if (n >= room) error = `At most ${limits.max_files} files per request`;
      else if (!kind) error = "Only images (PNG, JPEG, GIF, WebP) and plain-text files can be attached";
      else if (kind === "image" && file.size > limits.max_image) error = `Images can be at most ${fmtSize(limits.max_image)}`;
      else if (kind === "text" && file.size > limits.max_text) error = `Text files can be at most ${fmtSize(limits.max_text)}`;
      else if (!file.size) error = "That file is empty";
      if (error) {
        setItems((list) => [...list, { ...base, state: "error", error }]);
        return;
      }
      const preview = kind === "image" ? URL.createObjectURL(file) : undefined;
      setItems((list) => [...list, { ...base, preview }]);
      api.upload(file, name).then(
        (upload) => patch(key, { state: "ready", upload, name: upload.name, size: upload.size }),
        (e) => patch(key, { state: "error", error: (e as ApiError).message }),
      );
    });
  }, [limits.max_files, limits.max_image, limits.max_text]);

  const remove = useCallback((key: string) => {
    const item = itemsRef.current.find((i) => i.key === key);
    if (!item) return;
    if (item.preview) URL.revokeObjectURL(item.preview);
    if (item.upload) api.deleteUpload(item.upload.id).catch(() => undefined); // unsent: else it expires
    setItems((list) => list.filter((i) => i.key !== key));
  }, []);

  /** After the request went out: the files now belong to it, so nothing is deleted. */
  const clear = useCallback(() => {
    itemsRef.current.forEach((i) => i.preview && URL.revokeObjectURL(i.preview));
    setItems([]);
  }, []);

  return {
    items,
    add,
    remove,
    clear,
    ids: items.filter((i) => i.state === "ready" && i.upload).map((i) => i.upload!.id),
    uploading: items.some((i) => i.state === "uploading"),
    failed: items.some((i) => i.state === "error"),
  };
}

/** The paperclip: opens the file picker. */
export function AttachButton({ onFiles, disabled }: { onFiles: (files: File[]) => void; disabled?: boolean }) {
  const input = useRef<HTMLInputElement>(null);
  return (
    <>
      <button type="button" className="btn btn-ghost btn-sm btn-icon" onClick={() => input.current?.click()}
        disabled={disabled} aria-label="Attach screenshots or text files"
        title="Attach screenshots or text files (or paste or drop them here)">
        <Icon name="paperclip" />
      </button>
      <input ref={input} type="file" multiple accept={ACCEPT} hidden
        onChange={(e) => {
          onFiles(Array.from(e.target.files ?? []));
          e.target.value = "";
        }} />
    </>
  );
}

/** Files waiting to go out with the prompt. */
export function PendingAttachments({ items, onRemove }: { items: Pending[]; onRemove: (key: string) => void }) {
  if (!items.length) return null;
  return (
    <ul className="attach-list" aria-label="Attached files">
      {items.map((i) => (
        <li key={i.key} className={`attach-chip is-${i.state}`}>
          {i.kind === "image" && (i.preview || i.upload)
            ? <img className="attach-thumb" src={i.upload ? attachmentUrl(i.upload.id) : i.preview} alt="" />
            : <span className="attach-icon"><Icon name="file" size={14} /></span>}
          <span className="attach-text">
            <span className="attach-name" title={i.name}>{i.name}</span>
            <span className="attach-meta" role={i.state === "error" ? "alert" : undefined}>
              {i.state === "uploading" ? "Checking…" : i.state === "error" ? i.error : fmtSize(i.size)}
            </span>
          </span>
          <button type="button" className="btn btn-ghost btn-sm btn-icon" onClick={() => onRemove(i.key)}
            aria-label={`Remove ${i.name}`} title="Remove">
            <Icon name="clear" size={12} />
          </button>
        </li>
      ))}
    </ul>
  );
}

/** Files a run (or queued task) was sent with. */
export function AttachmentList({ items, compact = false }: { items?: Attachment[]; compact?: boolean }) {
  if (!items?.length) return null;
  return (
    <ul className={`attach-list ${compact ? "is-compact" : ""}`} aria-label="Attached files">
      {items.map((a) => (
        <li key={a.id} className="attach-chip is-ready">
          <a className="attach-link" href={attachmentUrl(a.id)} target="_blank" rel="noopener noreferrer"
            title={`${a.name} · ${fmtSize(a.size)} · SHA-256 ${a.sha256.slice(0, 12)}…`}
            {...(a.kind === "text" ? { download: a.name } : {})}>
            {a.kind === "image"
              ? <img className="attach-thumb" src={attachmentUrl(a.id)} alt={a.name} loading="lazy" />
              : <span className="attach-icon"><Icon name="file" size={14} /></span>}
            {!compact && (
              <span className="attach-text">
                <span className="attach-name">{a.name}</span>
                <span className="attach-meta">{fmtSize(a.size)}</span>
              </span>
            )}
          </a>
        </li>
      ))}
    </ul>
  );
}
