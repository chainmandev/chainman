import { createHash, createPublicKey, verify } from "node:crypto";

const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const context = Buffer.from("minisign");
export const algorithm = "SLH-DSA-SHA2-128s";

function lines(bytes, count) {
  const values = decoder.decode(bytes).replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n");
  if (values.length !== count || !values[0].startsWith("untrusted comment: ") ||
      values.some((value) => /[\x00-\x1f\x7f]/.test(value))) {
    throw new Error("Invalid Minisign 2 file");
  }
  return values;
}

function record(value, size) {
  const data = Buffer.from(value, "base64");
  if (data.length !== size || data.toString("base64") !== value ||
      data[0] !== 0x53 || data[1] !== 0x4c) {
    throw new Error("Expected a Minisign 2 SLH-DSA record");
  }
  return data;
}

export function verifyApproval(publicKey, message, signature) {
  const [, keyLine] = lines(publicKey, 2);
  const [, signatureLine, comment] = lines(signature, 3);
  const keyRecord = record(keyLine, 42);
  const signatureRecord = record(signatureLine, 7866);
  const prefix = "trusted comment: ";
  if (!comment.startsWith(prefix) || !keyRecord.subarray(0, 10).equals(signatureRecord.subarray(0, 10))) {
    throw new Error("Minisign 2 signature does not match the publisher key");
  }
  const rawKey = keyRecord.subarray(10);
  const key = createPublicKey({ key: rawKey, format: "raw-public", asymmetricKeyType: "slh-dsa-sha2-128s" });
  const data = Buffer.concat([createHash("sha256").update(message).digest(), Buffer.from(comment.slice(prefix.length))]);
  if (!verify(null, data, { key, context }, signatureRecord.subarray(10))) {
    throw new Error("Invalid Minisign 2 publisher signature");
  }
  return createHash("sha256").update(rawKey).digest("hex").toUpperCase();
}
