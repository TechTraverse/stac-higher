// @vitest-environment node
// #239: the local stack's exposure and log growth, pinned from the YAML itself
// (no docker needed). Every published port is loopback-only in the default file,
// every service caps its log, the LAN overlay is the only way to bind wider, and
// the runtime images sit behind an opt-in profile.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { parse } from "yaml";

const REPO = join(__dirname, "../../../..");
const load = (rel: string) =>
  // `!override` is a Compose-only tag; it is not data this test needs.
  parse(readFileSync(join(REPO, rel), "utf8").replace(/!override/g, ""));

type Svc = { ports?: string[]; logging?: any; profiles?: string[]; build?: any };
const base = load("docker-compose.yml") as { services: Record<string, Svc> };
const testServers = load("infra/compose.test-servers.yml") as { services: Record<string, Svc> };
const lan = load("docker-compose.lan.yml") as { services: Record<string, Svc> };

const published = (files: Record<string, Svc>[]) =>
  files.flatMap((f) => Object.entries(f).flatMap(([name, s]) => (s.ports ?? []).map((p) => [name, String(p)])));

describe("compose exposure (#239)", () => {
  it("publishes every port on 127.0.0.1 in the default file and the test-servers overlay", () => {
    const all = published([base.services, testServers.services]);
    expect(all.length).toBeGreaterThan(0);
    for (const [name, port] of all) expect(port, name).toMatch(/^127\.0\.0\.1:\d/);
  });

  it("keeps the LAN overlay in step with the base file's published services", () => {
    const withPorts = (f: Record<string, Svc>) =>
      Object.entries(f)
        .filter(([, s]) => s.ports?.length)
        .map(([n]) => n)
        .sort();
    expect(withPorts(lan.services)).toEqual(withPorts(base.services));
    for (const [name, s] of Object.entries(lan.services)) {
      const loopback = base.services[name].ports!.map((p) => String(p).replace(/^127\.0\.0\.1:/, ""));
      expect(s.ports!.map(String), name).toEqual(loopback);
    }
  });
});

describe("compose log caps (#239)", () => {
  it("caps the log of every service, one-shot init jobs included", () => {
    for (const [file, services] of [
      ["docker-compose.yml", base.services],
      ["infra/compose.test-servers.yml", testServers.services],
    ] as const) {
      for (const [name, s] of Object.entries(services)) {
        expect(s.logging?.driver, `${file} ${name}`).toBe("json-file");
        expect(s.logging?.options?.["max-size"], `${file} ${name}`).toMatch(/^\d+[kmg]$/);
        expect(Number(s.logging?.options?.["max-file"]), `${file} ${name}`).toBeGreaterThan(0);
      }
    }
  });
});

describe("runtime images (#239)", () => {
  it("builds the images that run user code only under the opt-in runtime-images profile", () => {
    const names = ["process-runtime", "process-runtime-stactools", "image-scanner"];
    for (const n of names) {
      expect(base.services[n].profiles, n).toEqual(["runtime-images"]);
      expect(base.services[n].build, n).toBeTruthy();
    }
  });
});
