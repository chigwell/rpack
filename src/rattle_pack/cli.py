#!/usr/bin/env python3
"""Manage local and Git dependencies for Rattlex Bazel projects."""
import sys

if sys.version_info < (3, 11):
    sys.exit("rpack requires Python 3.11 or later")

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib

VERSION = "0.1.0"
MANIFEST = Path("rattle.toml")
LOCK = Path("rattle.lock")
MODULE = Path("MODULE.bazel")
START = "# BEGIN rpack dependencies"
END = "# END rpack dependencies"
SEMVER = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
SHA = r"[a-f0-9]{40}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def quoted(value):
    return json.dumps(value, ensure_ascii=False)


def name_of(value):
    require(isinstance(value, str) and re.fullmatch("[a-z][a-z0-9_]*", value),
            f"Invalid module name {value!r}. Use lowercase letters, digits and underscores.")
    return value


def write(path, text):
    require(not path.is_symlink(), f"Refusing to write through symlink: {path}")
    if path.exists() and path.read_text() == text:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as f:
        f.write(text)
    temp = Path(f.name)
    try:
        temp.chmod(path.stat().st_mode & 0o777 if path.exists() else 0o644)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def calls(text, path):
    # Parse literal module names without evaluating a project's Starlark.
    for node in ast.parse(text, filename=str(path)).body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Name):
                yield call.func.id, {k.arg: k.value.value for k in call.keywords
                                     if isinstance(k.value, ast.Constant)}


def identity(folder):
    path = folder / MODULE
    require(path.is_file(), f"Missing {path}. Expected a Bazel module directory.")
    declarations = list(calls(path.read_text(), path))
    require(not any(func == "bazel_dep" and data.get("name") == "rattle"
                    for func, data in declarations),
            f"{path} references the old @rattle module. Migrate it to @rattlex first.")
    for func, data in declarations:
        if func == "module":
            return name_of(data.get("name")), data.get("version", "")
    raise ValueError(f"Missing module(name=...) in {path}")


def manifest(text):
    data = tomllib.loads(text)
    require(isinstance(data.get("package"), dict), "Missing [package]")
    require(isinstance(data.get("dependencies", {}), dict), "Invalid [dependencies]")
    require(isinstance(data.get("toolchain", {}), dict), "Invalid [toolchain]")
    name_of(data["package"].get("name"))
    version = data["package"].get("version")
    require(isinstance(version, str) and re.fullmatch(SEMVER, version), "Expected package.version X.Y.Z")
    return data


def validate(name, spec):
    require(name_of(name) != "rattlex", "Configure rattlex in [toolchain]")
    require(isinstance(spec, dict) and all(isinstance(v, str) and v for v in spec.values()),
            f"{name}: expected a dependency table with nonempty strings")
    if set(spec) == {"path"}:
        return
    require(set(spec) in ({"git", "tag"}, {"git", "commit"}),
            f"{name}: specify path or git with exactly one tag or commit")
    require(re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/[A-Za-z0-9_./-]+", spec["git"]),
            f"{name}: use an HTTPS Git URL without credentials")
    if "tag" in spec:
        require(re.fullmatch("v?" + SEMVER, spec["tag"]), f"{name}: expected a tag like v1.2.3")
    else:
        require(re.fullmatch(SHA, spec["commit"]), f"{name}: expected a full Git SHA")


def resolve_git(name, spec, previous, refresh, frozen):
    if "commit" in spec:
        return spec["commit"]
    if not refresh and previous.get("source") == spec:
        commit = previous.get("commit", "")
        require(isinstance(commit, str) and re.fullmatch(SHA, commit), f"Invalid lock for {name}")
        return commit
    require(not frozen, f"Missing pin for {name}. Run rpack install.")
    ref = "refs/tags/" + spec["tag"]
    result = subprocess.run(
        ["git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
         "ls-remote", "--exit-code", "--tags", spec["git"], ref, ref + "^{}"],
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=45, capture_output=True, text=True)
    require(result.returncode == 0, f"{name}: unable to resolve {ref}. Check the repository and tag.")
    refs = {line.split()[1]: line.split()[0] for line in result.stdout.splitlines()}
    sha = refs.get(ref + "^{}", refs.get(ref, ""))
    require(re.fullmatch(SHA, sha), f"{name}: invalid Git response")
    return sha


