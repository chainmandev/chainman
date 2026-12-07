{ pkgs }:
pkgs.stdenv.mkDerivation {
  pname = "minisign";
  version = "2.0.0";
  src = pkgs.fetchurl {
    url = "https://github.com/jedisct1/minisign/releases/download/2.0.0/minisign-2.0.0.tar.gz";
    hash = "sha256-IY/c0FppPjB+Uv+cOiWYBFGjAsNRtjafhpiriKjjKlg=";
  };
  nativeBuildInputs = [
    pkgs.cmake
    pkgs.pkg-config
  ];
  buildInputs = [ pkgs.libsodium ];
  doInstallCheck = true;
  installCheckPhase = ''
    "$out/bin/minisign" -v | grep -F '2.0.0'
  '';
  meta.mainProgram = "minisign";
}
