{
  pkgs,
  nodejs,
}:
rec {
  payload = pkgs.runCommand "chainman-npm-verify-payload" { } ''
    mkdir -p "$out"
    cp ${./npm-verify/package.json} "$out/package.json"
    cp ${./npm-verify/npm-shrinkwrap.json} "$out/npm-shrinkwrap.json"
    cp ${./npm-verify/LICENSE} "$out/LICENSE"
    cp ${./npm-verify/README.md} "$out/README.md"
    cp -r ${./npm-verify/src} "$out/src"
  '';
  tarball = pkgs.runCommand "chainman-npm-verify-tarball" { nativeBuildInputs = [ nodejs ]; } ''
    mkdir -p "$out"
    ln -s ${payload} "$out/payload"
    export npm_config_cache="$TMPDIR/npm-cache"
    cd ${payload}
    npm pack --ignore-scripts --offline --pack-destination "$out"
  '';
}
