"""Exercise the real resolver while substituting only remote Git reads."""
import json
import unittest
from unittest.mock import patch

import os
from test_cli import ProjectCase, MODULE, MANIFEST, LOCK


def url(name):
    return f"https://example.org/{name}.git"


def spec(name, constraint, kind="version"):
    return f'{name} = {{ git = "{url(name)}", {kind} = "{constraint}" }}'


class GitGraph(ProjectCase):
    def setUp(self):
        super().setUp()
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
        return json.loads(LOCK.read_bytes())["packages"][name]

    def test_git_diamond_and_locked_offline_replay(self):
        self.publish("left", deps=spec("common", "^1.2.0"))
        self.publish("right", deps=spec("common", ">=1.0.0, <1.5.0"))
        older = self.publish("common", "1.4.1", tag="1.4.1")
        self.publish("common", "1.10.0")
        self.add("left")
        self.assertEqual(self.locked("common")["version"], "1.10.0")
        self.add("right")
        self.assertEqual(self.locked("common")["commit"], older)
        generated = MODULE.read_text()
        self.assertEqual(generated.count('git_override(module_name = "common"'), 1)
        self.assertNotIn('bazel_dep(name = "common"', generated)
        self.assertEqual(json.loads(LOCK.read_bytes())["format"], 2)
        self.reset_log()
        MODULE.unlink()
        self.call("install", "--locked")
        self.assertEqual(MODULE.read_text(), generated)
        self.call("check")
        self.call("install")
        self.assertIn("    common @ 1.4.1 " + older, self.call("tree"))
        self.no_git("fetch")
        self.no_git("ls-remote")
        self.call("remove", "right")
        self.assertEqual(self.locked("common")["commit"], older)
        self.call("update")
        self.assertEqual(self.locked("common")["version"], "1.10.0")
        self.call("remove", "left")
        self.assertEqual(json.loads(LOCK.read_bytes())["packages"], {})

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
        self.no_git("ls-remote")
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
        files = [MODULE, MANIFEST, LOCK]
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
        self.assertFalse(LOCK.exists())

    def test_legacy_install_keeps_original_tag_pin(self):
        old = self.publish("a")
        new = self.publish("a")
        requirement = {"git": url("a"), "tag": "v1.0.0"}
        MANIFEST.write_text(MANIFEST.read_text() + spec("a", "v1.0.0", "tag") + "\n")
        LOCK.write_text(json.dumps({"format": 1, "packages": {
            "a": {"source": requirement, "commit": old, "dependencies": []}
        }}))
        self.call("install", "--locked", fails=True)
        self.no_git("fetch")
        self.call("install")
        self.no_git("ls-remote")
        self.assertEqual(self.locked("a")["commit"], old)
        self.call("update")
        self.assertEqual(self.locked("a")["commit"], new)

    def test_lock_and_requirements_are_rechecked_offline(self):
        self.publish("a", deps=spec("b", "1.0.0"))
        self.publish("b")
        self.add("a")
        self.reset_log()
        original = MANIFEST.read_text()
        MANIFEST.write_text(original.replace("^1.0.0", "~1.0.0"))
        self.call("check", fails=True)
        MANIFEST.write_text(original)
        valid = LOCK.read_bytes()
        for key, value in [("tags", [5]), ("requires", {"bad": "oops"}), ("commit", "bad"),
                           ("dependencies", []), ("module_sha256", None), ("version", [])]:
            with self.subTest(key=key):
                lock = json.loads(valid)
                lock["packages"]["a"][key] = value
                LOCK.write_text(json.dumps(lock))
                self.call("install", "--locked", fails=True)
        self.no_git("ls-remote")
        self.no_git("fetch")


    def test_reject_symlinks_and_oversize_blobs(self):
        sha = self.publish("a")
        self.mode = "120000"
        self.assertIn("regular file", self.add("a", fails=True))
        self.mode = "100644"
        self.files[url("a"), sha]["MODULE.bazel"] = b"x" * 1048577
        self.assertIn("1 MiB", self.add("a", fails=True))

    def test_isolate_git_configuration_and_credentials(self):
        self.publish("a")
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_SSH_COMMAND": "ssh",
                                    "GIT_ASKPASS": "prompt", "SOME_TOKEN": "secret"}):
            self.add("a")
        self.assertEqual((self.git / "env-values").read_text().splitlines(), ["https", os.devnull])
        env = (self.git / "env-keys").read_text().splitlines()
        self.assertFalse(set(env) & {"GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "GIT_ASKPASS", "SOME_TOKEN"})
