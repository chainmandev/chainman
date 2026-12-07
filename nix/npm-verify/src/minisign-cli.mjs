import { readFileSync } from "node:fs";
import { verifyApproval } from "./minisign.mjs";

try {
  const args = process.argv.slice(2);
  if (args.length !== 3) throw new Error("Expected public key, manifest and signature paths");
  console.log(verifyApproval(...args.map((path) => readFileSync(path))));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
