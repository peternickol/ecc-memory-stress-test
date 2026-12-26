# UV supplies the historical Python 3.9 interpreter; nix-ld on BuildCrank
# runs its ordinary manylinux binary without changing the host toolchain.
{ pythonMirror ? null }:
let pkgs = import (builtins.fetchTarball {
  url = "https://github.com/NixOS/nixpkgs/archive/da6dc0e7b26060f2f71ce3ef7088fb56ee44fa36.tar.gz";
  sha256 = "0hlv2n0gcpcxmjka021806iswd7mlmpq1gpnvff2mr2fmmyx2nrj";
}) { };
in pkgs.mkShell ({
  packages = [ pkgs.bash pkgs.coreutils pkgs.git pkgs.shellcheck pkgs.uv ];
  LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib pkgs.zlib ];
} // pkgs.lib.optionalAttrs (pythonMirror != null) {
  UV_PYTHON_INSTALL_MIRROR = "file://${pythonMirror pkgs}";
  UV_OFFLINE = "1";
})
