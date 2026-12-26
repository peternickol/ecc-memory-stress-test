# Disposable workers can reuse public archives from the Nix store. uv still
# installs each interpreter into the job's private home and checks its digest.
import ./ci.nix {
  pythonMirror = pkgs:
    let
      # Match the GNU/Linux x86_64 downloads in the pinned uv 0.11.21 metadata.
      archive = version: date: sha256:
        let
          file = "cpython-${version}+${date}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz";
          name = "${date}/${file}";
        in {
          inherit name;
          path = pkgs.fetchurl {
            url = "https://github.com/astral-sh/python-build-standalone/releases/download/${name}";
            inherit sha256;
          };
        };
    in pkgs.linkFarm "ecc-ci-python" [
      (archive "3.9.25" "20251031" "fe04e8b27bd69ca2144fc542428f8b9b5287b6a2e45516a4acfe2c2bc3102773")
      (archive "3.13.14" "20260610" "d607e18e83227a0527cf3f54a48be973a75358a6885e4be67d4b0359b6f1c880")
      (archive "3.14.6" "20260610" "0881fbde2c78605720fb2e240d1a6df38652a896e40a5fce2e10908dbee5f5b7")
    ];
}
