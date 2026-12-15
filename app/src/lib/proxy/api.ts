/** Client functions for `/api/proxy-catalogs` (#265). Same-origin JSON. */
import type { ProxyCatalog } from "./types";

export class ProxyCatalogApiError extends Error {
  status: number;
  code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "ProxyCatalogApiError";
    this.status = status;
    this.code = code;
  }
}

async function proxyCatalogFetch<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const res = await fetch(`/api/proxy-catalogs${path}`, {
    credentials: "same-origin",
    ...options,
    headers: { "Content-Type": "application/json", ...options.headers },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}) as Record<string, unknown>);
    throw new ProxyCatalogApiError(
      (typeof body.error === "string" && body.error) ||
        `Request failed: ${res.status}`,
      res.status,
      typeof body.code === "string" ? body.code : undefined,
    );
  }
  return res.json() as Promise<T>;
}

export async function listProxyCatalogs(): Promise<ProxyCatalog[]> {
  const data = await proxyCatalogFetch<{ catalogs: ProxyCatalog[] }>("");
  return data.catalogs;
}

export function registerProxyCatalog(input: {
  url: string;
  name?: string;
}): Promise<ProxyCatalog> {
  return proxyCatalogFetch<ProxyCatalog>("", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export async function deleteProxyCatalog(id: string): Promise<void> {
  await proxyCatalogFetch<{ deleted: boolean }>(`/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