def resolve(data, previous, refresh, frozen):
    root = data["package"]["name"]
    require(set(data) <= {"package", "dependencies", "toolchain"},
            "Unsupported manifest section. Expected package, toolchain and dependencies.")
    require(set(data.get("toolchain", {})) <= {"path"}, "Only toolchain.path is supported")
    require(root != "rattlex", "The project cannot shadow the rattlex toolchain")
    tool = data.get("toolchain", {}).get("path")
    require(isinstance(tool, str) and tool, "Set [toolchain].path to the inner rattlex directory")
    location = Path(tool)
    require(identity(location)[0] == "rattlex", f"Expected @rattlex in {location}")
    digest = hashlib.sha256((location / MODULE).read_bytes()).hexdigest()
    lock = {"format": 1, "package": data["package"],
            "toolchain": {"path": tool, "module_sha256": digest}, "packages": {}}
    packages = lock["packages"]

    def visit(folder, config, stack):
        deps = config.get("dependencies", {})
        for name, spec in sorted(deps.items()):
            validate(name, spec)
            require(name not in stack, "Cycle: " + " -> ".join(stack + [name]))
            if "path" in spec:
                path = (folder / spec["path"]).resolve()
                spec = {"path": os.path.relpath(path)}
            if name in packages:
                require(packages[name]["source"] == spec,
                        f"Conflicting sources for {name} via {' -> '.join(stack)}")
                continue
            item = packages[name] = {"source": spec, "dependencies": []}
            if "git" in spec:
                item["commit"] = resolve_git(name, spec, previous.get(name, {}), refresh, frozen)
                continue
            actual, version = identity(path)
            require(actual == name, f"{path}: expected {name}, found {actual}")
            item["version"] = version
            item["module_sha256"] = hashlib.sha256((path / MODULE).read_bytes()).hexdigest()
            if (path / MANIFEST).is_file():
                child = manifest((path / MANIFEST).read_text())
                require(child["package"]["name"] == name, f"Package name mismatch in {path}")
                require(not version or version == child["package"]["version"],
                        f"Version mismatch in {path}")
                item["version"] = child["package"]["version"]
                item["dependencies"] = visit(path, child, stack + [name])
        return sorted(deps)

    lock["dependencies"] = visit(Path.cwd(), data, [root])
    return lock


def render(lock):
    package = lock["package"]
    original = MODULE.read_text() if MODULE.exists() else (
        f'module(name = {quoted(package["name"])}, version = {quoted(package["version"])})\n')
    lines = original.splitlines(keepends=True)
    starts = [i for i, s in enumerate(lines) if s.strip() == START]
    ends = [i for i, s in enumerate(lines) if s.strip() == END]
    require(not starts and not ends or len(starts) == len(ends) == 1 and starts[0] < ends[0],
            "Malformed rpack markers in MODULE.bazel")
    if starts:
        before, after = "".join(lines[:starts[0]]), "".join(lines[ends[0] + 1:])
    else:
        before, after = original.rstrip("\n") + "\n\n", ""
    managed = set(lock["packages"]) | {"rattlex"}
    found = False
    tool_dep = tool_override = False
    for func, fields in calls(before + after, MODULE):
        if func == "module":
            found = True
            require(fields.get("name") == package["name"] and
                    fields.get("version", package["version"]) == package["version"],
                    "MODULE.bazel and rattle.toml disagree on the project name or version")
        if func == "bazel_dep" or func.endswith("_override"):
            name = fields.get("name") or fields.get("module_name")
            if name == "rattlex":
                if func == "bazel_dep":
                    require(not tool_dep, "Duplicate rattlex declaration")
                    tool_dep = True
                else:
                    require(not tool_override and func == "local_path_override"
                            and isinstance(fields.get("path"), str)
                            and Path(fields["path"]).resolve() == Path(lock["toolchain"]["path"]).resolve(),
                            "Existing @rattlex override conflicts with [toolchain].path")
                    tool_override = True
                continue
            require(name not in managed, f"{name} already configured outside the rpack block. Review it first.")
    require(found, "Expected module(name=...) in MODULE.bazel")
    body = [START]
    for name in ["rattlex"] + sorted(lock["packages"]):
        item = lock["packages"].get(name)
        if (name == "rattlex" and not tool_dep) or name in lock["dependencies"]:
            body.append(f'bazel_dep(name = "{name}")')
        if name == "rattlex" and tool_override:
            continue
        if item and "commit" in item:
            body.append(f'git_override(module_name = "{name}", remote = {quoted(item["source"]["git"])}, '
                        f'commit = "{item["commit"]}")')
        else:
            path = item["source"]["path"] if item else lock["toolchain"]["path"]
            body.append(f'local_path_override(module_name = "{name}", path = {quoted(path)})')
    return before + "\n".join(body + [END, ""]) + after


def tree(lock):
    print(lock["package"]["name"])
    print("  rattlex @", lock["toolchain"]["path"])
    def walk(names, depth):
        for name in names:
            item = lock["packages"][name]
            print("  " * depth + name, "@", item.get("commit") or item["source"]["path"])
            walk(item["dependencies"], depth + 1)
    walk(lock["dependencies"], 1)


