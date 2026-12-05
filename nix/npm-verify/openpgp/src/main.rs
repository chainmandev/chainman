//! Verify a release approval with a single caller-supplied public certificate.

use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use sequoia_openpgp as pgp;
use pgp::cert::Cert;
use pgp::parse::{Parse, stream::*};
use pgp::policy::StandardPolicy;
use pgp::types::{HashAlgorithm, RevocationStatus, SignatureType};
use serde_json::{Value, json};
use std::io::{self, Read};

const MAX_REQUEST: u64 = 25 * 1024 * 1024;
const MAX_STATEMENT: u64 = 16 * 1024 * 1024;

struct ApprovalVerifier {
    certificate: Cert,
    verified: Option<(String, String)>,
}

impl VerificationHelper for ApprovalVerifier {
    fn get_certs(&mut self, _: &[pgp::KeyHandle]) -> pgp::Result<Vec<Cert>> {
        Ok(vec![self.certificate.clone()])
    }

    fn check(&mut self, structure: MessageStructure<'_>) -> pgp::Result<()> {
        for layer in structure {
            let MessageLayer::SignatureGroup { results } = layer else {
                // Sequoia may compress signed data. It must still contain
                // exactly one document signature from the supplied cert.
                ensure!(
                    matches!(layer, MessageLayer::Compression { .. }),
                    "Unexpected OpenPGP message layer"
                );
                continue;
            };
            ensure!(
                results.len() == 1 && self.verified.is_none(),
                "A release approval requires exactly one signature"
            );
            let result = results.into_iter().next().context("Missing signature")?;
            let GoodChecksum { sig, ka } = result.map_err(|e| anyhow::anyhow!("{e}"))?;
            ensure!(
                sig.typ() == SignatureType::Binary && sig.version() == 6,
                "Expected a binary OpenPGP v6 signature"
            );
            self.verified = Some((
                ka.key().fingerprint().to_hex(),
                sig.pk_algo().to_string(),
            ));
        }
        ensure!(self.verified.is_some(), "Missing OpenPGP signature");
        Ok(())
    }
}

fn decode(request: &Value, key: &str) -> Result<Vec<u8>> {
    let text = request[key].as_str().with_context(|| format!("Missing {key}"))?;
    Ok(STANDARD.decode(text)?)
}

fn run() -> Result<Value> {
    let mut request = Vec::new();
    io::stdin().take(MAX_REQUEST + 1).read_to_end(&mut request)?;
    ensure!(request.len() as u64 <= MAX_REQUEST, "OpenPGP request is too large");
    let request: Value = serde_json::from_slice(&request)?;
    let encoded = decode(&request, "certificate")?;
    let armored = std::str::from_utf8(&encoded)?.trim();
    ensure!(
        armored.starts_with("-----BEGIN PGP PUBLIC KEY BLOCK-----")
            && armored.ends_with("-----END PGP PUBLIC KEY BLOCK-----")
            && armored.matches("-----BEGIN PGP ").count() == 1,
        "Expected exactly one ASCII-armored OpenPGP public certificate"
    );
    let mut binary = Vec::new();
    pgp::armor::Reader::from_bytes(armored.as_bytes(), pgp::armor::ReaderMode::Strict(Some(pgp::armor::Kind::PublicKey)))
        .read_to_end(&mut binary)?;
    let certificate = Cert::from_bytes(&binary)?;
    ensure!(
        !certificate.is_tsk() && certificate.primary_key().key().version() == 6,
        "Expected an OpenPGP v6 certificate containing only public keys"
    );
    let mut policy = StandardPolicy::new();
    policy.reject_hash(HashAlgorithm::MD5);
    policy.reject_hash(HashAlgorithm::SHA1);
    policy.reject_hash(HashAlgorithm::RipeMD);
    let validated = certificate.with_policy(&policy, None)?;
    validated.alive()?;
    ensure!(
        !matches!(validated.revocation_status(), RevocationStatus::Revoked(_)),
        "Publisher certificate is revoked"
    );
    let primary = certificate.fingerprint().to_hex();
    match std::env::args().nth(1).as_deref() {
        Some("certificate") => Ok(json!({ "primaryFingerprint": primary })),
        Some("verify") => {
            let approval = decode(&request, "approval")?;
            let mut verifier = VerifierBuilder::from_bytes(&approval)?.with_policy(
                &policy,
                None,
                ApprovalVerifier { certificate, verified: None },
            )?;
            let mut message = String::new();
            (&mut verifier).take(MAX_STATEMENT + 1).read_to_string(&mut message)?;
            ensure!(message.len() as u64 <= MAX_STATEMENT, "Release statement is too large");
            let (signing, algorithm) = verifier.into_helper().verified.context("No signature verified")?;
            Ok(json!({
                "primaryFingerprint": primary,
                "signingFingerprint": signing,
                "algorithm": algorithm,
                "message": message
            }))
        }
        _ => anyhow::bail!("Expected certificate or verify"),
    }
}

fn main() {
    match run() {
        Ok(value) => println!("{value}"),
        Err(error) => {
            eprintln!("{error:#}");
            std::process::exit(1);
        }
    }
}
