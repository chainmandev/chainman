{
  pkgs,
  nodejs,
  releaseOpenpgp,
}:
rec {
  payload = pkgs.runCommand "chainman-npm-verify-payload" { } ''
    mkdir -p "$out/openpgp/src"
    cp ${./npm-verify/package.json} "$out/package.json"
    cp ${./npm-verify/npm-shrinkwrap.json} "$out/npm-shrinkwrap.json"
    cp ${./npm-verify/LICENSE} "$out/LICENSE"
    cp ${./npm-verify/NOTICE} "$out/NOTICE"
    cp ${./npm-verify/README.md} "$out/README.md"
    cp -r ${./npm-verify/src} "$out/src"
    cp ${./npm-verify/openpgp/Cargo.toml} "$out/openpgp/Cargo.toml"
    cp ${./npm-verify/openpgp/Cargo.lock} "$out/openpgp/Cargo.lock"
    cp ${./npm-verify/openpgp/src/main.rs} "$out/openpgp/src/main.rs"
    cp ${releaseOpenpgp}/lib/openpgp.wasm "$out/openpgp.wasm"
    cp ${releaseOpenpgp}/lib/LICENSE-Sequoia.txt "$out/LICENSE-Sequoia.txt"
  '';
  tarball = pkgs.runCommand "chainman-npm-verify-tarball" { nativeBuildInputs = [ nodejs ]; } ''
    mkdir -p "$out"
    ln -s ${payload} "$out/payload"
    export npm_config_cache="$TMPDIR/npm-cache"
    cd ${payload}
    npm pack --ignore-scripts --offline --pack-destination "$out"
  '';
}
