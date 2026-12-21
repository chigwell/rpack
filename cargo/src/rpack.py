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

VERSION = "0.2.0"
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
    return module_identity(path.read_text(), path)


def module_identity(text, path, dependencies=()):
    declarations = list(calls(text, path))
    require(not any(func == "bazel_dep" and data.get("name") == "rattle"
                    for func, data in declarations),
            f"{path} references the old @rattle module. Migrate it to @rattlex first.")
    declared = {d.get("name") for func, d in declarations
                if func == "bazel_dep" and not d.get("dev_dependency")}
    missing = set(dependencies) - declared
    require(not missing, f"{path}: missing bazel_dep for {', '.join(sorted(missing))}. "
            "Run rpack install in the package and commit MODULE.bazel.")
    modules = [data for func, data in declarations if func == "module"]
    require(len(modules) == 1, f"Expected one module(name=...) in {path}")
    data = modules[0]
    version = data.get("version", "")
    require(isinstance(version, str), f"Invalid module version in {path}")
    return name_of(data.get("name")), version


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
    require(set(spec) in ({"git", "tag"}, {"git", "commit"}, {"git", "version"}),
            f"{name}: specify path or git with exactly one tag, commit or version")
    require(re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/[A-Za-z0-9_./-]+", spec["git"])
            and not {".", ".."}.intersection(spec["git"].split("/")),
            f"{name}: use an HTTPS Git URL without credentials")
    if "version" in spec:
        constraints(spec["version"])
    elif "tag" in spec:
        require(re.fullmatch("v?" + SEMVER, spec["tag"]), f"{name}: expected a tag like v1.2.3")
    else:
        require(re.fullmatch(SHA, spec["commit"]), f"{name}: expected a full Git SHA")


def number(version):
    return tuple(map(int, version.split(".")))


def constraints(expression):
    """Normalize one stable version requirement into intersecting comparisons."""
    if re.fullmatch(r"[~^]" + SEMVER, expression):
        low = number(expression[1:])
        # Caret preserves the first nonzero component, including 0.0.x.
        i = 1 if expression.startswith("~") else next((i for i, n in enumerate(low) if n), 2)
        high = low[:i] + (low[i] + 1,) + (0,) * (2 - i)
        return [(">=", low), ("<", high)]
    result = []
    for part in expression.split(","):
        match = re.fullmatch(r"(>=|<=|=|>|<)?\s*(" + SEMVER + ")", part.strip())
        require(match, "Expected X.Y.Z, ^X.Y.Z, ~X.Y.Z or comparisons such as >=1.2.0,<2.0.0")
        result.append((match[1] or "=", number(match[2])))
    return result


def matches(version, tests):
    value = number(version)
    return all({"=": value == bound, ">": value > bound, "<": value < bound,
                ">=": value >= bound, "<=": value <= bound}[op] for op, bound in tests)


METADATA_LIMIT = 1024 * 1024


def limit_git_files():
    # The CLI is single-threaded. Bound pack and output file sizes even if
    # the server ignores blob filters. Metadata has a smaller limit below.
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    cap = 64 * METADATA_LIMIT
    if soft == resource.RLIM_INFINITY or soft > cap:
        resource.setrlimit(resource.RLIMIT_FSIZE, (cap, hard))


def git(folder, *args, limit=8 * METADATA_LIMIT):
    # Isolate Git from the user's config, URL rewrites, credential helpers and project hooks.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP",
                                     "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO") if k in os.environ}
    env.update(HOME=folder, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0", GIT_CEILING_DIRECTORIES=os.path.dirname(folder))
    cmd = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "http.followRedirects=false",
           "-c", "fetch.unpackLimit=1", *args]
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(cmd, env=env, cwd=folder, timeout=45, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.DEVNULL,
                                preexec_fn=limit_git_files if os.name == "posix" else None)
        require(result.returncode == 0,
                f"Git {args[0]} failed. Check the public HTTPS repository, tag or commit.")
        output.seek(0)
        data = output.read(limit + 1)
        require(len(data) <= limit, "Git response exceeds the size limit")
        return data


