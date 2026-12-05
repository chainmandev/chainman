import { readFileSync } from "node:fs";
import { openpgp } from "./openpgp.mjs";

try {
  const request = JSON.parse(readFileSync(0, "utf8"));
  const certificate = Buffer.from(request.certificate, "base64");
  const approval = request.approval === undefined ? undefined : Buffer.from(request.approval, "base64");
  console.log(JSON.stringify(openpgp(process.argv[2], certificate, approval)));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
