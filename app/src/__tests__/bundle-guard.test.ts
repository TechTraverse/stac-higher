import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { checkBundle, staticImports } from "../../scripts/bundle-guard.mjs";

let dir: string;
const put = (name: string, src: string) => writeFileSync(join(dir, name), src);
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "bundle-guard-"));
  put("maplibre-gl.lib.js", "var maplibregl={};export{maplibregl as t};");
  put("maplibre-gl-worker-x.js", "self.onmessage=()=>{};");
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

describe("bundle guard", () => {
  it("passes when the map library is only a lazy chunk", () => {
    put("AppShell.a.js", 'import{r as e}from"./react.b.js";const m=()=>import("./maplibre-gl.lib.js");export{m}');
    put("react.b.js", "export const r=1;");
    const r = checkBundle(dir);
    expect(r.errors).toEqual([]);
    expect(r.sizes.map(([f]) => f).sort()).toEqual(["AppShell.a.js", "react.b.js"]);
  });

  it("fails when the shell statically imports a vendor chunk containing the library", () => {
    put("AppShell.a.js", 'import"./vendor.c.js";export{}');
    put("vendor.c.js", "var maplibregl={};export{maplibregl}");
    const r = checkBundle(dir);
    expect(r.errors.join("\n")).toMatch(/vendor\.c\.js is in the every-page closure and contains the map library/);
  });

  it("fails when the library sits in the shell itself", () => {
    put("AppShell.a.js", "var maplibregl={};");
    expect(checkBundle(dir).errors.join("\n")).toMatch(/AppShell\.a\.js is in the every-page closure/);
  });

  it("fails when the closure is over budget", () => {
    put("AppShell.a.js", 'import"./big.d.js";');
    put("big.d.js", "x".repeat(2000));
    expect(checkBundle(dir, { budget: 1000 }).errors.join("\n")).toMatch(/over the 1000 budget/);
  });

  it("fails when the worker or the lazy library chunk is missing", () => {
    rmSync(join(dir, "maplibre-gl-worker-x.js"));
    put("AppShell.a.js", "export{}");
    expect(checkBundle(dir).errors.join("\n")).toMatch(/worker/);
  });

  it("parses static specifiers and ignores dynamic import()", () => {
    expect(staticImports('import{a}from"./a.js";import "./b.js";export*from"./c.js";import("./d.js")')).toEqual([
      "a.js",
      "b.js",
      "c.js",
    ]);
  });
});
