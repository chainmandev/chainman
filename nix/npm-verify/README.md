# Chainman npm release verification

Run verification from any directory with Git, npm, and a supported Node.js
version (24.15+ on Node 24, or Node 26+).

```sh
npm exec -- @chainman/npm-verify@1.0.0 @example/widget@1.2.3
```

The verifier checks the published registry tarball, npm registry signature, npm
publish attestation, and GitHub provenance. It shallow-fetches the exact
attested Git revision into a temporary directory, verifies the committed
Minisign 2 approval, and checks the SHA-512 inventories of the source tree and
tarball contents. It prints the SHA-256 signing key fingerprint on success.

Use `--signer FINGERPRINT` to require the full SHA-256 fingerprint of the raw public key
obtained through your trusted channel. Verification otherwise reports the
publisher key that verified the approval. Missing or invalid required evidence
produces a nonzero exit.

To establish a first trusted copy, run `just npm-verify-pack` from a trusted Chainman checkout. Install the resulting
tarball in a scratch directory with `npm install --ignore-scripts /path/to/file.tgz`
and run `npx --no-install chainman-verify @chainman/npm-verify@1.0.0` there.
