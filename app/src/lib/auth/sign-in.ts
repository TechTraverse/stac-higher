/** Start the app's sign-in flow and come back to the current page. The login
 * route validates `returnTo` (same-origin paths only; see sanitizeReturnTo). */
export function startSignIn(): void {
  const returnTo = window.location.pathname + window.location.search;
  window.location.href = `/api/auth/login?returnTo=${encodeURIComponent(returnTo)}`;
}
