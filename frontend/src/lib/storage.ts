export const MOCK_STORAGE_PREFIX = "sar_mock_";
const SESSION_ID_KEY = "sar_session_id";
const ADMIN_TOKEN_KEY = "sar_admin_token";

function isBrowser(): boolean {
  return typeof window !== "undefined" && typeof window.localStorage !== "undefined";
}

export function getStorageItem(key: string): string | null {
  if (!isBrowser()) return null;
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function setStorageItem(key: string, value: string): void {
  if (!isBrowser()) return;
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Ignore storage quota or private-mode errors
  }
}

export function removeStorageItem(key: string): void {
  if (!isBrowser()) return;
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Ignore storage access errors
  }
}

export function getJsonStorage<T>(key: string, fallback: T): T {
  const raw = getStorageItem(key);
  if (!raw) return fallback;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

export function setJsonStorage<T>(key: string, value: T): void {
  try {
    setStorageItem(key, JSON.stringify(value));
  } catch {
    // Ignore serialization errors
  }
}

export function mockStorageKey(name: string): string {
  return name.startsWith(MOCK_STORAGE_PREFIX)
    ? name
    : `${MOCK_STORAGE_PREFIX}${name}`;
}

export function getMockStorage<T>(name: string, fallback: T): T {
  return getJsonStorage<T>(mockStorageKey(name), fallback);
}

export function setMockStorage<T>(name: string, value: T): void {
  setJsonStorage<T>(mockStorageKey(name), value);
}

export function removeMockStorage(name: string): void {
  removeStorageItem(mockStorageKey(name));
}

export function clearAllMockStorage(): void {
  if (!isBrowser()) return;
  try {
    const keysToRemove: string[] = [];
    for (let i = 0; i < window.localStorage.length; i += 1) {
      const key = window.localStorage.key(i);
      if (key && key.startsWith(MOCK_STORAGE_PREFIX)) {
        keysToRemove.push(key);
      }
    }
    for (const key of keysToRemove) {
      window.localStorage.removeItem(key);
    }
  } catch {
    // Ignore storage access errors
  }
}

export function getOrCreateSessionId(): string {
  if (!isBrowser()) return "";
  const existing = getStorageItem(SESSION_ID_KEY);
  if (existing) return existing;

  const generated = createUuid();
  setStorageItem(SESSION_ID_KEY, generated);
  return generated;
}

export function getAdminToken(): string | null {
  return getStorageItem(ADMIN_TOKEN_KEY);
}

export function setAdminToken(token: string): void {
  setStorageItem(ADMIN_TOKEN_KEY, token);
}

export function clearAdminToken(): void {
  removeStorageItem(ADMIN_TOKEN_KEY);
}

/** UUID v4; randomUUID chỉ có ở ngữ cảnh an toàn (https/localhost) nên có đường dự phòng. */
export function createUuid(): string {
  if (typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
  const bytes = window.crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

// Khóa (K37, K38…) đang áp dụng cho từng hội thoại. API không trả lại user_ctx nên frontend tự nhớ.
const KHOA_PREFIX = "sar_khoa_";

export function getKhoa(conversationId: string): number | null {
  const value = Number(getStorageItem(`${KHOA_PREFIX}${conversationId}`));
  return Number.isInteger(value) && value > 0 ? value : null;
}

export function setKhoa(conversationId: string, khoa: number): void {
  setStorageItem(`${KHOA_PREFIX}${conversationId}`, String(khoa));
}

export function clearKhoa(conversationId: string): void {
  removeStorageItem(`${KHOA_PREFIX}${conversationId}`);
}

export function clearAllKhoa(): void {
  if (!isBrowser()) return;
  Object.keys(window.localStorage)
    .filter((key) => key.startsWith(KHOA_PREFIX))
    .forEach((key) => window.localStorage.removeItem(key));
}
