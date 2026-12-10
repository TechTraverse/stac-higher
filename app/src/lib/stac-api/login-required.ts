import { StacApiError } from "./types";

export const PROXY_SIGN_IN_MESSAGE = "Sign in to browse external catalogs";
export const STACINDEX_SIGN_IN_MESSAGE =
  "Sign in to import catalogs from STAC Index";
export const PROXY_NOT_REGISTERED_MESSAGE =
  "This catalog is not allowed for the server proxy. Ask an operator to allow it, or turn off \"Proxy through server\" if the catalog allows direct browser access.";
export const PROXY_DIRECT_HINT =
  'A catalog that allows direct browser access can be used without signing in: turn off "Proxy through server" in its settings.';

/** A StacApiError (401) carrying `loginRequired: true`, for when `/api/proxy`
 * answered with its own login-required 401. A factory rather than a subclass
 * so this module has no load-time dependency on the (mockable) shared package. */
export type LoginRequiredError = StacApiError & { loginRequired: true };

export function createLoginRequiredError(
  message: string = PROXY_SIGN_IN_MESSAGE,
): LoginRequiredError {
  return Object.assign(new StacApiError(message, 401), {
    loginRequired: true as const,
  });
}

export function isLoginRequiredError(err: unknown): err is LoginRequiredError {
  return err instanceof Error && (err as { loginRequired?: unknown }).loginRequired === true;
}

/** A StacApiError (403) carrying `proxyNotRegistered: true`: `/api/proxy`
 * refused the target because no operator registered that catalog (#265). */
export type ProxyNotRegisteredError = StacApiError & {
  proxyNotRegistered: true;
};

export function createProxyNotRegisteredError(): ProxyNotRegisteredError {
  return Object.assign(new StacApiError(PROXY_NOT_REGISTERED_MESSAGE, 403), {
    proxyNotRegistered: true as const,
  });
}

export function isProxyNotRegisteredError(
  err: unknown,
): err is ProxyNotRegisteredError {
  return (
    err instanceof Error &&
    (err as { proxyNotRegistered?: unknown }).proxyNotRegistered === true
  );
}

/** Hint line for an error state, only when the error is a login-required one. */
export function loginHint(err: unknown): string | undefined {
  return isLoginRequiredError(err) ? PROXY_DIRECT_HINT : undefined;
}

/** TanStack Query default retry: one retry, none for a login-required or
 * not-registered proxy refusal (asking again cannot change the answer). */
export function retryUnlessLoginRequired(failureCount: number, err: unknown): boolean {
  return (
    !isLoginRequiredError(err) &&
    !isProxyNotRegisteredError(err) &&
    failureCount < 1
  );
}
