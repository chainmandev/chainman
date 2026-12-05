import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { chmodSync, lstatSync, mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";
import { create, extract } from "tar";
import { openpgp } from "../src/openpgp.mjs";
import { exactPackage, verifyPayload } from "../src/verify.mjs";

const sha512 = (buffer) => createHash("sha512").update(buffer).digest("hex");
const distribution = JSON.parse(readFileSync(new URL("../package.json", import.meta.url)));
const spec = `${distribution.name}@${distribution.version}`;
const selected = exactPackage(spec);

test("accepts exact scoped versions and refuses other npm specifiers", () => {
  assert.equal(exactPackage("@example/widget@1.0.0").subject, "pkg:npm/%40example/widget@1.0.0");
  for (const spec of ["foo", "foo@latest", "foo@^1.0.0", "file:a@1.0.0"]) {
    assert.throws(() => exactPackage(spec), /exact npm package/);
  }
});

test("compares the complete signed archive inventory", async (t) => {
  const root = mkdtempSync(join(tmpdir(), "chainman-payload-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const pkg = join(root, "package");
  mkdirSync(pkg);
  writeFileSync(join(pkg, "package.json"), "{}");
  const inventory = [{ path: "package.json", sha512: sha512("{}"), executable: false }];
  const pack = async (members) => {
    const output = join(root, "test.tgz");
    await create({ cwd: root, gzip: true, file: output }, members);
    return readFileSync(output);
  };
  const bytes = await pack(["package/package.json"]);
  await verifyPayload(bytes, inventory);
  await assert.rejects(verifyPayload(bytes, [{ ...inventory[0], sha512: sha512("changed") }]), /differs/);
  await assert.rejects(verifyPayload(bytes, [...inventory, { ...inventory[0] }]), /duplicate/);
  writeFileSync(join(pkg, "extra"), "unexpected");
  await assert.rejects(verifyPayload(await pack(["package"]), inventory), /Unexpected archive file/);
  chmodSync(join(pkg, "package.json"), 0o755);
  await assert.rejects(verifyPayload(await pack(["package/package.json"]), inventory), /mode/);
});

for (const suite of ["cv25519", "mldsa65-ed25519"]) {
  test(`Sequoia ${suite} approval for the verifier's own exact tarball`, {
    skip: !process.env.CHAINMAN_TEST_SQ || !process.env.CHAINMAN_TEST_VERIFIER_TARBALL ||
      !process.env.CHAINMAN_TEST_VERIFIER_PAYLOAD,
  }, async (t) => {
    const root = mkdtempSync(join(tmpdir(), "chainman-self-verify-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const tarball = process.env.CHAINMAN_TEST_VERIFIER_TARBALL;
    const payload = process.env.CHAINMAN_TEST_VERIFIER_PAYLOAD;
    const files = readdirSync(payload, { recursive: true, withFileTypes: true })
      .filter((entry) => entry.isFile())
      .map((entry) => {
        const absolute = join(entry.parentPath, entry.name);
        return {
          path: absolute.slice(payload.length + 1),
          executable: Boolean(lstatSync(absolute).mode & 0o111),
          sha512: sha512(readFileSync(absolute)),
        };
      });
    const key = join(root, "fixture.pgp");
    const sq = (...args) => execFileSync(process.env.CHAINMAN_TEST_SQ, [
      "--home", "none", ...args,
    ], { cwd: root });
    sq("key", "generate", "--shared-key", "--no-userids", "--without-password",
      "--cannot-encrypt", "--cannot-authenticate", "--profile", "rfc9580",
      "--cipher-suite", suite, "--output", key, "--rev-cert", join(root, "fixture.rev"));
    const cert = sq("keyring", "filter", "--experimental", "--to-cert", key);
    const statement = JSON.stringify({
      version: 1, repository: "example/fixture", sourceSha512: sha512("source"),
      packages: [{ subject: selected.subject, files }],
    });
    writeFileSync(join(root, "statement.json"), statement);
    const approval = sq("sign", "--signer-file", key, "--message", "statement.json");
    execFileSync("npm", [
      "pack", "--offline", "--ignore-scripts", "--pack-destination", root,
    ], { cwd: payload, env: { ...process.env, npm_config_cache: join(root, "npm-cache") } });
    const bytes = readFileSync(join(root, basename(tarball)));
    assert.deepEqual(bytes, readFileSync(tarball));
    const signer = openpgp("verify", cert, approval);
    assert.equal(signer.message, statement);
    await extract({ file: tarball, cwd: root, strict: true });
    symlinkSync(new URL("../node_modules", import.meta.url), join(root, "package/node_modules"));
    const { verify } = await import(pathToFileURL(join(root, "package/src/verify.mjs")));
    const seams = {
      async getEvidence() {
        return { bytes, digest: sha512(bytes), manifest: selected };
      },
      provenanceIdentity() {
        return { repository: "example/fixture", revision: "a".repeat(40) };
      },
      async getApproval(_, path) {
        return path.endsWith(".pgp") ? approval : cert;
      },
    };
    const result = await verify(spec, undefined, seams);
    assert.equal(result.digest, sha512(bytes));
    assert.equal(result.signingFingerprint, signer.signingFingerprint);
    assert.equal(result.pinned, false);
    assert.equal((await verify(result.spec, signer.primaryFingerprint, seams)).pinned, true);
    await assert.rejects(verify(result.spec, "0".repeat(64), seams), /fingerprint/);
  });
}
