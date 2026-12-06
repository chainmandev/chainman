import { createHash, createPublicKey, verify as verifySignature } from "node:crypto";
import { ASN1Obj, RFC3161Timestamp, X509Certificate } from "@sigstore/core";
import { initTUF } from "@sigstore/tuf";
import { verify as verifyBundle } from "sigstore";
import { entries } from "tar";
import { openpgp } from "./openpgp.mjs";
import { fetchSource } from "./source.mjs";

const npmOrigin = "https://registry.npmjs.org";
const provenanceType = "https://slsa.dev/provenance/v1";
const publishType = "https://github.com/npm/attestation/tree/main/specs/publish/v0.1";
const builderType = "https://actions.github.io/buildtypes/workflow/v1";
const maxArchive = 256 * 1024 * 1024;
const maxExpanded = 1024 * 1024 * 1024;
const maxMetadata = 16 * 1024 * 1024;
const fullFingerprint = /^[a-fA-F0-9]{64}$/;

export function exactPackage(spec) {
  const match = /^(?<name>(?:@[a-z0-9][a-z0-9_.-]*\/)?[a-z0-9][a-z0-9_.-]*)@(?<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?)$/.exec(spec);
  if (!match) throw new Error("Expected an exact npm package name and version");
  return { ...match.groups, subject: `pkg:npm/${match.groups.name.replace("@", "%40")}@${match.groups.version}` };
}

async function download(url, origin, maximum) {
  const selected = new URL(url);
  if (selected.origin !== origin || selected.username || selected.password) {
    throw new Error("Download URL has an unexpected origin");
  }
  const response = await fetch(selected, { redirect: "error", signal: AbortSignal.timeout(60_000) });
  if (!response.ok || !response.body) throw new Error(`Download failed with HTTP ${response.status}`);
  let size = 0;
  const chunks = [];
  for await (const chunk of response.body) {
    size += chunk.length;
    if (size > maximum) throw new Error("Download exceeds verification size limit");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks, size);
}

function extension(certificate, number) {
  const wrapped = certificate.extension(`1.3.6.1.4.1.57264.1.${number}`);
  if (!wrapped) throw new Error("Missing GitHub provenance certificate extension");
  const encoded = ASN1Obj.parseBuffer(Buffer.from(wrapped.value));
  if (encoded.tag.number !== 12) throw new Error("Invalid GitHub provenance certificate extension");
  return encoded.value.toString("utf8");
}

function attestationStatement(bundle) {
  const envelope = bundle?.dsseEnvelope;
  if (envelope?.payloadType !== "application/vnd.in-toto+json") {
    throw new Error("Invalid attestation envelope");
  }
  return JSON.parse(Buffer.from(envelope.payload, "base64").toString("utf8"));
}

function verificationKey(bundle) {
  const material = bundle?.verificationMaterial;
  const fields = ["publicKey", "certificate", "x509CertificateChain"].filter((key) => Object.hasOwn(material ?? {}, key));
  if (fields.length !== 1 || bundle.messageSignature || bundle.dsseEnvelope?.signatures?.length !== 1) {
    throw new Error("Ambiguous attestation verification material");
  }
  return fields[0];
}

function verifiedTimestamp(bundle) {
  // Sigstore verifies inclusion promises and timestamp authority responses.
  // A log index or inclusion proof alone does not authenticate integratedTime.
  const material = bundle.verificationMaterial;
  const times = [
    ...(material.tlogEntries ?? []).filter((entry) => entry.inclusionPromise).map((entry) => Number(entry.integratedTime)),
    ...(material.timestampVerificationData?.rfc3161Timestamps ?? []).map(({ signedTimestamp }) =>
      Math.floor(RFC3161Timestamp.parse(Buffer.from(signedTimestamp, "base64")).signingTime.getTime() / 1000)),
  ];
  if (!times.length || times.some((time) => !Number.isSafeInteger(time) || time <= 0 || time > Date.now() / 1000)) {
    throw new Error("Attestation has no valid authenticated timestamp");
  }
  return Math.min(...times);
}

