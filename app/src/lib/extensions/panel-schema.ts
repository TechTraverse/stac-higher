import { getDefaultFormState } from "@rjsf/utils";
import validator from "@rjsf/validator-ajv8";
import type { PreparedExtensionSchema } from "./ref-resolve";

/** Query key under which an extension panel caches its prepared schema. */
export const extensionSchemaKey = (url: string) => ["extension-schema", url] as const;

/** What the form needs to know about a loaded extension schema. */
export interface PanelSchemaInfo {
  /** The property names the panel renders (the schema's own keys). */
  keys: string[];
  /** The values RJSF injects for an empty form (schema `default`s, blank arrays). */
  defaults: Record<string, unknown>;
}

export function panelSchemaInfo(prepared: PreparedExtensionSchema | undefined): PanelSchemaInfo | undefined {
  if (!prepared?.schema) return undefined;
  const props = (prepared.schema as { properties?: Record<string, unknown> }).properties ?? {};
  let defaults: Record<string, unknown> = {};
  try {
    defaults = (getDefaultFormState(validator, prepared.schema, {}) as Record<string, unknown>) ?? {};
  } catch {
    /* no defaults known: the blank check still applies */
  }
  return { keys: Object.keys(props), defaults };
}
