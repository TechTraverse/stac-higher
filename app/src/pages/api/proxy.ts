import type { APIRoute } from "astro";
import { timingSafeEqual } from "node:crypto";
import { authzError } from "@/lib/authz/guard";
import { forwardUpstream } from "@/lib/http/forward";
import { LOGIN_REQUIRED_HEADER } from "@/lib/http/login-required";
import { jsonResponse } from "@/lib/http/response";
import { DEFAULT_MAX_BYTES } from "@/lib/http/safe-fetch";
import { targetInCatalog } from "@/lib/proxy/catalog-url";
import {
  PROXY_TARGET_NOT_REGISTERED,
  STACINDEX_CATALOGS_URL,
} from "@/lib/proxy/constants";
import { registeredCatalogUrls } from "@/lib/proxy/storage";

// Never forward `authorization` or `cookie`: in oidc mode the caller's
// `Authorization: Bearer <app JWT>` is what authenticated them to THIS app, and
// sending it to a caller-chosen host would leak a credential this app consumed.
// No in-app client sends upstream credentials through the proxy.
const FORWARDED_REQUEST_HEADERS = ["content-type", "accept"];
// No cache-control / etag / last-modified: see `ALL` below (#267).
const FORWARDED_RESPONSE_HEADERS = ["content-type"];

const jsonError = (message: string, status: number): Response =>
  jsonResponse(status, { error: message });

const notRegistered = (message: string): Response =>
  jsonResponse(403, { error: message, code: PROXY_TARGET_NOT_REGISTERED });

const STACINDEX_HREF = new URL(STACINDEX_CATALOGS_URL).href;

async function isProxyTargetAllowed(
  target: URL,
  method: string,
): Promise<boolean> {
  if (method === "GET" && target.href === STACINDEX_HREF) return true;
  const urls = await registeredCatalogUrls();
  return urls.some((u) => targetInCatalog(target, u));
}

function tokensMatch(a: string, b: string): boolean {
  const aBuf = Buffer.from(a);
  const bBuf = Buffer.from(b);
  if (aBuf.length !== bBuf.length) return false;
  return timingSafeEqual(aBuf, bBuf);
}

// #267: every call is the one URL /api/proxy (the catalog is the X-Proxy-Target
// request header) and the answer depends on the caller's session, so no HTTP
// cache may store any response from this route, the route's own refusals
// included. `no-store` rather than `private` + `Vary`: a still-fresh private
// entry would be served after sign-out (masking the 401), and revalidation
// (`no-cache`) is not forwarded upstream, so it would only cost a full refetch.
// The upstream's own policy and validators are deliberately not passed on.
export const ALL: APIRoute = async (ctx) => {
  const res = await handle(ctx);
  res.headers.set("Cache-Control", "no-store");
  return res;
};

const handle: APIRoute = async ({ request, locals }) => {
  // Login required (#212): the proxy fetches a caller-chosen public host, so
  // anonymous callers would make the app an open relay. Any authenticated
  // role will do; dev-bypass mode carries a static authenticated identity, so
  // local dev and the e2e suite are unaffected. Checked first so nothing is
  // parsed or fetched for an anonymous caller.
  if (!locals.auth?.authenticated) {
    const res = authzError(401, "unauthenticated", "Authentication required");
    // Only this route sets this; the client trusts it (upstream response
    // headers are an allowlist and never include it).
    res.headers.set(LOGIN_REQUIRED_HEADER, "1");
    return res;
  }

  // Layer 1: reject explicitly cross-site browser calls. Sec-Fetch-Site is set
  // by all modern browsers; absent header (server-to-server, older clients)
  // falls through to the token check below.
  if (request.headers.get("sec-fetch-site") === "cross-site") {
    return jsonError("Cross-site proxy requests are not allowed", 403);
  }

  // Layer 2: deployer-opt-in shared token. When PROXY_AUTH_TOKEN is set the
  // proxy is locked down; clients must inject X-Proxy-Auth with the matching
  // value (e.g. via a trusted reverse proxy or Astro middleware).
  const expectedToken = process.env.PROXY_AUTH_TOKEN;
  if (expectedToken) {
    const provided = request.headers.get("x-proxy-auth") ?? "";
    if (!provided || !tokensMatch(provided, expectedToken)) {
      return jsonError("Unauthorized", 401);
    }
  }

  const targetUrl = request.headers.get("X-Proxy-Target");
  if (!targetUrl) return jsonError("Missing X-Proxy-Target header", 400);

  let parsed: URL;
  try {
    parsed = new URL(targetUrl);
  } catch {
    return jsonError("Invalid target URL", 400);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return jsonError("Target URL must use http or https", 403);
  }

  // The target must belong to a catalog an operator registered (#265), or be
  // the one built-in allowance. X-Proxy-Endpoint, which older clients still
  // send, is not read: it was caller-set, so it proved nothing.
  let allowed: boolean;
  try {
    allowed = await isProxyTargetAllowed(parsed, request.method);
  } catch {
    return jsonError("Could not check the proxy catalog list", 500);
  }
  if (!allowed) {
    return notRegistered(
      "This catalog is not allowed for the server proxy. An operator must register it.",
    );
  }

  const headers: Record<string, string> = {};
  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers[name] = value;
  }

  const hasBody = !["GET", "HEAD"].includes(request.method);
  let body: ArrayBuffer | undefined;
  if (hasBody) {
    const declared = request.headers.get("content-length");
    if (declared && Number(declared) > DEFAULT_MAX_BYTES) {
      return jsonError(
        `Request body exceeds ${DEFAULT_MAX_BYTES} bytes`,
        413,
      );
    }
    body = await request.arrayBuffer();
    if (body.byteLength > DEFAULT_MAX_BYTES) {
      return jsonError(
        `Request body exceeds ${DEFAULT_MAX_BYTES} bytes`,
        413,
      );
    }
  }

  // Forward the parsed, normalized URL (dot segments resolved, host
  // lowercased), never the raw header: what was checked is what is fetched.
  return forwardUpstream(
    parsed.href,
    { method: request.method, headers, body },
    FORWARDED_RESPONSE_HEADERS,
    // Every redirect hop must stay inside the registered set too, or one
    // registered catalog with an open redirect would reopen the relay.
    isProxyTargetAllowed,
  );
};