def remote_tags(url):
    with tempfile.TemporaryDirectory() as folder:
        data = git(folder, "ls-remote", "--tags", url)
    # An annotated tag's peeled commit takes precedence over the tag object.
    refs = {}
    for line in data.splitlines():
        match = re.fullmatch(rb"([a-f0-9]{40})\s+refs/tags/(v?[0-9.]+)(\^\{\})?", line)
        if match:
            tag = match[2].decode()
            if re.fullmatch("v?" + SEMVER, tag) and (match[3] or tag not in refs):
                refs[tag] = match[1].decode()
    return refs


def git_files(url, commit):
    """Fetch trees and read regular metadata blobs by object id. No checkout or evaluation."""
    with tempfile.TemporaryDirectory() as folder:
        git(folder, "init", "-q", "--bare", "--template=")
        git(folder, "remote", "add", "origin", url)
        git(folder, "fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules",
            "--filter=blob:none", "origin", commit)
        require(git(folder, "rev-parse", "--verify", commit + "^{commit}").strip() == commit.encode(),
                "Expected a commit SHA, not a tag or tree object")
        entries = git(folder, "ls-tree", commit, "--", MODULE.name, MANIFEST.name)
        files = {}
        for line in entries.decode("ascii").splitlines():
            mode, kind, oid, filename = line.split()
            require(kind == "blob" and mode in ("100644", "100755"),
                    f"{filename} must be a regular file")
            require(int(git(folder, "cat-file", "-s", oid)) <= METADATA_LIMIT,
                    f"{filename} is larger than 1 MiB")
            files[filename] = git(folder, "cat-file", "blob", oid, limit=METADATA_LIMIT)
        return files


def package_metadata(name, files, location, *, remote=False):
    require(MODULE.name in files, f"{location}: missing {MODULE}")
    module = files[MODULE.name]
    child = manifest(files[MANIFEST.name].decode("utf-8")) if MANIFEST.name in files else {}
    deps = child.get("dependencies", {})
    actual, version = module_identity(module.decode("utf-8"), str(location) + "/" + MODULE.name,
                                      deps if remote else ())
    require(actual == name, f"{location}: expected {name}, found {actual}")
    if child:
        require(child["package"]["name"] == name, f"Package name mismatch in {location}")
        require(not version or version == child["package"]["version"], f"Version mismatch in {location}")
        version = child["package"]["version"]
    return dict(version=version, module_sha256=hashlib.sha256(module).hexdigest(), requires=deps)


class Conflict(ValueError):
    """A different version might satisfy the graph. Transport and metadata errors stay fatal."""


def git_request(requested):
    tests, tags, commits = [], set(), set()
    for spec in requested.values():
        if "version" in spec:
            tests.extend(constraints(spec["version"]))
        elif "tag" in spec:
            tags.add(spec["tag"])
        else:
            commits.add(spec["commit"])
    return tests, tags, commits


def accepts(item, requirements):
    tests, tags, commits = requirements
    return (all(item["commit"] == commit for commit in commits)
            and tags.issubset(item["tags"])
            and (not tests or bool(item["tags"]) and matches(item["version"], tests)))


def validate_pin(name, item):
    valid = (isinstance(item.get("commit"), str) and re.fullmatch(SHA, item["commit"])
             and isinstance(item.get("module_sha256"), str)
             and re.fullmatch("[a-f0-9]{64}", item["module_sha256"])
             and isinstance(item.get("requires"), dict)
             and isinstance(item.get("version"), str) and item["version"].isprintable()
             and isinstance(item.get("tags"), list)
             and all(isinstance(t, str) and re.fullmatch("v?" + SEMVER, t)
                     and t.removeprefix("v") == item["version"] for t in item["tags"])
             and item["tags"] == sorted(set(item["tags"])))
    require(valid, f"Invalid lock for {name}. Run rpack update to refresh the lock.")


