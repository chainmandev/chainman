import { closeSync, mkdtempSync, openSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { WASI } from "node:wasi";

let module;

export function openpgp(operation, certificate, approval, referenceTime) {
  const input = {
    certificate: certificate.toString("base64"),
    ...(approval === undefined ? {} : { approval: approval.toString("base64") }),
    ...(referenceTime === undefined ? {} : { referenceTime }),
  };
  const directory = mkdtempSync(join(tmpdir(), "chainman-openpgp-"));
  const descriptors = [];
  const open = (name, mode) => {
    const descriptor = openSync(join(directory, name), mode, 0o600);
    descriptors.push(descriptor);
    return descriptor;
  };
  try {
    writeFileSync(join(directory, "input"), JSON.stringify(input), { mode: 0o600 });
    const wasi = new WASI({
      version: "preview1",
      args: ["chainman-verify-openpgp", operation],
      stdin: open("input", "r"),
      stdout: open("output", "w"),
      stderr: open("error", "w"),
      returnOnExit: true,
    });
    module ??= new WebAssembly.Module(readFileSync(new URL("../openpgp.wasm", import.meta.url)));
    const instance = new WebAssembly.Instance(module, wasi.getImportObject());
    if (wasi.start(instance) !== 0) {
      throw new Error(readFileSync(join(directory, "error"), "utf8").trim() || "OpenPGP verification failed");
    }
    return JSON.parse(readFileSync(join(directory, "output"), "utf8"));
  } finally {
    for (const descriptor of descriptors) closeSync(descriptor);
    rmSync(directory, { recursive: true, force: true });
  }
}
