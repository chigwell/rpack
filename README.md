# rpack

A small dependency manager for Bazel projects using [chigwell/rattlex](https://github.com/chigwell/rattlex).
Use a local Rattlex installation, local libraries and HTTPS Git repositories. No central package index is required.

## Install

Choose one distribution. The command is `rpack` in all five.

| Distribution | Install |
| --- | --- |
| [PyPI](https://pypi.org/project/rpack/) | `python3 -m pip install rpack` in a virtual environment |
| [npm](https://www.npmjs.com/package/rattlex-manager) | `npm install -g rattlex-manager` |
| [Cargo](https://crates.io/crates/rattlex-manager) | `cargo install rattlex-manager` |
| [Homebrew](https://github.com/chigwell/homebrew-tap) | `brew install chigwell/tap/rpack` |
| [Docker](https://hub.docker.com/r/rattlex/rpack) | `docker run --rm rattlex/rpack:0.1.0 --help` |

The pip, npm and Cargo packages require Python 3.11 or later. The npm and Cargo
launchers look for `python3` on PATH. Homebrew supplies Python. Docker includes
Python and Git. See the [Docker mount example](https://github.com/chigwell/rpack/blob/main/PACKAGING.md)
for working with a project directory.

## Quick start

Install the [Rattlex toolchain](https://github.com/chigwell/rattlex#install-a-release) separately.
For an app next to the default release installation, run these commands from the app root.

```sh
rpack init --name demo --toolchain ../rattlex/rattlex
rpack install
rpack check
rpack tree
```

The path must point to the **inner** directory containing the Rattlex `MODULE.bazel`.
For a checkout at `../rattle`, use `--toolchain ../rattle/rattlex`. A source-only
checkout works for dependency management. Compilation requires the matching compiler,
Bazel and a supported Linux x86-64 environment with AVX2.

## Dependencies

For example, to include an existing sibling Bazel library named `my_lib`, run
`rpack add my_lib --path ../my_lib`. To pin a Git dependency by tag, run

```sh
rpack add bazel_skylib --git https://github.com/bazelbuild/bazel-skylib.git --tag 1.9.0
rpack tree
rpack install --locked
rpack remove bazel_skylib
```

Use `--commit` with a full lowercase 40-digit SHA instead of `--tag` for an exact revision.
The dependency name must match its Bazel module. Tags support exact X.Y.Z and vX.Y.Z.
URLs must use HTTPS and contain no credentials. Git is needed for tag resolution.
Review dependencies before building. Bazel can execute third-party code.

The editable project manifest is `rattle.toml`. For example, a project with a local library uses

```toml
[package]
name = "demo"
version = "0.1.0"

[toolchain]
path = "../rattlex/rattlex"

[dependencies]
my_lib = { path = "../my_lib" }
```

Commit `rattle.toml`, `rattle.lock` and `MODULE.bazel`. Rpack preserves the text outside
its marked block, reuses matching explicit Rattlex settings and rejects conflicting overrides.
Run commands from the root. Keep existing user declarations outside the managed block.
For external projects, use `@rattlex//bazel:rules.bzl` and `@rattlex//library/std`.

- `install` resolves new tags once and generates Bazel declarations. Bazel fetches Git sources at build time.
- `install --locked` regenerates the Bazel block offline only if the lock matches the inputs.
- `update` checks the existing tag names again. Review SHA changes before committing.
- `tree` shows direct and transitive local manifest dependencies. The root controls the toolchain.
- `check` validates local metadata and generated declarations offline.
- `remove NAME` edits the single-line entries created by `add`. Edit other TOML layouts manually.

## Scope of 0.1.0

Local modules must expose a literal `module(name = ...)` declaration. Rpack checks names,
local manifest versions, cycles and conflicting sources. Local paths remain editable.
The JSON lock records module-file hashes and exact Git pins. It does not snapshot local
sources or the compiler binary. Bazel handles dependencies internal to Git modules and
maintains its separate `MODULE.bazel.lock`. Use the same relative directory layout on CI.
Version ranges, a compiler downloader and a private registry are outside this first release.