def version_error(name, requests):
    detail = ", ".join(f"{parent} requires {spec.get('tag') or spec.get('version') or spec.get('commit')}"
                       for parent, spec in sorted(requests.items()))
    return Conflict(f"No compatible revision for {name} ({detail})")


class Resolver:
    """Search compatible assignments while caching Git I/O across alternatives."""

    def __init__(self, previous, refresh, frozen):
        self.previous = previous
        self.refresh = refresh
        self.frozen = frozen
        self.refs = {}
        self.metadata = {}
        self.attempts = 0

    def candidates(self, name, requested):
        source = next(iter(requested.values()))
        if "path" in source:
            path = Path(source["path"])
            files = {p.name: p.read_bytes() for p in (path / MODULE, path / MANIFEST) if p.is_file()}
            yield dict(source=source, **package_metadata(name, files, path))
            return

        url = source["git"]
        previous = self.previous.get(name, {})
        requirements = git_request(requested)
        locked_choice = None
        if not self.refresh and previous.get("source") == {"git": url}:
            validate_pin(name, previous)
            if accepts(previous, requirements):
                locked_choice = previous["commit"], previous["tags"]
                yield {key: previous[key] for key in ("source", "commit", "version", "tags",
                                                      "module_sha256", "requires")}
                if any("tag" in spec for spec in requested.values()):
                    # An exact tag is immutable until an explicit update.
                    return
        if self.frozen:
            return

        revisions = self.revisions(url, requirements)
        prior = previous.get("source")
        if not self.refresh and prior in requested.values() and "tag" in prior:
            # Upgrade a format-1 lock at its original SHA even if the tag moved.
            commit = previous.get("commit")
            require(isinstance(commit, str) and re.fullmatch(SHA, commit), f"Invalid lock for {name}")
            revisions = [(commit, [prior["tag"]])]

        for commit, tags in revisions:
            if (commit, tags) == locked_choice:
                continue
            key = (name, url, commit)
            if key not in self.metadata:
                try:
                    files = git_files(url, commit)
                    self.metadata[key] = package_metadata(name, files, name, remote=True)
                except ValueError as exc:
                    raise ValueError(f"{name}@{commit}: {exc}") from exc
            item = dict(self.metadata[key], source={"git": url}, commit=commit, tags=tags)
            if tags:
                version = tags[0].removeprefix("v")
                require(not item["version"] or item["version"] == version,
                        f"{name}: tag {tags[0]} disagrees with declared version {item['version']}")
                item["version"] = version
            if accepts(item, requirements):
                yield item

    def revisions(self, url, requirements):
        tests, tags, commits = requirements
        if len(commits) > 1:
            return
        if not tests and not tags:
            # A commit pin works even when there are no tags. If a later edge adds
            # a range, backtrack here and check the tags on the same commit.
            yield next(iter(commits)), []
        if url not in self.refs:
            self.refs[url] = remote_tags(url)
        grouped = {}
        for tag, sha in self.refs[url].items():
            if not commits or sha in commits:
                version = tag.removeprefix("v")
                grouped.setdefault(version, {}).setdefault(sha, []).append(tag)
        for version in sorted(grouped, key=number, reverse=True):
            if not matches(version, tests):
                continue
            options = grouped[version]
            require(tags or len(options) == 1,
                    f"Tags {version} and v{version} point to different commits. "
                    "Choose an exact tag or commit.")
            for sha, aliases in options.items():
                if tags.issubset(aliases):
                    yield sha, sorted(aliases)

    def solve(self, root, edges, selected):
        # One revision per Bazel module. Recheck earlier choices when a new
        # incoming edge adds another constraint (including in diamonds).
        demands = {}
        for parent, deps in edges.items():
            for name, spec in sorted(deps.items()):
                demands.setdefault(name, {})[parent] = spec
        check_cycles(root, edges)
        for name, requests in demands.items():
            if len({(d.get("path"), d.get("git")) for d in requests.values()}) != 1:
                raise Conflict(f"Conflicting sources for {name} via {', '.join(requests)}")
            if name in selected and "commit" in selected[name]:
                if not accepts(selected[name], git_request(requests)):
                    raise version_error(name, requests)

        name = next((n for n in demands if n not in selected), None)
        if name is None:
            return {n: locked_item(item, demands[n]) for n, item in selected.items()}

        require(len(demands) <= 256, "Resolution exceeds 256 modules")
        last_error = None
        for item in self.candidates(name, demands[name]):
            self.attempts += 1
            require(self.attempts <= 1024, "Too many version choices. Pin more dependencies.")
            deps = normalize(item["requires"], item["source"].get("path"), name)
            try:
                return self.solve(root, {**edges, name: deps}, {**selected, name: item})
            except Conflict as exc:
                last_error = exc
        if last_error:
            raise last_error
        if self.frozen:
            raise Conflict(f"Missing or stale lock for {name}. Run rpack install.")
        raise version_error(name, demands[name])


