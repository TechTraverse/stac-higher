import { promises as dns } from "node:dns";
import { BlockList, isIP } from "node:net";

export const DEFAULT_TIMEOUT_MS = 10_000;
export const DEFAULT_MAX_BYTES = 5 * 1024 * 1024;

export class SafeFetchError extends Error {
  constructor(
    message: string,
    public readonly code:
      | "invalid_url"
      | "blocked_host"
      | "timeout"
      | "too_large"
      | "upstream",
    public readonly status: number,
  ) {
    super(message);
    this.name = "SafeFetchError";
  }
}

export interface SafeFetchOptions {
  method?: string;
  headers?: HeadersInit;
  body?: BodyInit;
  timeoutMs?: number;
  maxBytes?: number;
  /**
   * Opt-in extra check on every redirect hop, after the host check: return
   * false to refuse the hop (403 `blocked_host`). For callers whose first URL
   * passed an allowlist that a redirect must not be able to leave (#265).
   */
  allowRedirect?: (next: URL, method: string) => boolean | Promise<boolean>;
}

export interface SafeFetchResult {
  status: number;
  headers: Headers;
  body: Uint8Array;
}

function getAllowList(): Set<string> {
  const raw = process.env.SAFE_FETCH_ALLOW_HOSTS ?? "";
  return new Set(
    raw
      .split(",")
      .map((s) => s.trim().toLowerCase())
      .filter(Boolean),
  );
}

const blocked = new BlockList();
// Ranges that are not globally routable unicast, from the IANA IPv4 and IPv6
// special-purpose registries. Not exhaustive of every odd corner (see
// docs/ISSUES.md for what is knowingly left open).
for (const [net, prefix] of [
  ["0.0.0.0", 8],
  ["10.0.0.0", 8],
  ["100.64.0.0", 10], // carrier-grade NAT
  ["127.0.0.0", 8],
  ["169.254.0.0", 16], // link-local, cloud metadata
  ["172.16.0.0", 12],
  ["192.0.0.0", 24], // IETF protocol assignments
  ["192.0.2.0", 24], // documentation
  ["192.88.99.0", 24], // deprecated 6to4 relay anycast
  ["192.168.0.0", 16],
  ["198.18.0.0", 15], // benchmarking
  ["198.51.100.0", 24], // documentation
  ["203.0.113.0", 24], // documentation
  ["224.0.0.0", 4], // multicast
  ["240.0.0.0", 4], // reserved + broadcast
] as const) {
  blocked.addSubnet(net, prefix, "ipv4");
}
// IPv6 reserved / non-public space.
for (const [net, prefix] of [
  ["::", 96], // unspecified, loopback and IPv4-compatible `::a.b.c.d`
  ["::ffff:0:0:0", 96], // IPv4-translated (SIIT), embeds an IPv4 address
  ["64:ff9b::", 96], // NAT64, embeds an IPv4 address
  ["64:ff9b:1::", 48], // local-use NAT64
  ["100::", 64], // discard-only
  ["2001::", 32], // Teredo
  ["2001:2::", 48], // benchmarking
  ["2001:10::", 28], // deprecated ORCHID
  ["2001:db8::", 32], // documentation
  ["2002::", 16], // 6to4, embeds an IPv4 address
  ["3fff::", 20], // documentation
  ["fc00::", 7], // unique local
  ["fe80::", 10], // link-local
  ["fec0::", 10], // deprecated site-local
  ["ff00::", 8], // multicast
] as const) {
  blocked.addSubnet(net, prefix, "ipv6");
}

/** Expand an IPv6 text address to its 8 16-bit groups (null if malformed). */
function ipv6Groups(addr: string): number[] | null {
  let text = addr.toLowerCase();
  const zone = text.indexOf("%");
  if (zone !== -1) text = text.slice(0, zone);
  const dotted = text.match(/^(.*:)(\d+\.\d+\.\d+\.\d+)$/);
  if (dotted) {
    if (isIP(dotted[2]) !== 4) return null;
    const [a, b, c, d] = dotted[2].split(".").map(Number);
    text = `${dotted[1]}${((a << 8) | b).toString(16)}:${((c << 8) | d).toString(16)}`;
  }
  const halves = text.split("::");
  if (halves.length > 2) return null;
  const head = halves[0] ? halves[0].split(":") : [];
  const tail = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  const fill = 8 - head.length - tail.length;
  if (halves.length === 2 ? fill < 1 : fill !== 0) return null;
  const parts = [...head, ...Array<string>(halves.length === 2 ? fill : 0).fill("0"), ...tail];
  const groups = parts.map((p) => (/^[0-9a-f]{1,4}$/.test(p) ? parseInt(p, 16) : NaN));
  return groups.length === 8 && groups.every((g) => !Number.isNaN(g)) ? groups : null;
}

