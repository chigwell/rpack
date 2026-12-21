"""Exercise the real resolver while substituting only remote Git reads."""
import json
import unittest
from unittest.mock import patch

from rattle_pack import cli
from test_cli import ProjectCase


def url(name):
    return f"https://example.org/{name}.git"


def spec(name, constraint, kind="version"):
    return f'{name} = {{ git = "{url(name)}", {kind} = "{constraint}" }}'


class GitGraph(ProjectCase):
    def setUp(self):
        super().setUp()
        self.refs = {}
        self.files = {}
        self.tags = self.enterContext(patch.object(cli, "remote_tags", side_effect=self.refs.__getitem__))
        self.fetch = self.enterContext(patch.object(cli, "git_files",
                                                    side_effect=lambda u, rev: self.files[u, rev]))
        self.call("init")

    def publish(self, name, version="1.0.0", deps="", tag=None):
        sha = f"{len(self.files) + 1:040x}"
        self.refs.setdefault(url(name), {})[tag or "v" + version] = sha
        module = f'module(name="{name}", version="{version}")\n'
        for dep in deps.splitlines():
            module += f'bazel_dep(name="{dep.partition("=")[0].strip()}")\n'
        manifest = f'[package]\nname="{name}"\nversion="{version}"\n[dependencies]\n{deps}\n'
        self.files[url(name), sha] = {"MODULE.bazel": module.encode(), "rattle.toml": manifest.encode()}
        return sha

    def add(self, name, version="^1.0.0", *, kind="version", fails=False):
        return self.call("add", name, "--git", url(name), "--" + kind, version, fails=fails)

    @staticmethod
    def locked(name):
        return json.loads(cli.LOCK.read_bytes())["packages"][name]

    def test_git_diamond_and_locked_offline_replay(self):
        self.publish("left", deps=spec("common", "^1.2.0"))
        self.publish("right", deps=spec("common", ">=1.0.0, <1.5.0"))
        older = self.publish("common", "1.4.1", tag="1.4.1")
        self.publish("common", "1.10.0")
        self.add("left")
        self.assertEqual(self.locked("common")["version"], "1.10.0")
        self.add("right")
        self.assertEqual(self.locked("common")["commit"], older)
        generated = cli.MODULE.read_text()
        self.assertEqual(generated.count('git_override(module_name = "common"'), 1)
        self.assertNotIn('bazel_dep(name = "common"', generated)
        self.assertEqual(json.loads(cli.LOCK.read_bytes())["format"], 2)
        self.fetch.reset_mock()
        self.tags.reset_mock()
        cli.MODULE.unlink()
        self.call("install", "--locked")
        self.assertEqual(cli.MODULE.read_text(), generated)
        self.call("check")
        self.call("install")
        self.assertIn("    common @ 1.4.1 " + older, self.call("tree"))
        self.fetch.assert_not_called()
        self.tags.assert_not_called()
        self.call("remove", "right")
        self.assertEqual(self.locked("common")["commit"], older)
        self.call("update")
        self.assertEqual(self.locked("common")["version"], "1.10.0")
        self.call("remove", "left")
        self.assertEqual(json.loads(cli.LOCK.read_bytes())["packages"], {})

    def test_backtrack_parent_when_child_versions_disagree(self):
        self.publish("common")
        self.publish("common", "2.0.0")
        self.publish("a", "1.1.0", deps=spec("common", "^2.0.0"))
        self.publish("a", "1.0.0", deps=spec("common", "^1.0.0"))
        self.publish("b", deps=spec("common", "1.0.0"))
        self.add("b")
        self.add("a")
        self.assertEqual(self.locked("a")["version"], "1.0.0")
        self.assertEqual(self.locked("common")["version"], "1.0.0")

    def test_direct_and_late_transitive_constraints(self):
        self.publish("a", "1.0.0")
        self.publish("a", "1.1.0")
        self.publish("z", deps=spec("a", "~1.0.0"))
        self.add("a")
        self.add("z")
        self.assertEqual(self.locked("a")["version"], "1.0.0")
        self.assertEqual(set(self.locked("a")["requested_by"]), {"app", "z"})

    def test_mixed_local_and_git(self):
        sha = self.publish("child")
        self.publish("parent", deps=spec("child", sha, "commit"))
        self.make_module("../alpha", "alpha", spec("parent", "v1.0.0", "tag"))
        self.call("add", "alpha", "--path", "../alpha")
        self.assertEqual(self.locked("child")["commit"], sha)
        self.assertIn("      child @", self.call("tree"))
        self.make_module("../child", "child")
        self.assertIn("Conflicting sources", self.call("add", "child", "--path", "../child", fails=True))

    def test_tag_and_commit_can_unify(self):
        sha = self.publish("child")
        self.publish("parent", deps=spec("child", "v1.0.0", "tag"))
        self.add("child", sha, kind="commit")
        self.tags.assert_not_called()
        self.add("parent")
        self.assertEqual(self.locked("child")["commit"], sha)
        self.call("check")

    def test_ambiguous_tags_need_explicit_pin(self):
        self.publish("a")
        sha = self.publish("a", tag="1.0.0")
        self.assertIn("different commits", self.add("a", fails=True))
        self.add("a", "1.0.0", kind="tag")
        self.assertEqual(self.locked("a")["commit"], sha)

    def test_reject_pin_conflict_even_when_versions_match(self):
        old = self.publish("a")
        new = self.publish("a")
        self.publish("b", deps=spec("a", new, "commit"))
        self.add("a", old, kind="commit")
        self.assertIn("No compatible revision for a", self.add("b", fails=True))
        self.assertEqual(self.locked("a")["commit"], old)

    def test_git_conflict_does_not_modify_project(self):
        self.publish("alpha", deps=spec("shared", "^1.0.0"))
        self.publish("beta", deps=spec("shared", "^2.0.0"))
        self.publish("shared")
        self.publish("shared", "2.0.0")
        self.add("alpha")
        files = [cli.MODULE, cli.MANIFEST, cli.LOCK]
        before = [p.read_bytes() for p in files]
        error = self.add("beta", fails=True)
        self.assertIn("No compatible revision for shared", error)
        self.assertIn("alpha requires ^1.0.0", error)
        self.assertIn("beta requires ^2.0.0", error)
        self.assertEqual([p.read_bytes() for p in files], before)

    def test_git_cycle(self):
        self.publish("a", deps=spec("b", "^1.0.0"))
        self.publish("b", deps=spec("a", "^1.0.0"))
        self.assertIn("a -> b -> a", self.add("a", fails=True))

    def test_reject_bad_git_metadata(self):
        sha = self.publish("alpha", deps=spec("child", "^1.0.0"))
        files = self.files[url("alpha"), sha]
        files["MODULE.bazel"] = b'module(name="alpha")\n'
        self.assertIn("missing bazel_dep", self.add("alpha", fails=True))
        files["MODULE.bazel"] += b'bazel_dep(name="rattle")\n'
        self.assertIn("old @rattle", self.add("alpha", fails=True))
        files.pop("rattle.toml")
        files["MODULE.bazel"] = b'module(name="beta", version="1.0.0")'
        self.assertIn("expected alpha, found beta", self.add("alpha", fails=True))
        files["MODULE.bazel"] = b'module(name="alpha", version="2.0.0")'
        self.assertIn("disagrees", self.add("alpha", fails=True))
        files.clear()
        self.assertIn("missing MODULE.bazel", self.add("alpha", fails=True))

    def test_reject_git_local_paths_and_credentials(self):
        self.publish("a", deps='b = { path = "../beta" }')
        self.assertIn("cannot use local paths", self.add("a", fails=True))
        self.publish("a", deps='b = { git = "https://user:secret@host/b", tag = "v1.0.0" }')
        error = self.add("a", fails=True)
        self.assertIn("without credentials", error)
        self.assertNotIn("secret", error)
        self.assertFalse(cli.LOCK.exists())

    def test_legacy_install_keeps_original_tag_pin(self):
        old = self.publish("a")
        new = self.publish("a")
        requirement = {"git": url("a"), "tag": "v1.0.0"}
        cli.MANIFEST.write_text(cli.MANIFEST.read_text() + spec("a", "v1.0.0", "tag") + "\n")
        cli.LOCK.write_text(json.dumps({"format": 1, "packages": {
            "a": {"source": requirement, "commit": old, "dependencies": []}
        }}))
        self.call("install", "--locked", fails=True)
        self.fetch.assert_not_called()
        self.call("install")
        self.tags.assert_not_called()
        self.assertEqual(self.locked("a")["commit"], old)
        self.call("update")
        self.assertEqual(self.locked("a")["commit"], new)

    def test_lock_and_requirements_are_rechecked_offline(self):
        self.publish("a", deps=spec("b", "1.0.0"))
        self.publish("b")
        self.add("a")
        self.tags.reset_mock()
        self.fetch.reset_mock()
        original = cli.MANIFEST.read_text()
        cli.MANIFEST.write_text(original.replace("^1.0.0", "~1.0.0"))
        self.call("check", fails=True)
        cli.MANIFEST.write_text(original)
        valid = cli.LOCK.read_bytes()
        for key, value in [("tags", [5]), ("requires", {"bad": "oops"}), ("commit", "bad"),
                           ("dependencies", []), ("module_sha256", None), ("version", [])]:
            with self.subTest(key=key):
                lock = json.loads(valid)
                lock["packages"]["a"][key] = value
                cli.LOCK.write_text(json.dumps(lock))
                self.call("install", "--locked", fails=True)
        self.tags.assert_not_called()
        self.fetch.assert_not_called()


