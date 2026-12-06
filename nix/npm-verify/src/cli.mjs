#!/usr/bin/env node
import { verify } from "./verify.mjs";

try {
  const [spec, ...args] = process.argv.slice(2);
  if (spec === "--help" && args.length === 0) {
    console.log("Usage: chainman-verify PACKAGE@VERSION [--signer FINGERPRINT]");
  } else {
    if (!spec || (args.length && (args.length !== 2 || args[0] !== "--signer"))) {
      throw new Error("Usage: chainman-verify PACKAGE@VERSION [--signer FINGERPRINT]");
    }
    const result = await verify(spec, args[1]);
    console.log(`Verified registry tarball for ${result.spec} (SHA-512 ${result.digest})`);
    console.log("npm registry signatures, npm publish attestation and GitHub provenance valid.");
    console.log(`Source ${result.source.repository}@${result.source.revision} · ${result.source.workflow}`);
    console.log(`Publisher signature valid. Certificate ${result.primaryFingerprint}`);
    console.log(`Signing key ${result.signingFingerprint} (${result.algorithm})`);
    if (result.pinned) console.log("Publisher fingerprint matches the supplied pin.");
  }
} catch (error) {
  console.error(`chainman-verify: ${error.message}`);
  process.exitCode = 1;
}