def normalize(dependencies, folder, parent):
    result = {}
    for name, spec in dependencies.items():
        validate(name, spec)
        if "path" in spec:
            require(folder is not None, f"{parent}: Git packages cannot use local paths ({name})")
            spec = {"path": os.path.relpath((Path(folder) / spec["path"]).resolve())}
        result[name] = spec
    return result


def check_cycles(root, edges):
    seen = set()

    def visit(name, stack):
        if name in stack:
            raise Conflict("Cycle: " + " -> ".join(stack + [name]))
        if name not in seen:
            seen.add(name)
            for child in edges.get(name, {}):
                visit(child, stack + [name])

    visit(root, [])


def locked_item(item, requests):
    result = dict(item, dependencies=sorted(item["requires"]))
    if "commit" in item:
        result["requested_by"] = {parent: {k: v for k, v in spec.items() if k != "git"}
                                  for parent, spec in requests.items()}
    else:
        del result["requires"]
    return result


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
    deps = normalize(data.get("dependencies", {}), Path.cwd(), root)
    packages = Resolver(previous, refresh, frozen).solve(root, {root: deps}, {})
    return {
        "format": 2 if any("commit" in item for item in packages.values()) else 1,
        "package": data["package"],
        "toolchain": {"path": tool, "module_sha256": digest},
        "packages": packages,
        "dependencies": sorted(deps),
    }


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
    shown = set()

    def walk(names, depth):
        for name in names:
            item = lock["packages"][name]
            target = item.get("commit") or item["source"]["path"]
            if "commit" in item and item["version"]:
                target = item["version"] + " " + target
            print("  " * depth + name, "@", target)
            if name not in shown:
                shown.add(name)
                walk(item["dependencies"], depth + 1)
    walk(lock["dependencies"], 1)


def edit(text, args):
    data = manifest(text)
    name = name_of(args.name)
    deps = data.get("dependencies", {})
    if args.command == "add":
        require(name not in deps, f"{name} already declared")
        spec = {k: getattr(args, k) for k in ("path", "git", "tag", "commit", "version") if getattr(args, k)}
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
    require(isinstance(old, dict) and (not old or old.get("format") in (1, 2))
            and isinstance(old.get("packages", {}), dict)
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
    print(f"Configured @rattlex and {len(lock['packages'])} dependencies. Bazel fetches the pinned sources on build.")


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
    add.add_argument("--version", help="stable X.Y.Z, ^X.Y.Z, ~X.Y.Z or comma-separated comparisons")
    commands.add_parser("remove", help="remove a direct dependency").add_argument("name")
    commands.add_parser("install", help="resolve and generate Bazel overrides").add_argument(
        "--locked", action="store_true", help="require an existing, current lockfile")
    commands.add_parser("update", help="refresh Git tags and choose the newest compatible versions")
    commands.add_parser("check", help="verify declarations offline")
    commands.add_parser("tree", help="show the locked graph")
    try:
        run(parser.parse_args())
    except (ValueError, OSError, SyntaxError, subprocess.TimeoutExpired, RecursionError) as error:
        parser.exit(1, f"rpack: {error}\n")


if __name__ == "__main__":
    main()
