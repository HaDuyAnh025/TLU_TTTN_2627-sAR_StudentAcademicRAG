/**
 * Dịch vụ quản trị. NEXT_PUBLIC_USE_MOCK=true dùng services/mock.ts;
 * false gọi FastAPI theo docs/api_contract.md (Bearer JWT; 401 → đăng nhập lại).
 */
import { clearAdminToken, getAdminToken, setAdminToken } from "@/lib/storage";
import type {
  AddDocumentInput,
  AdminFeedbackItem,
  AdminFeedbackList,
  AdminLoginRequest,
  AdminLoginResponse,
  ChunkListQuery,
  ChunkListResponse,
  DocumentDetail,
  DocumentListQuery,
  DocumentListResponse,
  DocumentRow,
  DocumentStatusResponse,
  FeedbackTab,
  RetrieveTestResponse,
} from "@/lib/types";
import {
  ApiError,
  USE_MOCK,
  apiFetch,
  apiJson,
  jsonBody,
  queryString,
} from "./api";
import {
  ADMIN_CHANGED_EVENT,
  MockLoginError,
  mockAddDocument,
  mockAdminLogin,
  mockDeleteDocument,
  mockDocumentStatus,
  mockExportFeedbackCsv,
  mockGetDocument,
  mockListChunks,
  mockListDocuments,
  mockListFeedback,
  mockReindexDocument,
  mockRetrieveTest,
  mockUpdateFeedback,
} from "./mock";

const TOKEN_CHANGED_EVENT = "sar:admin-token-changed";
export const ADMIN_UNAUTHORIZED_EVENT = "sar:admin-unauthorized";

/** Sai tên đăng nhập hoặc mật khẩu (khác với lỗi kết nối). */
export function isInvalidCredentials(error: unknown): boolean {
  return (
    error instanceof MockLoginError ||
    (error instanceof ApiError && error.code === "invalid_credentials")
  );
}

/** Backend từ chối vì kho tài liệu đang đóng băng (409) — là thông tin, không phải sự cố. */
export function isFrozenIndex(error: unknown): error is ApiError {
  return error instanceof ApiError && error.code === "frozen_index";
}

/** Mục nằm trong hàng chờ tải lên của backend (chưa chunk/index). */
export function isQueuedUpload(doc: { doc_id: string }): boolean {
  return !USE_MOCK && doc.doc_id.startsWith("up_");
}

// --- Phiên đăng nhập -------------------------------------------------------

/** POST /api/admin/login — lưu JWT vào localStorage (sar_admin_token). */
export async function login(req: AdminLoginRequest): Promise<void> {
  const res = USE_MOCK
    ? await mockAdminLogin(req)
    : await apiJson<AdminLoginResponse>("/api/admin/login", jsonBody("POST", req));
  setAdminToken(res.access_token);
  window.dispatchEvent(new Event(TOKEN_CHANGED_EVENT));
}

export function logout(): void {
  clearAdminToken();
  window.dispatchEvent(new Event(TOKEN_CHANGED_EVENT));
}

export { getAdminToken };

/** Dùng với useSyncExternalStore để theo dõi token. */
export function subscribeAdminToken(callback: () => void): () => void {
  window.addEventListener(TOKEN_CHANGED_EVENT, callback);
  window.addEventListener("storage", callback);
  return () => {
    window.removeEventListener(TOKEN_CHANGED_EVENT, callback);
    window.removeEventListener("storage", callback);
  };
}

/** Nhận thông báo khi dữ liệu admin (tài liệu, phản hồi) thay đổi. */
export function subscribeAdminData(callback: () => void): () => void {
  window.addEventListener(ADMIN_CHANGED_EVENT, callback);
  window.addEventListener("storage", callback);
  return () => {
    window.removeEventListener(ADMIN_CHANGED_EVENT, callback);
    window.removeEventListener("storage", callback);
  };
}

function emitAdminChanged(): void {
  window.dispatchEvent(new Event(ADMIN_CHANGED_EVENT));
}

