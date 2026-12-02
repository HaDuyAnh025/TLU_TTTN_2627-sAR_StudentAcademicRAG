/**
 * Dịch vụ chat cho màn sinh viên. NEXT_PUBLIC_USE_MOCK=true dùng services/mock.ts;
 * false gọi FastAPI theo docs/api_contract.md.
 */
import { clearAllKhoa, clearKhoa, createUuid } from "@/lib/storage";
import type {
  AnswerMessage,
  ChatPhase,
  ConversationDetail,
  ConversationSummary,
  FeedbackIn,
  FeedbackOut,
  UserCtx,
} from "@/lib/types";
import {
  API_BASE,
  ApiError,
  NETWORK_ERROR_MESSAGE,
  USE_MOCK,
  apiFetch,
  apiJson,
  jsonBody,
  queryString,
  readSse,
} from "./api";
import {
  CONVERSATIONS_CHANGED_EVENT,
  mockChatStream,
  mockCreateConversation,
  mockDeleteAllConversations,
  mockDeleteConversation,
  mockGetConversation,
  mockListConversations,
  mockRegenerate,
  mockSendFeedback,
} from "./mock";

export interface ChatRequest {
  session_id: string;
  conversation_id?: string;
  question: string;
  user_ctx?: UserCtx;
}

export interface ChatStreamOptions {
  /** Nhận từng đoạn chữ của câu trả lời. */
  onDelta?: (text: string) => void;
  /** Giai đoạn backend đang chạy (chỉ có ở chế độ thật). */
  onStatus?: (phase: ChatPhase) => void;
  signal?: AbortSignal;
}

function emitConversationsChanged(): void {
  window.dispatchEvent(new Event(CONVERSATIONS_CHANGED_EVENT));
}

/** POST /api/chat (SSE). Trả về AnswerMessage hoàn chỉnh; ném ApiError nếu lỗi hoặc mất kết nối. */
export async function chatStream(
  req: ChatRequest,
  options: ChatStreamOptions = {},
): Promise<AnswerMessage> {
  if (USE_MOCK) {
    return mockChatStream(
      { conversation_id: req.conversation_id, question: req.question },
      options,
    );
  }
  const response = await apiFetch("/api/chat", {
    ...jsonBody("POST", req, { Accept: "text/event-stream" }),
    signal: options.signal,
  });
  let done: AnswerMessage | null = null;
  let failure: ApiError | null = null;
  await readSse(response, (event, data) => {
    if (event === "status") options.onStatus?.((data as { phase: ChatPhase }).phase);
    else if (event === "delta") options.onDelta?.((data as { text: string }).text);
    else if (event === "done") done = data as AnswerMessage;
    else if (event === "error") {
      const body = data as { code: string; message: string };
      failure = new ApiError(body.code, body.message);
    }
  });
  if (failure) throw failure;
  // Luồng đóng mà chưa có "done": coi là mất kết nối giữa chừng.
  if (!done) throw new ApiError("network", NETWORK_ERROR_MESSAGE);
  emitConversationsChanged();
  return done;
}

// --- Hội thoại chưa được tạo (chế độ thật) ---------------------------------
// Backend chỉ tạo hội thoại khi POST /api/chat không kèm conversation_id, nên màn 1 chuyển câu hỏi
// sang màn 2 qua sessionStorage dưới một id tạm "new-…".

const DRAFT_PREFIX = "new-";
const draftKey = (id: string) => `sar_draft_${id}`;

export function isDraftId(id: string): boolean {
  return !USE_MOCK && id.startsWith(DRAFT_PREFIX);
}

export function getDraftQuestion(id: string): string | null {
  return isDraftId(id) ? window.sessionStorage.getItem(draftKey(id)) : null;
}

export function clearDraft(id: string): void {
  window.sessionStorage.removeItem(draftKey(id));
}

/** Bắt đầu cuộc trò chuyện từ màn 1; trả về id để chuyển sang /c/[id]. */
export async function startConversation(question: string): Promise<string> {
  if (USE_MOCK) return (await mockCreateConversation(question)).conversation_id;
  const id = `${DRAFT_PREFIX}${createUuid()}`;
  window.sessionStorage.setItem(draftKey(id), question);
  return id;
}

