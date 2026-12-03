"use client";

import { Trash2 } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChatThread } from "@/components/student/ChatThread";
import type { PendingQuestion, Selection } from "@/components/student/ChatThread";
import { QuestionComposer } from "@/components/student/QuestionComposer";
import { SourcePanel } from "@/components/student/SourcePanel";
import { Button } from "@/components/ui/Button";
import { Dialog } from "@/components/ui/Dialog";
import { Input } from "@/components/ui/Input";
import { useToast } from "@/components/ui/Toast";
import { getKhoa, getOrCreateSessionId, setKhoa } from "@/lib/storage";
import type { AnswerMessage, ClarifyOption } from "@/lib/types";
import { USE_MOCK, errorMessage, isAbortError, NETWORK_ERROR_MESSAGE } from "@/services/api";
import {
  chatStream,
  clearDraft,
  deleteConversation,
  getConversation,
  getDraftQuestion,
  isDraftId,
} from "@/services/chat.service";

type LoadState = "loading" | "ready" | "not_found" | "load_error";

function firstSelection(message: AnswerMessage | undefined): Selection | null {
  if (!message || message.status !== "ok" || message.citations.length === 0) return null;
  return { messageId: message.message_id, n: message.citations[0].n };
}

export function ConversationView({ conversationId }: { conversationId: string }) {
  const router = useRouter();
  const toast = useToast();

  const [loadState, setLoadState] = useState<LoadState>("loading");
  const [title, setTitle] = useState("");
  const [messages, setMessages] = useState<AnswerMessage[]>([]);
  const [pending, setPending] = useState<PendingQuestion | null>(null);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [input, setInput] = useState("");
  const [inputError, setInputError] = useState<string | undefined>();
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [khoa, setKhoaState] = useState<number | null>(null);
  const [khoaOpen, setKhoaOpen] = useState(false);
  const [khoaInput, setKhoaInput] = useState("");
  const [khoaError, setKhoaError] = useState<string | undefined>();
  const [reloadKey, setReloadKey] = useState(0);
  // Id thật của hội thoại; với hội thoại mới ("new-…") chỉ có sau khi backend trả lời câu đầu.
  const idRef = useRef(conversationId);
  // Khóa đang áp dụng: lấy từ user_ctx của API; localStorage chỉ là dự phòng.
  const khoaRef = useRef<number | null>(null);
  const inFlightRef = useRef(false);

  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const scrolledOnce = useRef(false);

  const applyKhoa = useCallback((id: string, value: number | null) => {
    khoaRef.current = value;
    setKhoaState(value);
    if (value) setKhoa(id, value);
  }, []);

  const send = useCallback(
    async (question: string, khoaOverride?: number) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      inFlightRef.current = true;
      const currentId = idRef.current;
      const draft = isDraftId(currentId);
      const useKhoa = khoaOverride ?? khoaRef.current ?? undefined;
      setPending({ question, status: "loading", streamText: "", khoa: useKhoa });
      try {
        const message = await chatStream(
          {
            session_id: getOrCreateSessionId(),
            conversation_id: draft ? undefined : currentId,
            question,
            user_ctx: useKhoa ? { khoa: useKhoa } : undefined,
          },
          {
            signal: controller.signal,
            onStatus: (phase) => setPending((p) => (p ? { ...p, phase } : p)),
            onDelta: (text) =>
              setPending((p) =>
                p ? { ...p, status: "streaming", streamText: p.streamText + text } : p,
              ),
          },
        );
        const realId = message.conversation_id;
        const appliedKhoa = message.user_ctx?.khoa ?? useKhoa;
        if (appliedKhoa) applyKhoa(realId, appliedKhoa);
        if (draft) {
          clearDraft(currentId);
          idRef.current = realId;
          // Đổi URL mà không tải lại trang (giữ nguyên câu trả lời đang hiển thị);
          // chỉ khi người dùng còn đang ở đúng trang này.
          if (window.location.pathname === `/c/${currentId}`) {
            window.history.replaceState(null, "", `/c/${realId}`);
          }
          // Tiêu đề chính thức (backend cắt theo từ); lỗi thì giữ tiêu đề tạm, không ảnh hưởng câu trả lời.
          getConversation(realId, getOrCreateSessionId())
            .then((conversation) => {
              if (conversation) setTitle(conversation.title);
            })
            .catch(() => {});
        }
        setMessages((prev) => [...prev, message]);
        setPending(null);
        const next = firstSelection(message);
        if (next) setSelection(next);
      } catch (error) {
        if (controller.signal.aborted || isAbortError(error)) return;
        const text = errorMessage(error, NETWORK_ERROR_MESSAGE);
        setPending({ question, status: "error", streamText: "", errorText: text, khoa: useKhoa });
        toast.error("Không gửi được câu hỏi", text);
      } finally {
        if (abortRef.current === controller) inFlightRef.current = false;
      }
    },
    [toast, applyKhoa],
  );

  // Tải hội thoại; hội thoại mới từ màn 1 (hoặc câu hỏi chờ ở mock) thì tự gửi.
  useEffect(() => {
    let cancelled = false;
    const currentId = idRef.current;

    async function load() {
      // Nhường một nhịp: nếu effect bị hủy ngay (StrictMode ở dev) thì không gửi gì.
      await Promise.resolve();
      // Đang chờ câu trả lời (trang vừa bị ẩn rồi hiện lại): không tải lại, không gửi lại.
      if (cancelled || inFlightRef.current) return;
      if (isDraftId(currentId)) {
        const question = getDraftQuestion(currentId);
        if (cancelled) return;
        if (!question) {
          setLoadState("not_found");
          return;
        }
        // Tiêu đề tạm: cả câu hỏi, CSS tự cắt bằng "…" (không cắt giữa chữ).
        setTitle(question);
        setLoadState("ready");
        void send(question);
        return;
      }
      try {
        const conversation = await getConversation(currentId, getOrCreateSessionId());
        if (cancelled) return;
        if (!conversation) {
          setLoadState("not_found");
          return;
        }
        setTitle(conversation.title);
        setMessages(conversation.messages);
        setPending(null);
        applyKhoa(currentId, conversation.user_ctx?.khoa ?? getKhoa(currentId));
        setSelection(
          firstSelection(
            [...conversation.messages]
              .reverse()
              .find((m) => m.status === "ok" && m.citations.length > 0),
          ),
        );
        setLoadState("ready");
        if (conversation.pending_question) void send(conversation.pending_question);
      } catch {
        if (!cancelled) setLoadState("load_error");
      }
    }

    void load();
    // Không hủy request đang chạy khi rời trang: backend vẫn xử lý, hủy rồi gửi lại sẽ tạo trùng.
    return () => {
      cancelled = true;
    };
  }, [conversationId, reloadKey, send, applyKhoa]);

  // Cuộn xuống cuối khi có tin nhắn / trạng thái mới (không cuộn ở lần hiển thị đầu).
  const streamLength = pending?.streamText.length ?? 0;
  useEffect(() => {
    if (loadState !== "ready") return;
    if (!scrolledOnce.current) {
      scrolledOnce.current = true;
      return;
    }
    bottomRef.current?.scrollIntoView({ block: "end", behavior: "smooth" });
  }, [loadState, messages.length, pending?.status, streamLength]);

  const handleSelectCitation = useCallback((messageId: string, n: number) => {
    setSelection({ messageId, n });
  }, []);

  const handleReplaceMessage = useCallback((oldId: string, next: AnswerMessage) => {
    setMessages((prev) => prev.map((m) => (m.message_id === oldId ? next : m)));
    if (next.message_id !== oldId) {
      setSelection((sel) => (sel?.messageId === oldId ? firstSelection(next) : sel));
    }
  }, []);

  function handleSubmit() {
    const question = input.trim();
    if (!question) {
      setInputError("Bạn chưa nhập câu hỏi. Hãy gõ câu hỏi trước khi gửi.");
      textareaRef.current?.focus();
      return;
    }
    setInputError(undefined);
    setInput("");
    void send(question);
  }

  function handleRelatedClick(question: string) {
    setInput(question);
    setInputError(undefined);
    textareaRef.current?.focus();
    toast.info("Đã điền câu hỏi gợi ý", "Bấm nút gửi để hỏi tiếp trong cuộc trò chuyện này.");
  }

  const handleClarify = useCallback(
    (question: string, option: ClarifyOption) => void send(question, option.value),
    [send],
  );

  // Các lựa chọn khóa gần nhất mà backend đã hỏi (dùng làm gợi ý trong hộp thoại đổi khóa).
  const khoaOptions =
    [...messages].reverse().find((m) => m.status === "need_khoa")?.clarify?.options ?? [];

  function saveKhoa(value: number) {
    applyKhoa(idRef.current, value);
    setKhoaOpen(false);
    toast.info("Đã đổi khóa", `Các câu hỏi tiếp theo sẽ trả lời theo khóa ${value}.`);
  }

  function handleSaveKhoa() {
    const value = Number(khoaInput);
    if (!Number.isInteger(value) || value < 20 || value > 60) {
      setKhoaError("Nhập số khóa từ 20 đến 60, ví dụ 38.");
      return;
    }
    saveKhoa(value);
  }

  async function handleDelete() {
    setDeleting(true);
    abortRef.current?.abort();
    inFlightRef.current = false;
    try {
      await deleteConversation(idRef.current, getOrCreateSessionId());
      setDeleteOpen(false);
      toast.success("Đã xóa hội thoại", `“${title}” đã được xóa khỏi lịch sử.`);
      router.push("/");
    } catch (error) {
      toast.error("Không xóa được hội thoại", errorMessage(error, "Vui lòng thử lại."));
      setDeleting(false);
    }
  }

  const selectedCitation = useMemo(() => {
    if (!selection) return null;
    const message = messages.find((m) => m.message_id === selection.messageId);
    const citation = message?.citations.find((c) => c.n === selection.n) ?? null;
    return citation && message
      ? {
          citation,
          total: message.citations.length,
          position: message.citations.indexOf(citation) + 1,
        }
      : null;
  }, [messages, selection]);

  const latestSourceCount = useMemo(() => {
    const latest = [...messages].reverse().find((m) => m.status === "ok" && m.citations.length > 0);
    return latest?.citations.length ?? 0;
  }, [messages]);

  if (loadState === "loading") {
    return (
      <div role="status" className="px-6 py-14 text-body text-text-muted">
        Đang tải cuộc trò chuyện…
      </div>
    );
  }

  if (loadState === "load_error") {
    return (
      <div role="alert" className="mx-auto flex w-full max-w-chat flex-col items-start gap-4 px-6 py-14">
        <h1 className="text-h1 text-text-primary">Không tải được cuộc trò chuyện</h1>
        <p className="text-body text-text-secondary">{NETWORK_ERROR_MESSAGE}</p>
        <Button
          onClick={() => {
            setLoadState("loading");
            setReloadKey((k) => k + 1);
          }}
        >
          Thử lại
        </Button>
      </div>
    );
  }

  if (loadState === "not_found") {
    return (
      <div className="mx-auto flex w-full max-w-chat flex-col items-start gap-4 px-6 py-14">
        <h1 className="text-h1 text-text-primary">Không tìm thấy cuộc trò chuyện</h1>
        <p className="text-body text-text-secondary">
          Cuộc trò chuyện này không còn trong lịch sử (có thể đã bị xóa).
        </p>
        <Link
          href="/"
          className="inline-flex h-control items-center rounded-md border border-brand-navy bg-brand-navy px-4 text-label text-text-on-brand hover:opacity-90"
        >
          Bắt đầu cuộc trò chuyện mới
        </Link>
      </div>
    );
  }

  return (
    <div className="flex flex-col xl:h-screen xl:flex-row">
      <section aria-label="Cuộc trò chuyện" className="flex min-w-0 flex-1 flex-col xl:h-screen">
        <header className="flex items-center justify-between gap-4 border-b border-border-default bg-bg-surface px-6 py-4 lg:px-8">
          <div className="min-w-0">
            <h1 className="truncate text-h2 text-text-primary">{title}</h1>
            <p className="truncate text-caption text-text-muted">
              {latestSourceCount > 0
                ? `Câu trả lời dựa trên ${latestSourceCount} nguồn từ văn bản của trường`
                : "Câu trả lời luôn kèm nguồn trích dẫn từ văn bản của trường"}
            </p>
            {!USE_MOCK && khoa ? (
              <p className="mt-1 flex flex-wrap items-center gap-2 text-caption text-text-secondary">
                Đang trả lời theo khóa {khoa}
                <button
                  type="button"
                  className="cursor-pointer font-medium text-brand-navy underline"
                  onClick={() => {
                    setKhoaInput(String(khoa));
                    setKhoaError(undefined);
                    setKhoaOpen(true);
                  }}
                >
                  Đổi khóa
                </button>
              </p>
            ) : null}
          </div>
          <Button
            variant="secondary"
            size="sm"
            className="shrink-0"
            icon={<Trash2 size={16} aria-hidden="true" />}
            onClick={() => setDeleteOpen(true)}
          >
            Xóa hội thoại
          </Button>
        </header>

        <div className="px-6 py-6 xl:min-h-0 xl:flex-1 xl:overflow-y-auto">
          <div className="mx-auto w-full max-w-chat">
            <ChatThread
              messages={messages}
              pending={pending}
              selection={selection}
              onSelectCitation={handleSelectCitation}
              onReplaceMessage={handleReplaceMessage}
              onRelatedClick={handleRelatedClick}
              onRetry={() => pending && void send(pending.question, pending.khoa)}
              onClarify={handleClarify}
            />
            <div ref={bottomRef} />
          </div>
        </div>

        <div className="px-6 pb-4 pt-2">
          <div className="mx-auto w-full max-w-chat">
            <QuestionComposer
              value={input}
              onChange={(v) => {
                setInput(v);
                if (inputError) setInputError(undefined);
              }}
              onSubmit={handleSubmit}
              error={inputError}
              disabled={pending !== null && pending.status !== "error"}
              placeholder="Hỏi về quy chế, học phí, học bổng, đăng ký học phần…"
              textareaRef={textareaRef}
            />
            <p className="mt-2 text-center text-caption-sm text-text-muted">
              Câu trả lời được tạo từ văn bản chính thức của trường. Hãy kiểm tra nguồn trích dẫn
              trước khi làm thủ tục.
            </p>
          </div>
        </div>
      </section>

      <SourcePanel
        citation={selectedCitation?.citation ?? null}
        total={selectedCitation?.total ?? 0}
        position={selectedCitation?.position ?? 0}
      />

      <Dialog
        open={khoaOpen}
        onOpenChange={setKhoaOpen}
        title="Đổi khóa"
        description="Một số quy định khác nhau theo khóa. Khóa mới áp dụng cho các câu hỏi tiếp theo."
        footer={
          <>
            <Button variant="secondary" onClick={() => setKhoaOpen(false)}>
              Hủy
            </Button>
            <Button onClick={handleSaveKhoa}>Lưu</Button>
          </>
        }
      >
        {khoaOptions.length > 0 ? (
          <div role="group" aria-label="Chọn nhanh khóa" className="mb-4 flex flex-wrap gap-2">
            {khoaOptions.map((o) => (
              <Button key={o.value} variant="secondary" size="sm" onClick={() => saveKhoa(o.value)}>
                {o.label}
              </Button>
            ))}
          </div>
        ) : null}
        <Input
          label="Khóa của bạn"
          type="number"
          inputMode="numeric"
          min={20}
          max={60}
          value={khoaInput}
          error={khoaError}
          onChange={(e) => {
            setKhoaInput(e.target.value);
            setKhoaError(undefined);
          }}
        />
      </Dialog>

      <Dialog
        open={deleteOpen}
        onOpenChange={setDeleteOpen}
        title="Xóa cuộc trò chuyện này?"
        description={
          <>
            “{title}” sẽ bị xóa. Xóa vĩnh viễn, không khôi phục được. Bạn sẽ được đưa về màn hình bắt
            đầu.
            <span className="mt-2 block text-caption text-text-muted">
              Riêng phản hồi đã được quản trị viên đưa vào bộ kiểm thử được giữ ẩn danh.
            </span>
          </>
        }
        footer={
          <>
            <Button variant="secondary" disabled={deleting} onClick={() => setDeleteOpen(false)}>
              Hủy
            </Button>
            <Button variant="danger" loading={deleting} onClick={handleDelete}>
              Xóa hội thoại
            </Button>
          </>
        }
      />
    </div>
  );
}
