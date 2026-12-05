{ pkgs, nixpkgs }:
let
  base =
    if pkgs.stdenv.hostPlatform.system == "x86_64-darwin" then
      pkgs.callPackage (nixpkgs + "/pkgs/by-name/se/sequoia-sq/package.nix") {
        rustPlatform = pkgs.rustPackages_1_98.rustPlatform;
      }
    else
      pkgs.sequoia-sq;
in
base.overrideAttrs (old: {
  cargoBuildNoDefaultFeatures = true;
  cargoBuildFeatures = [ "sequoia-sq/crypto-openssl" ];
  cargoCheckNoDefaultFeatures = true;
  cargoCheckFeatures = [ "sequoia-sq/crypto-openssl" ];
  postInstallCheck = (old.postInstallCheck or "") + ''
    "$out/bin/sq" version 2>&1 | grep -i 'backend OpenSSL'
  '';
})