/** GET /api/conversations?session_id= */
export function listConversations(sessionId: string): Promise<ConversationSummary[]> {
  if (USE_MOCK) return mockListConversations();
  return apiJson(`/api/conversations${queryString({ session_id: sessionId })}`);
}

/** GET /api/conversations/{id}?session_id= — null nếu không tồn tại. */
export async function getConversation(
  id: string,
  sessionId: string,
): Promise<ConversationDetail | null> {
  if (USE_MOCK) return mockGetConversation(id);
  try {
    return await apiJson<ConversationDetail>(
      `/api/conversations/${encodeURIComponent(id)}${queryString({ session_id: sessionId })}`,
    );
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/** DELETE /api/conversations/{id}?session_id= */
export async function deleteConversation(id: string, sessionId: string): Promise<void> {
  if (USE_MOCK) return mockDeleteConversation(id);
  if (isDraftId(id)) {
    clearDraft(id);
    return;
  }
  await apiFetch(
    `/api/conversations/${encodeURIComponent(id)}${queryString({ session_id: sessionId })}`,
    { method: "DELETE" },
  );
  clearKhoa(id);
  emitConversationsChanged();
}

/** DELETE /api/conversations?session_id= */
export async function deleteAllConversations(sessionId: string): Promise<void> {
  if (USE_MOCK) return mockDeleteAllConversations();
  await apiFetch(`/api/conversations${queryString({ session_id: sessionId })}`, {
    method: "DELETE",
  });
  clearAllKhoa();
  emitConversationsChanged();
}

/** POST /api/feedback — gửi hoặc đổi đánh giá Đúng/Sai. */
export function sendFeedback(input: FeedbackIn): Promise<FeedbackOut> {
  if (USE_MOCK) return mockSendFeedback(input);
  return apiJson("/api/feedback", jsonBody("POST", input));
}

/** POST /api/messages/{id}/regenerate — trả về AnswerMessage mới thay thế câu cũ. */
export async function regenerate(
  messageId: string,
  sessionId: string,
  options: { signal?: AbortSignal } = {},
): Promise<AnswerMessage> {
  if (USE_MOCK) return mockRegenerate(messageId, options);
  const message = await apiJson<AnswerMessage>(
    `/api/messages/${encodeURIComponent(messageId)}/regenerate`,
    { ...jsonBody("POST", { session_id: sessionId }), signal: options.signal },
  );
  emitConversationsChanged();
  return message;
}

/** GET /api/files/{doc_id}?page= — URL xem file gốc; `#page=` để trình xem PDF mở đúng trang. */
export function fileUrl(docId: string, page?: number | string): string {
  const query = page !== undefined ? `?page=${encodeURIComponent(String(page))}#page=${encodeURIComponent(String(page))}` : "";
  return `${API_BASE}/api/files/${encodeURIComponent(docId)}${query}`;
}

export type FileKind = "inline" | "download" | "external" | "missing";

/**
 * Hỏi backend xem file gốc phục vụ được kiểu nào (không tải hết file):
 * inline = PDF/ảnh xem được trong khung; download = định dạng khác; external = backend chuyển sang
 * trang công khai (tài liệu có dữ liệu cá nhân hoặc là trang web); missing = không có file.
 */
export async function probeFile(docId: string, signal?: AbortSignal): Promise<FileKind> {
  const controller = new AbortController();
  signal?.addEventListener("abort", () => controller.abort(), { once: true });
  const response = await fetch(fileUrl(docId), { redirect: "manual", signal: controller.signal });
  if (response.type === "opaqueredirect") return "external";
  if (!response.ok) return "missing";
  const type = response.headers.get("content-type") ?? "";
  controller.abort(); // chỉ cần header
  return type.includes("pdf") || type.startsWith("image/") ? "inline" : "download";
}

/** Đăng ký nhận thông báo khi danh sách hội thoại thay đổi (cùng tab hoặc tab khác). */
export function subscribeConversations(callback: () => void): () => void {
  window.addEventListener(CONVERSATIONS_CHANGED_EVENT, callback);
  window.addEventListener("storage", callback);
  return () => {
    window.removeEventListener(CONVERSATIONS_CHANGED_EVENT, callback);
    window.removeEventListener("storage", callback);
  };
}
