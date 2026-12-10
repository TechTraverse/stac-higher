# Issue #269: sign-in action beside the login-required messages

Tracking: #269

1. Extract UserMenu's `signIn()` into `app/src/lib/auth/sign-in.ts` (`startSignIn`):
   navigates to `/api/auth/login?returnTo=<current path+search>`. The route's
   `sanitizeReturnTo` already limits the return address to same-origin paths.
2. `ErrorState` (shared) gets an optional `action` slot (ReactNode) beside Try Again.
3. `SignInAction` (app) renders a "Sign in" button only for login-required errors
   (a 401 from /api/proxy only occurs for anonymous users in enforced mode, so
   signed-in and dev-bypass users never see it).
4. Pass it to ErrorState on the browse pages, search page and STAC Index dialog.
5. `toastSignInRequired(message)` uses sonner `action`; used by CatalogManager.
6. Tests first: SignInAction, startSignIn, ErrorState action, toast helper.
