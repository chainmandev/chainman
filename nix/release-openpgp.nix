{ pkgs, nodejs }:
let
  rustPlatform = pkgs.makeRustPlatform {
    cargo = pkgs.cargo;
    rustc = pkgs.pkgsCross.wasi32.buildPackages.rustc;
  };
  wasm = rustPlatform.buildRustPackage {
    pname = "chainman-verify-openpgp";
    version = "1.0.0";
    src = pkgs.lib.cleanSourceWith {
      src = ./npm-verify/openpgp;
      filter = path: _: builtins.baseNameOf path != "target";
    };
    cargoLock.lockFile = ./npm-verify/openpgp/Cargo.lock;
    nativeBuildInputs = [ pkgs.lld ];
    buildPhase = ''
      runHook preBuild
      export RUSTFLAGS="--remap-path-prefix=$PWD=chainman-verify-openpgp"
      cargo build --locked --offline --release --target wasm32-wasip1
      runHook postBuild
    '';
    doCheck = false;
    installPhase = ''
      install -Dm644 target/wasm32-wasip1/release/chainman-verify-openpgp.wasm "$out/openpgp.wasm"
    '';
  };
in
pkgs.runCommand "chainman-release-openpgp"
  {
    nativeBuildInputs = [ pkgs.makeWrapper ];
  }
  ''
    mkdir -p "$out/lib/src" "$out/bin"
    cp ${./npm-verify/src/openpgp.mjs} "$out/lib/src/openpgp.mjs"
    cp ${./npm-verify/src/openpgp-cli.mjs} "$out/lib/src/openpgp-cli.mjs"
    ln -s ${wasm}/openpgp.wasm "$out/lib/openpgp.wasm"
    cp ${wasm.cargoDeps}/sequoia-openpgp-2.5.1/LICENSE.txt "$out/lib/LICENSE-Sequoia.txt"
    makeWrapper ${nodejs}/bin/node "$out/bin/chainman-release-openpgp" \
      --add-flags "$out/lib/src/openpgp-cli.mjs" --unset NODE_PATH --unset NODE_OPTIONS
  ''
