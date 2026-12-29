import { Platform } from "react-native";
import { storage } from "@/src/utils/storage";

const BASE = (process.env.EXPO_PUBLIC_BACKEND_URL || "").replace(/\/$/, "") + "/api";
const TOKEN_KEY = "rigrent_token";

export async function getToken(): Promise<string | null> {
  return await storage.secureGet<string | null>(TOKEN_KEY, null);
}
export async function setToken(token: string) {
  await storage.secureSet(TOKEN_KEY, token);
}
export async function clearToken() {
  await storage.secureRemove(TOKEN_KEY);
}

type Options = {
  method?: string;
  body?: any;
  auth?: boolean;
};

export async function apiFetch<T = any>(path: string, opts: Options = {}): Promise<T> {
  const { method = "GET", body, auth = true } = opts;
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (auth) {
    const token = await getToken();
    if (token) headers["Authorization"] = `Bearer ${token}`;
  }
  const res = await fetch(`${BASE}${path}`, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let data: any = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    const detail = (data && data.detail) || "Something went wrong";
    // FastAPI validation errors arrive as a list of {msg, loc}; show the first readable one.
    const first = Array.isArray(detail) ? detail[0] : null;
    const field = first?.loc?.[first.loc.length - 1];
    const friendly = first?.msg
      ? (field === "password" ? "Password must be at least 8 characters." : `${field ? field + ": " : ""}${first.msg}`)
      : "Request failed";
    throw new Error(typeof detail === "string" ? detail : friendly);
  }
  return data as T;
}

export function fileUrl(path: string): string {
  if (!path) return "";
  if (path.startsWith("http")) return path;
  return `${BASE}/files/${path}`;
}

export async function uploadFile(uri: string, name: string, type: string): Promise<string> {
  const token = await getToken();
  const form = new FormData();
  if (Platform.OS === "web") {
    const blob = await (await fetch(uri)).blob();
    form.append("file", blob, name);
  } else {
    form.append("file", { uri, name, type } as any);
  }
  const res = await fetch(`${BASE}/upload`, {
    method: "POST",
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: form,
  });
  if (!res.ok) throw new Error("Upload failed");
  const data = await res.json();
  return data.path as string;
}

export function bulkTemplateUrl(): string {
  return `${BASE}/bulk-listing-template`;
}

// Upload a CSV/Excel file of listings. dryRun=true only checks it.
export async function uploadListingsSheet(uri: string, name: string, mime: string, dryRun: boolean): Promise<any> {
  const token = await getToken();
  const form = new FormData();
  if (Platform.OS === "web") {
    const blob = await (await fetch(uri)).blob();
    form.append("file", blob, name);
  } else {
    form.append("file", { uri, name, type: mime || "application/octet-stream" } as any);
  }
  const res = await fetch(`${BASE}/bulk-listings?dry_run=${dryRun ? "true" : "false"}`, {
    method: "POST",
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: form,
  });
  const text = await res.text();
  let data: any = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    const detail = data && data.detail;
    throw new Error(typeof detail === "string" ? detail : "Upload failed");
  }
  return data;
}
