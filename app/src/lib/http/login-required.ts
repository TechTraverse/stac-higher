/** Set only by `/api/proxy` on its own login-required 401; the browser client
 * trusts it to tell that apart from an upstream catalog's 401. */
export const LOGIN_REQUIRED_HEADER = "X-Proxy-Login-Required";