class GitMetadata(unittest.TestCase):
    def test_reject_symlinks_and_oversize_blobs(self):
        sha = "a" * 40
        for mode, reason in [("120000", "regular file"), ("100644", "1 MiB")]:
            calls = [b"", b"", b"", sha.encode(),
                     f"{mode} blob {sha}\tMODULE.bazel\n".encode(), b"1048577"]
            with self.subTest(mode=mode), patch.object(cli, "git", side_effect=calls), \
                    self.assertRaisesRegex(ValueError, reason):
                cli.git_files(url("test"), sha)

    def test_isolate_git_configuration_and_credentials(self):
        with patch.dict(cli.os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_SSH_COMMAND": "ssh",
                                        "GIT_ASKPASS": "prompt", "SOME_TOKEN": "secret"}), \
                patch.object(cli.subprocess, "run") as run:
            run.return_value.returncode = 0
            cli.remote_tags(url("a"))
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], cli.os.devnull)
            self.assertFalse(set(env) & {"GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "GIT_ASKPASS", "SOME_TOKEN"})


class Versions(unittest.TestCase):
    def test_matching(self):
        for expression, accepted, rejected in [
            ("^1.2.3", "1.10.0", "2.0.0"), ("^0.2.3", "0.2.9", "0.3.0"),
            ("^0.0.3", "0.0.3", "0.0.4"), ("^0.0.0", "0.0.0", "0.0.1"),
            ("~1.9.0", "1.9.1", "1.10.0"), ("1.2.3", "1.2.3", "1.2.4"),
            ("=1.2.3", "1.2.3", "1.2.2"), (">1.2.0, <= 2.0.1", "2.0.1", "1.2.0"),
        ]:
            with self.subTest(expression=expression):
                self.assertTrue(cli.matches(accepted, cli.constraints(expression)))
                self.assertFalse(cli.matches(rejected, cli.constraints(expression)))

    def test_invalid_requirements(self):
        for expr in ("", "1.0", "latest", "1.0.0-beta", ">=01.0.0", "1.*", "^1.2.3,<2.0.0"):
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                cli.constraints(expr)