export function isPrivateIPv4(addr: string): boolean {
  if (isIP(addr) !== 4) return true;
  return blocked.check(addr, "ipv4");
}

export function isPrivateIPv6(addr: string): boolean {
  const groups = ipv6Groups(addr);
  if (!groups) return true;
  // IPv4-mapped (::ffff:a.b.c.d, which Node normalises to ::ffff:7f00:1):
  // judge the embedded IPv4 address.
  if (groups.slice(0, 5).every((g) => g === 0) && groups[5] === 0xffff) {
    const v4 = [groups[6] >> 8, groups[6] & 0xff, groups[7] >> 8, groups[7] & 0xff];
    return isPrivateIPv4(v4.join("."));
  }
  return blocked.check(groups.map((g) => g.toString(16)).join(":"), "ipv6");
}

export function isPrivateAddress(addr: string): boolean {
  const kind = isIP(addr);
  if (kind === 4) return isPrivateIPv4(addr);
  if (kind === 6) return isPrivateIPv6(addr);
  return true;
}

function stripBrackets(host: string): string {
  if (host.startsWith("[") && host.endsWith("]")) {
    return host.slice(1, -1);
  }
  return host;
}

async function assertHostAllowed(hostname: string): Promise<void> {
  const host = stripBrackets(hostname.toLowerCase());
  const allow = getAllowList();
  if (allow.has(host)) return;

  const literal = isIP(host);
  if (literal) {
    if (isPrivateAddress(host)) {
      throw new SafeFetchError(
        `Host ${host} resolves to a private/loopback address`,
        "blocked_host",
        403,
      );
    }
    return;
  }

  let addrs: { address: string }[];
  try {
    addrs = await dns.lookup(host, { all: true });
  } catch (err) {
    const msg = err instanceof Error ? err.message : "DNS lookup failed";
    throw new SafeFetchError(`DNS lookup failed: ${msg}`, "upstream", 502);
  }

  for (const { address } of addrs) {
    if (isPrivateAddress(address)) {
      throw new SafeFetchError(
        `Host ${host} resolves to a private/loopback address (${address})`,
        "blocked_host",
        403,
      );
    }
  }
}

interface FetchLogEntry {
  method: string;
  host: string;
  status: number;
  bytes: number;
  elapsed_ms: number;
  outcome: "ok" | "error";
  code?: SafeFetchError["code"] | "unknown";
}

function emitFetchLog(entry: FetchLogEntry): void {
  if (process.env.SAFE_FETCH_LOG === "0") return;
  const line = JSON.stringify({ event: "safe_fetch", ...entry });
  if (entry.outcome === "error") console.warn(line);
  else console.info(line);
}

const MAX_REDIRECTS = 5;
const CROSS_ORIGIN_HEADERS = new Set([
  "accept",
  "accept-language",
  "content-type",
  "user-agent",
]);
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);

/**
 * Issue the request with `redirect: "manual"` and follow Location headers
 * ourselves, so every hop passes the same host check as the first. Semantics
 * follow fetch: 303 (and 301/302 for POST) become a body-less GET; 307/308
 * replay method and body. Only a safelist of harmless headers crosses an origin change.
 */
async function fetchFollowingRedirects(
  first: URL,
  init: { method: string; headers?: HeadersInit; body?: BodyInit },
  signal: AbortSignal,
  allowRedirect?: SafeFetchOptions["allowRedirect"],
): Promise<Response> {
  let current = first;
  let { method, headers, body } = init;
  for (let hop = 0; ; hop++) {
    const res = await fetch(current.toString(), {
      method,
      headers,
      body,
      redirect: "manual",
      signal,
    });
    const location = res.headers.get("location");
    if (!REDIRECT_STATUSES.has(res.status) || !location) return res;

    try {
      await res.body?.cancel();
    } catch {
      // ignore
    }
    if (hop >= MAX_REDIRECTS) {
      throw new SafeFetchError(
        `Too many redirects (more than ${MAX_REDIRECTS})`,
        "upstream",
        502,
      );
    }
    let next: URL;
    try {
      next = new URL(location, current);
    } catch {
      throw new SafeFetchError("Invalid redirect location", "upstream", 502);
    }
    if (next.protocol !== "http:" && next.protocol !== "https:") {
      throw new SafeFetchError(
        "Redirect to a non-http(s) URL refused",
        "blocked_host",
        403,
      );
    }
    await assertHostAllowed(next.hostname);

    if (
      res.status === 303 ||
      ((res.status === 301 || res.status === 302) && method === "POST")
    ) {
      if (method !== "HEAD") method = "GET";
      body = undefined;
    }
    if (allowRedirect && !(await allowRedirect(next, method))) {
      throw new SafeFetchError(
        "Redirect to a URL outside the allowed set refused",
        "blocked_host",
        403,
      );
    }
    if (next.origin !== current.origin && headers) {
      // Safelist, not blocklist: anything else (authorization, cookie,
      // X-BFF-Auth, x-api-key, ...) may be a credential for the first origin.
      const kept = new Headers();
      for (const [name, value] of new Headers(headers)) {
        if (CROSS_ORIGIN_HEADERS.has(name)) kept.set(name, value);
      }
      headers = kept;
    }
    current = next;
  }
}

