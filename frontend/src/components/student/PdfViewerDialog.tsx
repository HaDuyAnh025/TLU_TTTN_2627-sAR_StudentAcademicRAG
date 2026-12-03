"use client";

import * as RadixDialog from "@radix-ui/react-dialog";
import { Download, ExternalLink, File as FileIcon, X } from "lucide-react";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { useToast } from "@/components/ui/Toast";
import { cleanExcerpt } from "@/lib/citation";
import type { Citation } from "@/lib/types";
import { useReturnFocus } from "@/lib/use-return-focus";
import { USE_MOCK } from "@/services/api";
import { fileUrl, probeFile } from "@/services/chat.service";
import type { FileKind } from "@/services/chat.service";

export interface PdfViewerDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  citation: Citation;
}

/** Khung xem file gốc (chế độ thật). Mock không có file nên hiện đoạn văn của "trang". */
function FileFrame({
  citation,
  onKind,
}: {
  citation: Citation;
  onKind: (kind: FileKind) => void;
}) {
  const [kind, setKind] = useState<FileKind | "loading" | "error">("loading");

  useEffect(() => {
    const controller = new AbortController();
    probeFile(citation.doc_id, controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setKind(result);
        onKind(result);
      })
      .catch(() => {
        if (!controller.signal.aborted) setKind("error");
      });
    return () => controller.abort();
  }, [citation.doc_id, onKind]);

  if (kind === "inline") {
    return (
      <iframe
        src={fileUrl(citation.doc_id, citation.page)}
        title={`Văn bản gốc: ${citation.title}`}
        className="h-[55vh] w-full border border-border-default bg-white"
      />
    );
  }

  const messages = {
    loading: "Đang mở file gốc…",
    download: "Định dạng này không xem trực tiếp được. Bấm “Tải file” để mở.",
    external:
      "File gốc không được phục vụ trực tiếp. Bấm “Mở trang gốc” để xem tại trang công khai của trường.",
    missing: "Máy chủ không có file gốc cho tài liệu này.",
    error: "Mất kết nối tới máy chủ nên chưa mở được file.",
  } as const;
  return (
    <p role="status" className="rounded-lg bg-bg-surface px-4 py-6 text-center text-body-sm text-text-secondary">
      {messages[kind]}
    </p>
  );
}

export function PdfViewerDialog({ open, onOpenChange, citation }: PdfViewerDialogProps) {
  const toast = useToast();
  const { onOpenAutoFocus, onCloseAutoFocus } = useReturnFocus();
  const page = citation.page ?? "—";
  const fileName = citation.file ?? citation.title;
  // "external": backend không phục vụ file gốc mà chuyển sang trang công khai của trường.
  const [fileKind, setFileKind] = useState<FileKind | undefined>();
  const external = !USE_MOCK && fileKind === "external";

  function handleDownload() {
    if (USE_MOCK) {
      toast.info(
        "Đang ở chế độ dữ liệu mẫu",
        "Chưa có file PDF thật. Khi nối backend, nút này tải file từ /api/files/{doc_id}.",
      );
      return;
    }
    window.open(fileUrl(citation.doc_id, citation.page), "_blank", "noopener,noreferrer");
    toast.success(
      external ? "Đã mở trang gốc" : "Đã mở trong tab mới",
      external ? "Trang công khai của trường được mở ở tab mới." : `${fileName} · Trang ${page}`,
    );
  }

  return (
    <RadixDialog.Root open={open} onOpenChange={onOpenChange}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-40 bg-scrim" />
        <RadixDialog.Content
          onOpenAutoFocus={onOpenAutoFocus}
          onCloseAutoFocus={onCloseAutoFocus}
          className="fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100vh-32px)] w-[calc(100vw-32px)] max-w-[760px] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl bg-bg-surface shadow-dialog"
        >
          <header className="flex items-center gap-3 px-5 py-4">
            <FileIcon size={22} aria-hidden="true" className="shrink-0 text-text-tertiary" />
            <div className="min-w-0 flex-1">
              <RadixDialog.Title className="truncate text-h3 text-text-primary">
                {citation.title}
              </RadixDialog.Title>
              <RadixDialog.Description className="truncate text-caption-sm text-text-muted">
                {fileName} · Trang {page}
              </RadixDialog.Description>
            </div>
            <RadixDialog.Close asChild>
              <Button variant="ghost" iconOnly aria-label="Đóng" className="text-text-secondary">
                <X size={18} aria-hidden="true" />
              </Button>
            </RadixDialog.Close>
          </header>

          <div className="overflow-y-auto bg-bg-pdf-viewer px-3 py-4 sm:px-6 sm:py-6">
            {USE_MOCK ? (
              <div className="mx-auto max-w-[560px] bg-white px-11 py-12 shadow-dialog">
                <p className="text-center font-serif text-caption text-text-muted">— Trang {page} —</p>
                <p className="mt-6 whitespace-pre-line font-serif text-body-lg leading-[1.6] text-text-primary">
                  {citation.excerpt_before}
                  <mark className="rounded-xs bg-bg-highlight text-inherit">
                    {citation.excerpt_highlight}
                  </mark>
                  {citation.excerpt_after}
                </p>
              </div>
            ) : (
              <>
                <p className="mb-3 max-h-24 overflow-y-auto whitespace-pre-line rounded-lg bg-bg-highlight px-4 py-3 text-body-sm text-text-primary">
                  {cleanExcerpt(citation.excerpt_highlight)}
                </p>
                {open ? <FileFrame citation={citation} onKind={setFileKind} /> : null}
              </>
            )}
          </div>

          <footer className="flex flex-wrap justify-end gap-3 px-5 py-4">
            <Button
              variant="secondary"
              icon={
                USE_MOCK ? (
                  <Download size={16} aria-hidden="true" />
                ) : (
                  <ExternalLink size={16} aria-hidden="true" />
                )
              }
              onClick={handleDownload}
            >
              {USE_MOCK ? "Tải PDF" : external ? "Mở trang gốc" : "Mở trong tab mới"}
            </Button>
            <RadixDialog.Close asChild>
              <Button>Đóng</Button>
            </RadixDialog.Close>
          </footer>
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}