/** Gọi endpoint quản trị kèm Bearer; 401 thì xóa token (AdminAuthGuard sẽ đưa về trang đăng nhập). */
async function adminFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${getAdminToken() ?? ""}`);
  try {
    return await apiFetch(path, { ...init, headers });
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      // Nhiều request cùng nhận 401: chỉ báo một lần.
      if (getAdminToken()) window.dispatchEvent(new Event(ADMIN_UNAUTHORIZED_EVENT));
      logout();
    }
    throw error;
  }
}

async function adminJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  return (await (await adminFetch(path, init)).json()) as T;
}

const docPath = (id: string) => `/api/admin/documents/${encodeURIComponent(id)}`;

// --- Tài liệu --------------------------------------------------------------

/** GET /api/admin/documents?q&category&status */
export function listDocuments(query: DocumentListQuery = {}): Promise<DocumentListResponse> {
  if (USE_MOCK) return mockListDocuments(query);
  return adminJson(
    `/api/admin/documents${queryString({ q: query.q, category: query.category, status: query.status })}`,
  );
}

/** GET /api/admin/documents/{id} — null nếu không tồn tại. */
export async function getDocument(id: string): Promise<DocumentDetail | null> {
  if (USE_MOCK) return mockGetDocument(id);
  try {
    return await adminJson<DocumentDetail>(docPath(id));
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/** POST /api/admin/documents — multipart (file) hoặc JSON {url, ...}. Backend thật chỉ xếp hàng chờ. */
export async function addDocument(input: AddDocumentInput): Promise<DocumentRow> {
  if (USE_MOCK) return mockAddDocument(input);
  let init: RequestInit;
  if (input.source === "file") {
    if (!input.file) throw new ApiError("invalid_request", "Thiếu file tải lên.");
    const form = new FormData();
    form.set("file", input.file);
    form.set("title", input.title);
    form.set("category", input.category);
    if (input.effective_date) form.set("effective_date", input.effective_date);
    form.set("replace_existing", String(input.replace_existing));
    init = { method: "POST", body: form };
  } else {
    init = jsonBody("POST", {
      url: input.url,
      title: input.title,
      category: input.category,
      effective_date: input.effective_date,
      replace_existing: input.replace_existing,
    });
  }
  const row = await adminJson<DocumentRow>("/api/admin/documents", init);
  emitAdminChanged();
  return row;
}

/** POST /api/admin/documents/{id}/reindex — backend thật trả 409 frozen_index. */
export async function reindexDocument(id: string): Promise<void> {
  if (USE_MOCK) {
    await mockReindexDocument(id);
    return;
  }
  await adminFetch(`${docPath(id)}/reindex`, { method: "POST" });
  emitAdminChanged();
}

/** DELETE /api/admin/documents/{id} — backend thật chỉ xóa được mục còn trong hàng chờ. */
export async function deleteDocument(id: string): Promise<{ ok: boolean; deleted_chunks: number }> {
  if (USE_MOCK) return mockDeleteDocument(id);
  const res = await adminJson<{ ok: boolean; deleted_chunks: number }>(docPath(id), {
    method: "DELETE",
  });
  emitAdminChanged();
  return res;
}

/** GET /api/admin/documents/{id}/status */
export function getDocumentStatus(id: string): Promise<DocumentStatusResponse> {
  if (USE_MOCK) return mockDocumentStatus(id);
  return adminJson(`${docPath(id)}/status`);
}

/** GET /api/admin/documents/{id}/chunks */
export function listChunks(id: string, query: ChunkListQuery = {}): Promise<ChunkListResponse> {
  if (USE_MOCK) return mockListChunks(id, query);
  return adminJson(
    `${docPath(id)}/chunks${queryString({
      type: query.type,
      q: query.q?.trim(),
      page: query.page,
      cursor: query.cursor,
    })}`,
  );
}

/** POST /api/admin/retrieve-test */
export function retrieveTest(req: {
  question: string;
  doc_id?: string;
}): Promise<RetrieveTestResponse> {
  if (USE_MOCK) return mockRetrieveTest(req);
  return adminJson("/api/admin/retrieve-test", jsonBody("POST", req));
}

// --- Phản hồi --------------------------------------------------------------

/** GET /api/admin/feedback?tab= */
export function listFeedback(tab: FeedbackTab = "all"): Promise<AdminFeedbackList> {
  if (USE_MOCK) return mockListFeedback(tab);
  return adminJson(`/api/admin/feedback${queryString({ tab })}`);
}

/** PATCH /api/admin/feedback/{id} */
export async function updateFeedback(
  id: string,
  patch: { handled?: boolean; in_test_set?: boolean },
): Promise<AdminFeedbackItem> {
  if (USE_MOCK) return mockUpdateFeedback(id, patch);
  const item = await adminJson<AdminFeedbackItem>(
    `/api/admin/feedback/${encodeURIComponent(id)}`,
    jsonBody("PATCH", patch),
  );
  emitAdminChanged();
  return item;
}

/** GET /api/admin/feedback/export.csv — giữ nguyên byte (UTF-8 có BOM). */
export async function exportFeedbackCsv(): Promise<Blob> {
  if (USE_MOCK) {
    return new Blob([await mockExportFeedbackCsv()], { type: "text/csv;charset=utf-8" });
  }
  return (await adminFetch("/api/admin/feedback/export.csv")).blob();
}