export function sourceIdentity(bundle, expectedSubject, digest) {
  const statement = attestationStatement(bundle);
  const subject = statement.subject?.[0];
  const predicate = statement.predicate;
  const definition = predicate?.buildDefinition;
  const workflow = definition?.externalParameters?.workflow;
  const github = definition?.internalParameters?.github;
  const dependency = definition?.resolvedDependencies?.[0];
  const revision = dependency?.digest?.gitCommit;
  const repository = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)$/.exec(workflow?.repository)?.[1];
  const signer = `${workflow?.repository}/${workflow?.path}@${workflow?.ref}`;
  const runUrl = predicate?.runDetails?.metadata?.invocationId;
  const run = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/actions\/runs\/[1-9][0-9]*\/attempts\/[1-9][0-9]*$/.exec(runUrl);
  if (
    statement._type !== "https://in-toto.io/Statement/v1" ||
    statement.predicateType !== provenanceType || statement.subject?.length !== 1 ||
    subject.name !== expectedSubject || subject.digest?.sha512 !== digest ||
    Object.keys(subject.digest).length !== 1 ||
    definition.buildType !== builderType || !repository ||
    !/^\.github\/workflows\/[A-Za-z0-9_.-]+\.ya?ml$/.test(workflow.path) ||
    !/^refs\/heads\/[A-Za-z0-9_./-]+$/.test(workflow.ref) ||
    !/^[a-f0-9]{40}$/.test(revision) || definition.resolvedDependencies.length !== 1 ||
    dependency.uri !== `git+${workflow.repository}@${workflow.ref}` ||
    !["push", "workflow_dispatch"].includes(github?.event_name) ||
    github.runner_environment !== "github-hosted" ||
    predicate.runDetails?.builder?.id !== signer || run?.[1] !== repository
  ) {
    throw new Error("Provenance does not match a direct GitHub workflow for this package");
  }
  const kind = verificationKey(bundle);
  const material = bundle.verificationMaterial;
  const rawCertificate = (kind === "certificate" ? material.certificate :
    material.x509CertificateChain?.certificates?.[0])?.rawBytes;
  if (!rawCertificate) throw new Error("Provenance is missing its verified signing certificate");
  const certificate = X509Certificate.parse(Buffer.from(rawCertificate, "base64"));
  for (const [oid, expected] of [
    [8, "https://token.actions.githubusercontent.com"], [9, signer], [10, revision],
    [11, "github-hosted"], [12, workflow.repository], [13, revision], [14, workflow.ref],
    [21, runUrl], [22, "public"],
  ]) {
    if (extension(certificate, oid) !== expected) {
      throw new Error("Provenance certificate does not match the GitHub workflow and source");
    }
  }
  return { repository, revision, workflow: workflow.path, ref: workflow.ref };
}

async function loadNpmKeys() {
  const tuf = await initTUF({ timeout: 30_000, retry: 1 });
  return JSON.parse(await tuf.getTarget("registry.npmjs.org/keys.json")).keys;
}

function authorizedKeys(keys, usage, keyId) {
  if (typeof keyId !== "string" || !keyId) throw new Error("Missing npm signing key ID");
  const matching = keys.filter((key) => key.keyId === keyId && key.keyUsage === usage);
  if (matching.length !== 1) throw new Error(`Expected one authorized npm key for ${usage}`);
  const { publicKey } = matching[0];
  if (publicKey.keyDetails !== "PKIX_ECDSA_P256_SHA_256") throw new Error("Unexpected npm signing key type");
  const key = createPublicKey({ key: Buffer.from(publicKey.rawBytes, "base64"), format: "der", type: "spki" });
  if (key.asymmetricKeyType !== "ec" || key.asymmetricKeyDetails?.namedCurve !== "prime256v1") {
    throw new Error("Unexpected npm signing key algorithm");
  }
  return { key, validFor: publicKey.validFor };
}

