class Rpack < Formula
  desc "Manage Bazel dependencies for Rattlex"
  homepage "https://rattlex.io/"
  url "file://#{File.expand_path("../../dist/rpack-0.3.0.tar.gz", __dir__)}"
  version "0.3.0"
  sha256 "8dfd8987da3da186f55460dba9d32fb406b682ad4b995be8972a322e32ba2296"

  depends_on "rust" => :build

  def install
    system "cargo", "install", *std_cargo_args(path: "cargo")
  end

  test do
    assert_equal "rpack #{version}", shell_output("#{bin}/rpack --version").strip
    system bin/"rpack", "init", "--name", "demo"
    assert_path_exists testpath/"rattle.toml"
  end
end
