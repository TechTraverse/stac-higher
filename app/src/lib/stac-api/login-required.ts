import { StacApiError } from "./types";

export const PROXY_SIGN_IN_MESSAGE = "Sign in to browse external catalogs";
export const STACINDEX_SIGN_IN_MESSAGE =
  "Sign in to import catalogs from STAC Index";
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

/** Hint line for an error state, only when the error is a login-required one. */
export function loginHint(err: unknown): string | undefined {
  return isLoginRequiredError(err) ? PROXY_DIRECT_HINT : undefined;
}

/** TanStack Query default retry: one retry, none for a login-required error. */
export function retryUnlessLoginRequired(failureCount: number, err: unknown): boolean {
  return !isLoginRequiredError(err) && failureCount < 1;
}