function checkKeyTime({ validFor }, timestamp) {
  const start = Date.parse(validFor?.start) / 1000;
  const end = validFor?.end === undefined ? Infinity : Date.parse(validFor.end) / 1000;
  if (!(start <= timestamp && timestamp < end)) throw new Error("npm signing key was outside its validity window");
}

export async function registryEvidence(spec, {
  read = download, getKeys = loadNpmKeys, checkBundle = verifyBundle,
} = {}) {
  const selected = exactPackage(spec);
  const url = `${npmOrigin}/${encodeURIComponent(selected.name)}/${encodeURIComponent(selected.version)}`;
  const manifest = JSON.parse(await read(url, npmOrigin, maxMetadata));
  if (manifest.name !== selected.name || manifest.version !== selected.version) {
    throw new Error("Registry returned the wrong package version");
  }
  const dist = manifest.dist;
  const integrity = /^sha512-([A-Za-z0-9+/]{86}==)$/.exec(dist?.integrity);
  if (!integrity || !Array.isArray(dist.signatures) || !dist.signatures.length || !dist.attestations?.url) {
    throw new Error("Missing npm SHA-512 integrity, registry signature or attestations");
  }
  const digest = Buffer.from(integrity[1], "base64").toString("hex");
  const [{ attestations }, keys] = await Promise.all([
    read(dist.attestations.url, npmOrigin, maxMetadata).then((data) => JSON.parse(data)),
    getKeys(),
  ]);
  if (!Array.isArray(attestations) || !Array.isArray(keys)) throw new Error("Invalid npm attestation or key records");
  const select = (type) => {
    const matching = attestations.filter((entry) => entry.predicateType === type);
    if (matching.length !== 1) throw new Error(`Expected one npm attestation of type ${type}`);
    return matching[0].bundle;
  };
  const publish = select(publishType);
  const provenance = select(provenanceType);
  const statement = attestationStatement(publish);
  const keyId = publish.dsseEnvelope?.signatures?.[0]?.keyid;
  if (verificationKey(publish) !== "publicKey" || publish.verificationMaterial.publicKey?.hint !== keyId ||
      statement.predicateType !== publishType || statement.subject?.length !== 1 ||
      statement.subject[0].name !== selected.subject || statement.subject[0].digest?.sha512 !== digest ||
      statement.predicate?.name !== selected.name || statement.predicate?.version !== selected.version ||
      statement.predicate?.registry?.replace(/\/$/, "") !== npmOrigin) {
    throw new Error("Publish attestation does not identify this npm package, registry and signing key");
  }
  if (verificationKey(provenance) === "publicKey") throw new Error("GitHub provenance requires a verified certificate");
  const publishKey = authorizedKeys(keys, "npm:attestations", keyId);
  const pem = publishKey.key.export({ format: "pem", type: "spki" });
  await checkBundle(publish, { keySelector: (hint) => hint === keyId ? pem : undefined });
  const publishTime = verifiedTimestamp(publish);
  checkKeyTime(publishKey, publishTime);
  for (const signature of dist.signatures) {
    const registry = authorizedKeys(keys, "npm:signatures", signature.keyid);
    checkKeyTime(registry, publishTime);
    if (!verifySignature("sha256", Buffer.from(`${spec}:${dist.integrity}`), registry.key, Buffer.from(signature.sig, "base64"))) {
      throw new Error("Invalid npm registry signature");
    }
  }
  await checkBundle(provenance);
  const releaseTime = verifiedTimestamp(provenance);
  if (releaseTime > publishTime) throw new Error("GitHub provenance postdates npm publication");
  const bytes = await read(dist.tarball, npmOrigin, maxArchive);
  if (`sha512-${createHash("sha512").update(bytes).digest("base64")}` !== dist.integrity) {
    throw new Error("Downloaded archive does not match npm SHA-512 integrity");
  }
  return { bytes, digest, provenance, releaseTime };
}

