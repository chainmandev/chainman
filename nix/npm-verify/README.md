# Chainman npm release verification

Run verification from any directory with a supported Node.js and npm.

```sh
npm exec -- @chainman/npm-verify@1.0.0 @example/widget@1.2.3
```

The verifier checks the exact package version's npm registry signature and
Sigstore attestations, then uses the authenticated GitHub source revision to
retrieve the committed publisher approval and OpenPGP certificate. It compares
the package paths, file modes and SHA-512 digests in the tarball with the signed
inventory. It prints the certificate and signing-key fingerprints on success.

Use `--signer FINGERPRINT` to require a full OpenPGP v6 primary fingerprint
obtained through your trusted channel. Verification otherwise reports the
certificate that signed the approval. Missing or invalid required evidence
produces a nonzero exit.

The executable is JavaScript with a bundled OpenPGP WebAssembly module. The
Rust sources and Cargo lock included with the package can reproduce that
module using the pinned Chainman Nix build. Chainman's
`just npm-verify-prepare` builds the signing payload and
`just npm-verify-pack` packs that payload.
