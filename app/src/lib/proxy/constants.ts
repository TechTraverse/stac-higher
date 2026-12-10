/**
 * The one catalog list the server proxy may fetch without a registration: the
 * STAC Index list the import dialog reads. Exact URL, GET only (#265). Lives
 * in its own client-safe module so the dialog and the route import one value.
 */
export const STACINDEX_CATALOGS_URL = "https://stacindex.org/api/catalogs";

/** `code` of the proxy's 403 for a target that is not a registered catalog. */
export const PROXY_TARGET_NOT_REGISTERED = "proxy_target_not_registered";