export async function safeFetch(
  url: string,
  opts: SafeFetchOptions = {},
): Promise<SafeFetchResult> {
  const startedAt = Date.now();
  const method = (opts.method ?? "GET").toUpperCase();
  let host = "";

  try {
    let parsed: URL;
    try {
      parsed = new URL(url);
    } catch {
      throw new SafeFetchError("Invalid URL", "invalid_url", 400);
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new SafeFetchError(
        "Only http and https URLs are allowed",
        "invalid_url",
        403,
      );
    }
    host = stripBrackets(parsed.hostname.toLowerCase());

    await assertHostAllowed(parsed.hostname);

    const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    const maxBytes = opts.maxBytes ?? DEFAULT_MAX_BYTES;

    let upstream: Response;
    try {
      upstream = await fetchFollowingRedirects(
        parsed,
        { method, headers: opts.headers, body: opts.body },
        AbortSignal.timeout(timeoutMs),
        opts.allowRedirect,
      );
    } catch (err) {
      if (err instanceof SafeFetchError) throw err;
      if (err instanceof Error && err.name === "TimeoutError") {
        throw new SafeFetchError(
          `Upstream request timed out after ${timeoutMs}ms`,
          "timeout",
          504,
        );
      }
      const msg = err instanceof Error ? err.message : "Unknown error";
      throw new SafeFetchError(
        `Upstream request failed: ${msg}`,
        "upstream",
        502,
      );
    }

    const declared = upstream.headers.get("content-length");
    if (declared && Number(declared) > maxBytes) {
      throw new SafeFetchError(
        `Upstream response exceeds ${maxBytes} bytes`,
        "too_large",
        413,
      );
    }

    const chunks: Uint8Array[] = [];
    let received = 0;

    if (upstream.body) {
      const reader = upstream.body.getReader();
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value) {
          received += value.byteLength;
          if (received > maxBytes) {
            try {
              await reader.cancel();
            } catch {
              // ignore
            }
            throw new SafeFetchError(
              `Upstream response exceeds ${maxBytes} bytes`,
              "too_large",
              413,
            );
          }
          chunks.push(value);
        }
      }
    } else {
      const buf = new Uint8Array(await upstream.arrayBuffer());
      if (buf.byteLength > maxBytes) {
        throw new SafeFetchError(
          `Upstream response exceeds ${maxBytes} bytes`,
          "too_large",
          413,
        );
      }
      chunks.push(buf);
    }

    const body = new Uint8Array(
      received || chunks.reduce((n, c) => n + c.byteLength, 0),
    );
    let offset = 0;
    for (const c of chunks) {
      body.set(c, offset);
      offset += c.byteLength;
    }

    emitFetchLog({
      method,
      host,
      status: upstream.status,
      bytes: received,
      elapsed_ms: Date.now() - startedAt,
      outcome: "ok",
    });

    return { status: upstream.status, headers: upstream.headers, body };
  } catch (err) {
    const elapsed_ms = Date.now() - startedAt;
    if (err instanceof SafeFetchError) {
      emitFetchLog({
        method,
        host,
        status: err.status,
        bytes: 0,
        elapsed_ms,
        outcome: "error",
        code: err.code,
      });
    } else {
      emitFetchLog({
        method,
        host,
        status: 0,
        bytes: 0,
        elapsed_ms,
        outcome: "error",
        code: "unknown",
      });
    }
    throw err;
  }
}

export function errorToResponse(err: unknown): Response {
  if (err instanceof SafeFetchError) {
    return new Response(JSON.stringify({ error: err.message }), {
      status: err.status,
      headers: { "Content-Type": "application/json" },
    });
  }
  const msg = err instanceof Error ? err.message : "Unknown error";
  return new Response(JSON.stringify({ error: msg }), {
    status: 500,
    headers: { "Content-Type": "application/json" },
  });
}
