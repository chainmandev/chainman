import { execFile, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtemp, readdir, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

const exec = promisify(execFile);
const maxTree = 32 * 1024 * 1024;
const maxPack = 512 * 1024 * 1024;
const maxBlobs = 1024 * 1024 * 1024;
const approvalName = Buffer.from("release-approval.json");
const signatureName = Buffer.from("release-approval.json.minisig2");
const publicKeyName = Buffer.from("release-signing.pub");
const separator = Buffer.from([0]);

function gitOptions(cwd, signal) {
  const env = Object.fromEntries(Object.entries(process.env).filter(([name]) =>
    !/^GIT_/i.test(name) && !/^SSH_ASKPASS$/i.test(name)));
  Object.assign(env, { GIT_CONFIG_NOSYSTEM: "1", GIT_CONFIG_GLOBAL: process.platform === "win32" ? "NUL" : "/dev/null",
    GIT_TERMINAL_PROMPT: "0", GIT_NO_REPLACE_OBJECTS: "1" });
  return { cwd, env, signal, windowsHide: true };
}

async function git(options, args, maxBuffer = maxTree) {
  try {
    return (await exec("git", args, { ...options, maxBuffer, encoding: "buffer" })).stdout;
  } catch (error) {
    if (error.code === "ENOENT") throw new Error("Install Git to verify the attested source revision", { cause: error });
    throw new Error(`Git ${args[0]} failed while checking the attested source`, { cause: error });
  }
}

async function diskBytes(directory) {
  let size = 0;
  const entries = await readdir(directory, { withFileTypes: true });
  for (const entry of entries) {
    const path = join(directory, entry.name);
    try {
      size += entry.isDirectory() ? await diskBytes(path) : (await stat(path)).size;
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
  }
  return size;
}

async function fetchRevision(options, url, revision, controller) {
  let limitError;
  let checking = false;
  const monitor = setInterval(async () => {
    if (checking) return;
    checking = true;
    try {
      if (await diskBytes(join(options.cwd, "objects")) > maxPack) {
        throw new Error("Source Git pack exceeds verification size limit");
      }
    } catch (error) {
      limitError = error;
      controller.abort(error);
    } finally {
      checking = false;
    }
  }, 250);
  try {
    await git(options, ["fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance", "--", url, revision]);
    if (await diskBytes(join(options.cwd, "objects")) > maxPack) throw new Error("Source Git pack exceeds verification size limit");
  } catch (error) {
    throw limitError ?? error;
  } finally {
    clearInterval(monitor);
  }
}

function treeRows(tree) {
  const rows = [];
  for (let start = 0; start < tree.length;) {
    const end = tree.indexOf(0, start);
    const tab = tree.indexOf(9, start);
    if (end === -1 || tab === -1 || tab >= end) throw new Error("Invalid Git tree record");
    const header = /^(100644|100755|120000) blob ([a-f0-9]{40})$/.exec(tree.subarray(start, tab).toString("ascii"));
    if (!header) throw new Error("Unsupported object in the attested Git tree");
    rows.push({ mode: header[1], oid: header[2], path: tree.subarray(tab + 1, end) });
    if (rows.length > 100_000) throw new Error("Source exceeds Git path limit");
    start = end + 1;
  }
  return rows.sort((left, right) => Buffer.compare(left.path, right.path));
}

async function readBlobs(options, rows) {
  const child = spawn("git", ["cat-file", "--batch"], { ...options, stdio: ["pipe", "pipe", "ignore"] });
  const completed = new Promise((resolve) => {
    child.on("error", () => resolve(false));
    child.on("close", (code) => resolve(code === 0));
  });
  child.stdin.on("error", () => {});
  const stream = child.stdout[Symbol.asyncIterator]();
  let pending = Buffer.alloc(0);
  async function more() {
    const next = await stream.next();
    if (next.done) throw new Error("Truncated source Git object stream");
    pending = pending.length ? Buffer.concat([pending, next.value]) : next.value;
  }

  const digest = createHash("sha512").update("chainman.release-source.v1\0");
  let total = 0;
  let publicKey;
  let signature;
  let approval;
  try {
    for (const { mode, oid, path } of rows) {
      const isApproval = path.equals(approvalName);
      const isPublicKey = path.equals(publicKeyName);
      const isSignature = path.equals(signatureName);
      const capture = isApproval || isPublicKey || isSignature;
      const limit = isApproval ? 16 * 1024 * 1024 : isSignature ? 16 * 1024 : 4096;
      if (capture && mode === "120000") throw new Error("Release approval, signature and public key must be regular Git files");
      child.stdin.write(`${oid}\n`);
      while (pending.indexOf(10) === -1) {
        if (pending.length > 100) throw new Error("Invalid source Git object header");
        await more();
      }
      const newline = pending.indexOf(10);
      const match = /^([a-f0-9]{40}) blob (\d+)$/.exec(pending.subarray(0, newline).toString("ascii"));
      pending = pending.subarray(newline + 1);
      if (match?.[1] !== oid) throw new Error("Unexpected source Git object");
      let remaining = Number(match[2]);
      total += remaining;
      if (!Number.isSafeInteger(total) || total > maxBlobs ||
          (capture && remaining > limit)) {
        throw new Error("Source Git blob exceeds verification size limit");
      }
      const hash = createHash("sha512");
      const chunks = [];
      while (remaining) {
        if (!pending.length) await more();
        const size = Math.min(pending.length, remaining);
        const chunk = pending.subarray(0, size);
        hash.update(chunk);
        if (capture) chunks.push(chunk);
        pending = pending.subarray(size);
        remaining -= size;
      }
      if (!pending.length) await more();
      if (pending[0] !== 10) throw new Error("Invalid source Git object boundary");
      pending = pending.subarray(1);
      if (!isApproval && !isSignature) digest.update(path).update(separator).update(mode).update(separator).update(hash.digest());
      if (isApproval) approval = Buffer.concat(chunks);
      if (isSignature) signature = Buffer.concat(chunks);
      if (isPublicKey) publicKey = Buffer.concat(chunks);
    }
    child.stdin.end();
    if (!await completed) throw new Error("Could not read attested source Git blobs");
    return { sourceSha512: digest.digest("hex"), publicKey, approval, signature };
  } finally {
    child.kill();
    await completed;
  }
}

export async function readSourceTree(directory, revision, signal = AbortSignal.timeout(180_000)) {
  if (!/^[a-f0-9]{40}$/.test(revision)) throw new Error("Expected a full Git revision");
  const options = gitOptions(directory, signal);
  const source = await readBlobs(options, treeRows(await git(options, ["ls-tree", "-rz", revision])));
  if (!source.publicKey || !source.approval || !source.signature) throw new Error("Source revision is missing the publisher approval, signature or public key");
  return source;
}

export async function fetchSource({ repository, revision }) {
  if (!/^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]+$/.test(repository) ||
      /\/(?:\.|\.\.)$/.test(repository) || !/^[a-f0-9]{40}$/.test(revision)) {
    throw new Error("Invalid GitHub source revision");
  }
  const directory = await mkdtemp(join(tmpdir(), "chainman-source-"));
  const controller = new AbortController();
  const signal = AbortSignal.any([AbortSignal.timeout(180_000), controller.signal]);
  const options = gitOptions(directory, signal);
  try {
    await git(options, ["init", "--bare", "--object-format=sha1", "--template=", "--quiet"]);
    await git(options, ["config", "protocol.allow", "never"]);
    await git(options, ["config", "protocol.https.allow", "always"]);
    await git(options, ["config", "http.followRedirects", "false"]);
    await git(options, ["config", "fetch.fsckObjects", "true"]);
    await fetchRevision(options, `https://github.com/${repository}.git`, revision, controller);
    const head = await git(options, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"], 1024);
    if (head.toString("ascii").trim() !== revision) throw new Error("Git returned a different source revision");
    return await readSourceTree(directory, revision, signal);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
}
