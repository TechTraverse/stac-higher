import { z } from "zod";
import { datetimeLocalToRfc3339 } from "@/lib/datetime-local";

export const stacLinkSchema = z.object({
  href: z.string().url("Must be a valid URL"),
  rel: z.string().min(1, "Relation type is required"),
  type: z.string().optional(),
  title: z.string().optional(),
});

export const stacAssetSchema = z.object({
  href: z.string().min(1, "Asset URL is required"),
  type: z.string().optional(),
  title: z.string().optional(),
  description: z.string().optional(),
  roles: z.array(z.string()).optional(),
});

export const stacProviderSchema = z.object({
  name: z.string().min(1, "Provider name is required"),
  description: z.string().optional(),
  roles: z
    .array(z.enum(["licensor", "producer", "processor", "host"]))
    .optional(),
  url: z.string().url("Must be a valid URL").optional().or(z.literal("")),
});

const bboxSchema = z
  .array(z.number())
  .length(4, "Bbox must have 4 values: [minLng, minLat, maxLng, maxLat]");

/** A datetime-local value (UTC), or empty for an open end. */
const temporalInputSchema = z
  .string()
  .optional()
  .refine((v) => !v || datetimeLocalToRfc3339(v) !== null, {
    message: "Enter a valid date and time (UTC)",
  });

export const collectionFormSchema = z.object({
  id: z
    .string()
    .min(1, "ID is required")
    .regex(
      /^[a-zA-Z0-9_-]+$/,
      "ID must contain only letters, numbers, hyphens, and underscores",
    ),
  title: z.string().optional(),
  description: z.string().min(1, "Description is required"),
  license: z.string().min(1, "License is required"),
  spatial_bbox: bboxSchema,
  temporal_start: temporalInputSchema,
  temporal_end: temporalInputSchema,
  keywords: z.array(z.string()).optional(),
  providers: z.array(stacProviderSchema).optional(),
  assets: z
    .array(
      z.object({
        key: z.string().min(1, "Asset key is required"),
        asset: stacAssetSchema,
      }),
    )
    .optional(),
  links: z.array(stacLinkSchema).optional(),
  stac_extensions: z.array(z.string()).optional(),
  extension_properties: z.record(z.string(), z.any()).optional(),
}).superRefine((data, ctx) => {
  const start = datetimeLocalToRfc3339(data.temporal_start);
  const end = datetimeLocalToRfc3339(data.temporal_end);
  if (start && end && Date.parse(start) > Date.parse(end)) {
    ctx.addIssue({
      code: "custom",
      path: ["temporal_end"],
      message: "End date must not be before the start date",
    });
  }
});

export type CollectionFormData = z.infer<typeof collectionFormSchema>;

export const geojsonGeometrySchema = z.any().refine(
  (val): val is GeoJSON.Geometry =>
    val === null ||
    val === undefined ||
    (typeof val === "object" &&
      val !== null &&
      "type" in val &&
      "coordinates" in val),
  { message: "Must be a valid GeoJSON geometry" },
) as z.ZodType<GeoJSON.Geometry>;

export const itemFormSchema = z.object({
  id: z.string().min(1, "ID is required"),
  // A `datetime-local` value: minutes, optional seconds and fraction.
  datetime: z
    .string()
    .min(1, "Datetime is required")
    .regex(
      /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?$/,
      "Enter a valid date and time",
    )
    .refine((v) => datetimeLocalToRfc3339(v) !== null, {
      message: "Enter a valid date and time (UTC)",
    }),
  geometry: z.any().nullable() as z.ZodType<GeoJSON.Geometry | null>,
  properties: z.array(
    z.object({
      key: z.string().min(1),
      value: z.string(),
    }),
  ).optional(),
  assets: z
    .array(
      z.object({
        key: z.string().min(1, "Asset key is required"),
        asset: stacAssetSchema,
      }),
    )
    .optional(),
  stac_extensions: z.array(z.string()).optional(),
  extension_properties: z.record(z.string(), z.any()).optional(),
});

export type ItemFormData = z.infer<typeof itemFormSchema>;
