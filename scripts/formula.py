"""Generate a local formula or a tap formula after the exact sdist is public."""
import hashlib
import json
from pathlib import Path
import sys
import tomllib
import urllib.request

root = Path(__file__).resolve().parents[1]
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
name = f"rpack-{version}.tar.gz"
archive = root / "dist" / name
digest = hashlib.sha256(archive.read_bytes()).hexdigest()
if sys.argv[1:] == ["--public"]:
    with urllib.request.urlopen(f"https://pypi.org/pypi/rpack/{version}/json", timeout=20) as response:
        metadata = json.load(response)
    asset = next(f for f in metadata["urls"] if f["filename"] == name)
    if asset["digests"]["sha256"] != digest:
        sys.exit("Public source archive differs from the local one")
    url = asset["url"]
    if not url.startswith("https://files.pythonhosted.org/"):
        sys.exit("Unexpected host for PyPI release")
    out = root / "dist/rpack.rb"
elif sys.argv[1:]:
    sys.exit("Usage: python3 scripts/formula.py [--public]")
else:
    url = 'file://#{File.expand_path("../../dist/' + name + '", __dir__)}'
    out = root / "brew/Formula/rpack.rb"
out.write_text(f'''class Rpack < Formula
  desc "Manage Bazel dependencies for Rattlex"
  homepage "https://rattlex.io/"
  url "{url}"
  version "{version}"
  sha256 "{digest}"

  depends_on "python@3.14"

  def install
    libexec.install "src/rattle_pack/cli.py"
    (bin/"rpack").write <<~EOS
      #!/bin/sh
      exec "#{{Formula["python@3.14"].opt_bin}}/python3.14" -I "#{{libexec}}/cli.py" "$@"
    EOS
  end

  test do
    assert_equal "rpack #{{version}}", shell_output("#{{bin}}/rpack --version").strip
    system bin/"rpack", "init", "--name", "demo"
    assert_path_exists testpath/"rattle.toml"
  end
end
''')
print(out)
