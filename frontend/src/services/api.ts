/** Cấu hình và tiện ích HTTP dùng chung cho tầng services (hợp đồng: docs/api_contract.md). */
export const API_BASE = (process.env.NEXT_PUBLIC_API_BASE ?? "").replace(/\/+$/, "");

/** true (mặc định) = dữ liệu mẫu; NEXT_PUBLIC_USE_MOCK=false = gọi FastAPI thật. */
export const USE_MOCK = process.env.NEXT_PUBLIC_USE_MOCK !== "false";

export const NETWORK_ERROR_MESSAGE =
  "Mất kết nối tới máy chủ. Kiểm tra mạng rồi bấm “Thử lại”.";

/** Lời nhắn thay cho lời của backend ở một số mã lỗi. */
const MESSAGE_OVERRIDES: Record<string, string> = {
  rate_limited: "Bạn hỏi hơi nhanh, đợi vài giây nhé",
  budget_exceeded: "Hệ thống tạm ngưng do vượt hạn mức hôm nay",
};

export class ApiError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly status = 0,
  ) {
    super(MESSAGE_OVERRIDES[code] ?? message);
    this.name = "ApiError";
  }
}

export function errorMessage(error: unknown, fallback: string): string {
  return error instanceof ApiError ? error.message : fallback;
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

async function toApiError(response: Response): Promise<ApiError> {
  let code = "http_error";
  let message = `Máy chủ báo lỗi (${response.status}).`;
  try {
    const body = (await response.json()) as { code?: string; message?: string };
    if (body.code) code = body.code;
    if (body.message) message = body.message;
  } catch {
    // Phản hồi không phải JSON: giữ lời nhắn mặc định.
  }
  return new ApiError(code, message, response.status);
}

/** fetch tới API_BASE; lỗi mạng và mã HTTP lỗi đều thành ApiError (hủy bằng signal giữ nguyên AbortError). */
export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, init);
  } catch (error) {
    if (isAbortError(error)) throw error;
    throw new ApiError("network", NETWORK_ERROR_MESSAGE);
  }
  if (!response.ok) throw await toApiError(response);
  return response;
}

export async function apiJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await apiFetch(path, init);
  return (await response.json()) as T;
}

export function jsonBody(method: string, body: unknown, headers: Record<string, string> = {}): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  };
}

export function queryString(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

/** Đọc luồng text/event-stream, gọi onEvent cho từng khối `event:` + `data:` (JSON). */
export async function readSse(
  response: Response,
  onEvent: (event: string, data: unknown) => void,
): Promise<void> {
  if (!response.body) throw new ApiError("network", NETWORK_ERROR_MESSAGE);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    let chunk: ReadableStreamReadResult<Uint8Array>;
    try {
      chunk = await reader.read();
    } catch (error) {
      if (isAbortError(error)) throw error;
      throw new ApiError("network", NETWORK_ERROR_MESSAGE);
    }
    if (chunk.done) return;
    buffer += decoder.decode(chunk.value, { stream: true }).replace(/\r\n/g, "\n");
    let end = buffer.indexOf("\n\n");
    while (end >= 0) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      let event = "message";
      const data: string[] = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
      }
      if (data.length > 0) onEvent(event, JSON.parse(data.join("\n")));
      end = buffer.indexOf("\n\n");
    }
  }
}
