import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { chmodSync, lstatSync, mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";
import { create, extract } from "tar";
import { openpgp } from "../src/openpgp.mjs";
import { exactPackage, registryEvidence, verifyPayload } from "../src/verify.mjs";
import { fetchSource, readSourceTree } from "../src/source.mjs";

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

test("registry evidence requires signed distribution records", async () => {
  await assert.rejects(registryEvidence(spec, {
    async read() { return JSON.stringify({ ...selected, dist: {} }); },
    async getKeys() { assert.fail("No key lookup should run"); },
  }), /Missing npm SHA-512 integrity, registry signature or attestations/);
});

test("authenticates public npm registry and Sigstore evidence", {
  skip: !process.env.CHAINMAN_TEST_PUBLIC_NPM, timeout: 120_000,
}, async () => {
  const evidence = await registryEvidence("sigstore@5.0.1");
  assert.equal(evidence.digest, sha512(evidence.bytes));
  assert.ok(evidence.releaseTime > 0);
});

test("shallow fetch resolves the exact public revision and requires a committed approval", {
  skip: !process.env.CHAINMAN_TEST_PUBLIC_NPM, timeout: 120_000,
}, async () => {
  await assert.rejects(fetchSource({
    repository: "chainmandev/chainman", revision: "f5c1bb436ae8c1fe6d6bb711a46b072e836aaba0",
  }), /missing the publisher approval or certificate/);
});

test("historical approvals survive later certificate expiry", { skip: !process.env.CHAINMAN_TEST_SQ }, (t) => {
  const root = mkdtempSync(join(tmpdir(), "chainman-expired-approval-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const sq = (time, ...args) => execFileSync(process.env.CHAINMAN_TEST_SQ, [
    "--home", "none", "--time", time, ...args,
  ], { cwd: root });
  const created = "2025-01-01T00:00:00Z";
  const signed = "2025-01-02T00:00:00Z";
  sq(created, "key", "generate", "--shared-key", "--no-userids", "--without-password",
    "--cannot-encrypt", "--cannot-authenticate", "--profile", "rfc9580", "--cipher-suite", "cv25519",
    "--expiration", "2025-01-03T00:00:00Z", "--output", "fixture.pgp", "--rev-cert", "fixture.rev");
  const cert = sq(signed, "keyring", "filter", "--experimental", "--to-cert", "fixture.pgp");
  writeFileSync(join(root, "statement"), "approved\n");
  const approval = sq(signed, "sign", "--signer-file", "fixture.pgp", "--message", "statement");
  assert.throws(() => openpgp("verify", cert, approval), /expired/i);
  const time = Date.parse(signed) / 1000;
  assert.equal(openpgp("verify", cert, approval, time + 1).message, "approved\n");
  assert.throws(() => openpgp("verify", cert, approval, time - 1), /time|postdates|bad signature/i);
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
    const repository = join(root, "repository");
    mkdirSync(repository);
    const git = (...args) => execFileSync("git", args, { cwd: repository, encoding: "utf8" }).trim();
    git("init", "--quiet", "--object-format=sha1", "--template=");
    git("config", "user.name", "Release test");
    git("config", "user.email", "release@example.invalid");
    git("config", "commit.gpgSign", "false");
    git("config", "core.filemode", "true");
    writeFileSync(join(repository, "release-signing.asc"), cert);
    writeFileSync(join(repository, "release-approval.pgp"), "placeholder");
    writeFileSync(join(repository, "source.txt"), "release source\n");
    git("add", ".");
    git("commit", "--quiet", "-m", "Candidate source");
    const candidate = await readSourceTree(repository, git("rev-parse", "HEAD"));
    const expectedTree = createHash("sha512").update("chainman.release-source.v1\0")
      .update("release-signing.asc\0" + "100644\0").update(Buffer.from(sha512(cert), "hex"))
      .update("source.txt\0" + "100644\0").update(Buffer.from(sha512("release source\n"), "hex")).digest("hex");
    assert.equal(candidate.sourceSha512, expectedTree);
    const statement = JSON.stringify({
      version: 1, repository: "example/fixture", sourceSha512: candidate.sourceSha512,
      packages: [{ subject: selected.subject, files }],
    });
    writeFileSync(join(root, "statement.json"), statement);
    const approval = sq("sign", "--signer-file", key, "--message", "statement.json");
    writeFileSync(join(repository, "release-approval.pgp"), approval);
    git("add", "release-approval.pgp");
    git("commit", "--quiet", "-m", "Release approval");
    const revision = git("rev-parse", "HEAD");
    const releaseTime = Math.floor(Date.now() / 1000);
    execFileSync("npm", [
      "pack", "--offline", "--ignore-scripts", "--pack-destination", root,
    ], { cwd: payload, env: { ...process.env, npm_config_cache: join(root, "npm-cache") } });
    const bytes = readFileSync(join(root, basename(tarball)));
    assert.deepEqual(bytes, readFileSync(tarball));
    const signer = openpgp("verify", cert, approval);
    assert.equal(signer.message, statement);
    await extract({ file: tarball, cwd: root, strict: true });
    execFileSync("npm", ["ci", "--ignore-scripts", "--no-audit", "--no-fund"], { cwd: join(root, "package") });
    const { verify } = await import(pathToFileURL(join(root, "package/src/verify.mjs")));
    const seams = {
      async getEvidence() {
        return { bytes, digest: sha512(bytes), releaseTime };
      },
      identifySource() {
        return { repository: "example/fixture", revision };
      },
      getSource(source) {
        return readSourceTree(repository, source.revision);
      },
    };
    const result = await verify(spec, undefined, seams);
    assert.equal(result.digest, sha512(bytes));
    assert.equal(result.signingFingerprint, signer.signingFingerprint);
    assert.equal(result.pinned, false);
    assert.equal((await verify(result.spec, signer.primaryFingerprint, seams)).pinned, true);
    await assert.rejects(verify(result.spec, "0".repeat(64), seams), /fingerprint/);
    git("update-index", "--chmod=+x", "source.txt");
    git("commit", "--quiet", "-m", "Change source mode without changing the tarball");
    await assert.rejects(verify(result.spec, undefined, {
      ...seams, getSource: () => readSourceTree(repository, git("rev-parse", "HEAD")),
    }), /does not match the attested source tree/);
  });
}
