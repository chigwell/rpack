import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rattle_pack import cli


class ProjectCase(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "app").mkdir()
        self.enterContext(contextlib.chdir(tmp / "app"))
        self.make_module("../rattlex/rattlex", "rattlex")
        self.make_module("../alpha", "alpha")
        self.make_module("../beta", "beta")

    def make_module(self, folder, name, deps=""):
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        (path / "MODULE.bazel").write_text(f'module(name = "{name}", version = "0.1.0")\n')
        if deps:
            (path / "rattle.toml").write_text(
                f'[package]\nname = "{name}"\nversion = "0.1.0"\n[dependencies]\n{deps}\n')

    def call(self, *args, fails=False):
        output = io.StringIO()
        with patch("sys.argv", ["rpack", *args]), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output):
            if fails:
                with self.assertRaises(SystemExit) as exception:
                    cli.main()
                self.assertEqual(exception.exception.code, 1)
            else:
                cli.main()
        return output.getvalue()


class Projects(ProjectCase):
    def test_install_locked_and_remove(self):
        self.call("init")
        self.call("add", "alpha", "--path", "../alpha")
        original = cli.MODULE.read_bytes()
        cli.MODULE.unlink()
        self.call("install", "--locked")
        self.assertEqual(cli.MODULE.read_bytes(), original)
        self.call("check")
        self.call("remove", "alpha")
        self.assertNotIn("alpha", cli.MODULE.read_text())
        self.call("check")

    def test_local_graph_and_conflict(self):
        self.make_module("../alpha", "alpha", 'beta = { path = "../beta" }')
        self.call("init")
        self.call("add", "alpha", "--path", "../alpha")
        self.assertIn("    beta @ ../beta", self.call("tree"))
        self.assertNotIn('bazel_dep(name = "beta")', cli.MODULE.read_text())
        old = [p.read_text() for p in [cli.MODULE, cli.LOCK, cli.MANIFEST]]
        self.assertIn("Conflicting", self.call("add", "beta", "--path", "../other", fails=True))
        self.assertEqual(old, [p.read_text() for p in [cli.MODULE, cli.LOCK, cli.MANIFEST]])

    def test_cycle(self):
        self.call("init")
        self.make_module("../alpha", "alpha", 'app = { path = "../app" }')
        self.assertIn("app -> alpha -> app", self.call("add", "alpha", "--path", "../alpha", fails=True))
        self.assertFalse(cli.LOCK.exists())

    def test_keep_existing_config(self):
        original = ('module(name = "demo")\n# User settings\n'
                    'bazel_dep(name = "rattlex")\n'
                    'local_path_override(module_name = "rattlex", path = "../rattlex/rattlex")\n')
        cli.MODULE.write_text(original)
        self.call("init")
        self.call("install")
        self.assertTrue(cli.MODULE.read_text().startswith(original))
        self.assertEqual(cli.MODULE.read_text().count("local_path_override"), 1)
        self.call("install", "--locked")
        self.call("check")

    def test_git_pin_refresh(self):
        self.call("init")
        tag = "refs/tags/v1.0.0"
        metadata = {"MODULE.bazel": b'module(name="alpha", version="1.0.0")'}
        with patch.object(cli, "git") as git, patch.object(cli, "git_files", return_value=metadata):
            git.return_value = ("1"*40 + " " + tag + "\n" + "2"*40 + " " + tag + "^{}\n").encode()
            self.call("add", "alpha", "--git", "https://example.org/alpha.git", "--tag", "v1.0.0")
            self.assertIn("2"*40, cli.MODULE.read_text())
            self.call("install", "--locked")
            self.call("check")
            self.call("install")
            git.assert_called_once()
            git.return_value = ("3"*40 + " " + tag).encode()
            self.call("update")
            self.assertIn("3"*40, cli.MODULE.read_text())

    def test_drift(self):
        self.call("init")
        self.call("add", "alpha", "--path", "../alpha")
        path = Path("../alpha/MODULE.bazel")
        path.write_text(path.read_text() + "# changed\n")
        self.assertIn("stale", self.call("install", "--locked", fails=True))

    def test_prevent_credentials_and_injection(self):
        self.call("init")
        for url in ["https://user:pass@host.example/mod", "file:///tmp/a", "http://example.org/a"]:
            result = self.call("add", "alpha", "--git", url, "--tag", "v1.0.0", fails=True)
            self.assertNotIn("pass@", result)
            self.assertNotIn(url, cli.MANIFEST.read_text())
        metadata = {"MODULE.bazel": b'module(name="alpha", version="1.0.0")'}
        with patch.object(cli, "git_files", return_value=metadata):
            self.call("add", "alpha", "--git", "https://example.org/a", "--commit", "a"*40)
        lock = json.loads(cli.LOCK.read_text())
        lock["packages"]["alpha"]["commit"] = '")\nmalicious()'
        cli.LOCK.write_text(json.dumps(lock))
        self.call("install", "--locked", fails=True)
        self.assertNotIn("malicious", cli.MODULE.read_text())

    def test_invalid_marker(self):
        self.call("init")
        cli.MODULE.write_text(cli.START + "\n")
        self.assertIn("markers", self.call("install", fails=True))

    def test_refuse_existing_override(self):
        self.call("init")
        old = 'module(name="app")\nbazel_dep(name="alpha")\n'
        cli.MODULE.write_text(old)
        self.call("add", "alpha", "--path", "../alpha", fails=True)
        self.assertEqual(cli.MODULE.read_text(), old)

    def test_wrong_module(self):
        self.call("init")
        self.assertIn("found beta", self.call("add", "alpha", "--path", "../beta", fails=True))


if __name__ == "__main__":
    unittest.main()
