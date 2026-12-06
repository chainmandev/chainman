# Chainman npm release verification

Run verification from any directory with Git and a supported Node.js and npm.

```sh
npm exec -- @chainman/npm-verify@1.0.0 @example/widget@1.2.3
```

The verifier checks the published registry tarball, npm registry signature, npm
publish attestation, and GitHub provenance. It shallow-fetches the exact
attested Git revision into a temporary directory, verifies the committed
OpenPGP approval, and checks the SHA-512 inventories of the source tree and
tarball contents. It prints the primary and signing-key fingerprints on success.

Use `--signer FINGERPRINT` to require a full OpenPGP v6 primary fingerprint
obtained through your trusted channel. Verification otherwise reports the
certificate that signed the approval. Missing or invalid required evidence
produces a nonzero exit. Historical approval is evaluated at the authenticated
provenance time using the certificate and revocation information in that revision.

The executable is JavaScript with a bundled OpenPGP WebAssembly module. The
Rust sources and Cargo lock included with the package can reproduce that
module using the pinned Chainman Nix build. To establish a first trusted copy,
run `just npm-verify-pack` from a trusted Chainman checkout. Install the resulting
tarball in a scratch directory with `npm install --ignore-scripts /path/to/file.tgz`
and run `npx --no-install chainman-verify @chainman/npm-verify@1.0.0` there.