function containedName(path) {
  return typeof path === "string" && !/[\\\x00-\x1f\x7f]/.test(path) &&
    !path.split("/").some((part) => !part || part === "." || part === "..");
}

export async function verifyPayload(bytes, expected) {
  if (!Array.isArray(expected)) throw new Error("Invalid signed package inventory");
  const files = new Map();
  for (const file of expected) {
    if (!containedName(file?.path) || !/^[a-f0-9]{128}$/.test(file.sha512) ||
        typeof file.executable !== "boolean" || files.has(file.path)) {
      throw new Error("Invalid or duplicate signed package file");
    }
    files.set(file.path, file);
  }
  if (!files.has("package.json")) throw new Error("Signed manifest omits package.json");
  const signedPaths = new Set([...files.keys()].map((name) => `package/${name}`));
  const paths = new Set();
  let expanded = 0;
  for await (const entry of entries(bytes, { strict: true })) {
    const path = entry.path.replace(/\/$/, "");
    const name = path.slice("package/".length);
    if (paths.has(path) || (path !== "package" &&
        (!path.startsWith("package/") || !containedName(name)))) {
      throw new Error("Unsafe or duplicate archive path");
    }
    paths.add(path);
    const segments = path.split("/");
    if (segments.slice(0, -1).some((_, index) =>
        signedPaths.has(segments.slice(0, index + 1).join("/")))) {
      throw new Error("Conflicting archive paths");
    }
    if (entry.type === "Directory") {
      if (signedPaths.has(path)) throw new Error(`Archive directory replaces a signed file: ${name}`);
      continue;
    }
    const signed = files.get(name);
    if ((entry.type !== "File" && entry.type !== "OldFile") || !signed ||
        Boolean(entry.mode & 0o111) !== signed.executable || entry.mode & 0o7000) {
      throw new Error(`Unexpected archive file or mode: ${name}`);
    }
    expanded += entry.size;
    if (expanded > maxExpanded) throw new Error("Expanded archive exceeds verification size limit");
    const hash = createHash("sha512");
    for await (const chunk of entry.body) hash.update(chunk);
    if (hash.digest("hex") !== signed.sha512) {
      throw new Error(`Archive file differs from publisher approval: ${name}`);
    }
    files.delete(name);
  }
  if (files.size) throw new Error("Archive is missing signed package files");
}

export async function verify(spec, signer, {
  getEvidence = registryEvidence, getSource = fetchSource, identifySource = sourceIdentity,
} = {}) {
  const selected = exactPackage(spec);
  if (signer !== undefined && !fullFingerprint.test(signer)) {
    throw new Error("Expected a full OpenPGP v6 primary fingerprint");
  }
  const { bytes, digest, provenance, releaseTime } = await getEvidence(spec);
  const source = identifySource(provenance, selected.subject, digest);
  const { certificate, approval, sourceSha512 } = await getSource(source);
  const resolved = openpgp("verify", certificate, approval, releaseTime);
  if (signer !== undefined && resolved.primaryFingerprint !== signer.toUpperCase()) {
    throw new Error("Publisher certificate does not match expected fingerprint");
  }
  const statement = JSON.parse(resolved.message);
  if (statement.version !== 1 || statement.repository !== source.repository ||
      statement.sourceSha512 !== sourceSha512 ||
      !Array.isArray(statement.packages)) {
    throw new Error("Release approval does not match the attested source tree");
  }
  const packages = statement.packages.filter((pkg) => pkg.subject === selected.subject);
  if (packages.length !== 1) throw new Error("Approval must identify the requested package version");
  await verifyPayload(bytes, packages[0].files);
  const { primaryFingerprint, signingFingerprint, algorithm } = resolved;
  return { spec, digest, source, primaryFingerprint, signingFingerprint, algorithm, pinned: signer !== undefined };
}
