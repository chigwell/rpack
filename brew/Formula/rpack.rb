class Rpack < Formula
  desc "Manage Bazel dependencies for Rattlex"
  homepage "https://rattlex.io/"
  url "file://#{File.expand_path("../../dist/rpack-0.1.0.tar.gz", __dir__)}"
  version "0.1.0"
  sha256 "e8443f0d3dac2528a570386850e40d850db3c37f210ba99567d8dfea3dafbed5"

  depends_on "python@3.14"

  def install
    libexec.install "src/rattle_pack/cli.py"
    (bin/"rpack").write <<~EOS
      #!/bin/sh
      exec "#{Formula["python@3.14"].opt_bin}/python3.14" -I "#{libexec}/cli.py" "$@"
    EOS
  end

  test do
    assert_equal "rpack #{version}", shell_output("#{bin}/rpack --version").strip
    system bin/"rpack", "init", "--name", "demo"
    assert_path_exists testpath/"rattle.toml"
  end
end
