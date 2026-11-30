// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

export const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
export const MAX_TEXT_ATTACHMENT_BYTES = 512 * 1024;
export const MAX_ATTACHMENTS_PER_TURN = 5;

const IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);
const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp"]);
const TEXT_TYPES = new Set(["text/plain", "text/markdown", "text/csv", "application/json"]);
const TEXT_EXTS = new Set([".txt", ".md", ".markdown", ".csv", ".json"]);

export interface FileLike {
  name: string;
  size: number;
  type: string;
}

export type AttachmentValidationError =
  | { code: "limit" }
  | { code: "empty"; filename: string }
  | { code: "unsupported"; filename: string }
  | { code: "too_large"; filename: string; maxLabel: string };

function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot >= 0 ? name.slice(dot).toLowerCase() : "";
}

function classifyFile(file: FileLike): "image" | "pdf" | "text" | null {
  const mime = (file.type || "").toLowerCase().split(";")[0].trim();
  const ext = extensionOf(file.name);
  if (IMAGE_TYPES.has(mime) || IMAGE_EXTS.has(ext)) return "image";
  if (mime === "application/pdf" || ext === ".pdf") return "pdf";
  if (TEXT_TYPES.has(mime) || TEXT_EXTS.has(ext)) return "text";
  return null;
}

export function validateFilesForUpload<T extends FileLike>(
  files: readonly T[],
  existingCount: number,
): { valid: T[]; error: AttachmentValidationError | null } {
  if (existingCount + files.length > MAX_ATTACHMENTS_PER_TURN) {
    return { valid: [], error: { code: "limit" } };
  }
  const valid: T[] = [];
  for (const file of files) {
    if (file.size <= 0) {
      return { valid: [], error: { code: "empty", filename: file.name } };
    }
    const kind = classifyFile(file);
    if (!kind) {
      return { valid: [], error: { code: "unsupported", filename: file.name } };
    }
    const maxBytes = kind === "text" ? MAX_TEXT_ATTACHMENT_BYTES : MAX_ATTACHMENT_BYTES;
    if (file.size > maxBytes) {
      return {
        valid: [],
        error: {
          code: "too_large",
          filename: file.name,
          maxLabel: kind === "text" ? "512 KB" : "10 MB",
        },
      };
    }
    valid.push(file);
  }
  return { valid, error: null };
}
