import contextlib
import os
import shutil
import subprocess
import json
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "cargo/target/debug/rpack"
MODULE = Path("MODULE.bazel")
LOCK = Path("rattle.lock")
MANIFEST = Path("rattle.toml")


class ProjectCase(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git = tmp / "bin"
        self.git.mkdir()
        shutil.copyfile(Path(__file__).with_name("fake_git.sh"), self.git / "git")
        (self.git / "git").chmod(0o755)
        self.log = self.git / "log"
        self.log.touch()
        self.refs = {}
        self.files = {}
        self.mode = "100644"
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
        for url, refs in self.refs.items():
            repo = self.git / Path(url).name
            repo.mkdir(exist_ok=True)
            (repo / "refs").write_text("".join(f"{sha} refs/tags/{tag}\n" for tag, sha in refs.items()))
        for (url, sha), files in self.files.items():
            folder = self.git / Path(url).name / sha
            folder.mkdir(exist_ok=True, parents=True)
            tree = ""
            for i, (name, data) in enumerate(files.items()):
                oid = f"{i+1:040x}"
                (folder / oid).write_bytes(data)
                tree += f"{self.mode} blob {oid}\t{name}\n"
            (folder / "tree").write_text(tree)
        env = dict(os.environ, PATH=str(self.git) + os.pathsep + os.environ["PATH"])
        result = subprocess.run([CLI, *args], text=True, capture_output=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 1 if fails else 0, result.stderr or result.stdout)
        return result.stderr + result.stdout

    def reset_log(self):
        self.log.write_text("")

    def no_git(self, command):
        self.assertNotIn(command, self.log.read_text().splitlines())


class Projects(ProjectCase):
    def test_install_locked_and_remove(self):
        self.call("init")
        self.call("add", "alpha", "--path", "../alpha")
        original = MODULE.read_bytes()
        MODULE.unlink()
        self.call("install", "--locked")
        self.assertEqual(MODULE.read_bytes(), original)
        self.call("check")
        self.call("remove", "alpha")
        self.assertNotIn("alpha", MODULE.read_text())
        self.call("check")

    def test_local_graph_and_conflict(self):
        self.make_module("../alpha", "alpha", 'beta = { path = "../beta" }')
        self.call("init")
        self.call("add", "alpha", "--path", "../alpha")
        self.assertIn("    beta @ ../beta", self.call("tree"))
        self.assertNotIn('bazel_dep(name = "beta")', MODULE.read_text())
        old = [p.read_text() for p in [MODULE, LOCK, MANIFEST]]
        self.assertIn("Conflicting", self.call("add", "beta", "--path", "../other", fails=True))
        self.assertEqual(old, [p.read_text() for p in [MODULE, LOCK, MANIFEST]])

    def test_cycle(self):
        self.call("init")
        self.make_module("../alpha", "alpha", 'app = { path = "../app" }')
        self.assertIn("app -> alpha -> app", self.call("add", "alpha", "--path", "../alpha", fails=True))
        self.assertFalse(LOCK.exists())

    def test_keep_existing_config(self):
        original = ('module(name = "demo")\n# User settings\n'
                    'bazel_dep(name = "rattlex")\n'
                    'local_path_override(module_name = "rattlex", path = "../rattlex/rattlex")\n')
        MODULE.write_text(original)
        self.call("init")
        self.call("install")
        self.assertTrue(MODULE.read_text().startswith(original))
        self.assertEqual(MODULE.read_text().count("local_path_override"), 1)
        self.call("install", "--locked")
        self.call("check")

    def test_git_pin_refresh(self):
        self.call("init")
        url = "https://example.org/alpha.git"
        tag = "v1.0.0"
        metadata = {"MODULE.bazel": b'module(name="alpha", version="1.0.0")'}
        self.refs[url] = {tag: "1"*40, tag+"^{}": "2"*40}
        self.files[url,"2"*40] = self.files[url,"3"*40] = metadata
        self.call("add", "alpha", "--git", url, "--tag", tag)
        self.assertIn("2"*40, MODULE.read_text())
        self.reset_log()
        self.call("install", "--locked")
        self.call("check")
        self.call("install")
        self.assertEqual(self.log.read_text(), "")
        self.refs[url] = {tag: "3"*40}
        self.call("update")
        self.assertIn("3"*40, MODULE.read_text())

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
            self.assertNotIn(url, MANIFEST.read_text())
        metadata = {"MODULE.bazel": b'module(name="alpha", version="1.0.0")'}
        self.files["https://example.org/a", "a"*40] = metadata
        self.call("add", "alpha", "--git", "https://example.org/a", "--commit", "a"*40)
        lock = json.loads(LOCK.read_text())
        lock["packages"]["alpha"]["commit"] = '")\nmalicious()'
        LOCK.write_text(json.dumps(lock))
        self.call("install", "--locked", fails=True)
        self.assertNotIn("malicious", MODULE.read_text())

    def test_invalid_marker(self):
        self.call("init")
        MODULE.write_text("# BEGIN rpack dependencies" + "\n")
        self.assertIn("markers", self.call("install", fails=True))

    def test_refuse_existing_override(self):
        self.call("init")
        old = 'module(name="app")\nbazel_dep(name="alpha")\n'
        MODULE.write_text(old)
        self.call("add", "alpha", "--path", "../alpha", fails=True)
        self.assertEqual(MODULE.read_text(), old)

    def test_wrong_module(self):
        self.call("init")
        self.assertIn("found beta", self.call("add", "alpha", "--path", "../beta", fails=True))


if __name__ == "__main__":
    unittest.main()