def edit(text, args):
    data = manifest(text)
    name = name_of(args.name)
    deps = data.get("dependencies", {})
    if args.command == "add":
        require(name not in deps, f"{name} already declared")
        spec = {k: getattr(args, k) for k in ("path", "git", "tag", "commit") if getattr(args, k)}
        validate(name, spec)
        line = name + " = { " + ", ".join(f"{k} = {quoted(v)}" for k, v in spec.items()) + " }\n"
        header = re.search(r"(?m)^\[dependencies\][ \t]*(?:#.*)?$", text)
        if header:
            result = text[:header.end()] + "\n" + line.rstrip() + text[header.end():]
        else:
            result = text.rstrip() + "\n\n[dependencies]\n" + line
        deps[name] = spec
    else:
        require(name in deps, f"Unknown dependency {name}")
        result = re.sub(r"(?m)^" + re.escape(name) + r"[ \t]*=[ \t]*\{[^\n]*\}[ \t]*\n?", "", text)
        del deps[name]
    data["dependencies"] = deps
    require(manifest(result) == data, "Edit this dependency manually in rattle.toml")
    return result


def run(args):
    cmd = args.command
    if cmd == "init":
        require(not MANIFEST.exists(), "rattle.toml already exists")
        if MODULE.exists():
            name, version = identity(Path.cwd())
            if not args.toolchain:
                for func, fields in calls(MODULE.read_text(), MODULE):
                    if func == "local_path_override" and fields.get("module_name") == "rattlex":
                        args.toolchain = fields.get("path")
        else:
            name, version = Path.cwd().name.lower().replace("-", "_"), ""
        name = name_of(args.name or name)
        require(name != "rattlex", "Choose a project name other than rattlex")
        args.toolchain = args.toolchain or "../rattlex/rattlex"
        text = (f'[package]\nname = "{name}"\nversion = {quoted(version or "0.1.0")}\n\n'
                f'[toolchain]\npath = {quoted(args.toolchain)}\n\n[dependencies]\n')
        manifest(text)
        write(MANIFEST, text)
        print("Created rattle.toml. Check the toolchain path, then run rpack install.")
        return
    require(MANIFEST.is_file(), "Run rpack init in the project root first")
    text = MANIFEST.read_text()
    if cmd in ("add", "remove"):
        text = edit(text, args)
    frozen = cmd in ("check", "tree") or getattr(args, "locked", False)
    old = json.loads(LOCK.read_text()) if LOCK.exists() else {}
    require(isinstance(old, dict) and isinstance(old.get("packages", {}), dict)
            and all(isinstance(v, dict) for v in old.get("packages", {}).values()),
            "Invalid rattle.lock")
    lock = resolve(manifest(text), old.get("packages", {}), cmd == "update", frozen)
    module = render(lock)
    if frozen:
        require(old == lock, "Missing or stale rattle.lock. Run rpack install.")
    if cmd in ("check", "tree"):
        require(MODULE.exists() and MODULE.read_text() == module,
                "Missing or stale MODULE.bazel. Run rpack install.")
        if cmd == "tree":
            return tree(lock)
        print("Manifest, lock and Bazel declarations agree.")
        return
    for path in (MANIFEST, LOCK, MODULE):
        require(not path.is_symlink() and (not path.exists() or path.is_file()),
                f"Refusing to replace {path}")
    if cmd in ("add", "remove"):
        write(MANIFEST, text)
    if not frozen:
        write(LOCK, json.dumps(lock, sort_keys=True, indent=2) + "\n")
    write(MODULE, module)
    print(f"Configured @rattlex and {len(lock['packages'])} dependencies. Bazel fetches Git sources on build.")


def main():
    parser = argparse.ArgumentParser(prog="rpack", description=__doc__)
    parser.add_argument("--version", action="version", version="rpack " + VERSION)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create rattle.toml")
    init.add_argument("--name")
    init.add_argument("--toolchain", help="path to the Rattlex Bazel module")
    add = commands.add_parser("add", help="add a local module or an HTTPS Git dependency")
    add.add_argument("name")
    source = add.add_mutually_exclusive_group(required=True)
    source.add_argument("--path")
    source.add_argument("--git")
    add.add_argument("--tag")
    add.add_argument("--commit")
    commands.add_parser("remove", help="remove a direct dependency").add_argument("name")
    commands.add_parser("install", help="resolve and generate Bazel overrides").add_argument(
        "--locked", action="store_true", help="require an existing, current lockfile")
    commands.add_parser("update", help="resolve every Git tag again")
    commands.add_parser("check", help="verify declarations offline")
    commands.add_parser("tree", help="show the locked graph")
    try:
        run(parser.parse_args())
    except (ValueError, OSError, SyntaxError, subprocess.TimeoutExpired, RecursionError) as error:
        parser.exit(1, f"rpack: {error}\n")


if __name__ == "__main__":
    main()
