# Local distribution builds

All channels install the same native Rust executable. Run it with Git on PATH for
remote dependencies. Cargo builds the npm package at install time, so npm install
scripts must be enabled. Python is used by the local test and packaging tools.
Use a single distribution at a time to avoid PATH conflicts.

| Channel | Package | Local install or test from this folder |
| --- | --- | --- |
| pip | rpack | `python3 -m pip install dist/rpack-0.3.0-*.whl` |
| npm | rattlex-manager | `npm install -g ./dist/rattlex-manager-0.3.0.tgz` |
| Cargo | rattlex-manager | `cargo install --path cargo --locked` |
| Homebrew | chigwell/tap/rpack | Review `brew/Formula/rpack.rb` using the local Python sdist |
| Docker | rattlex/rpack | `docker run --rm rattlex/rpack:0.3.0 --help` |

For Docker, mount both the project and toolchain with matching relative paths.
For example, from the parent of `app/` and `rattlex/` run

```sh
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD/app:/work/app" -v "$PWD/rattlex:/work/rattlex:ro" \
  -w /work/app rattlex/rpack:0.3.0 install
```

## Rebuild

Use stable Rust, Python 3.11+, Git, OpenSSL, uv, npm, Cargo and Docker Buildx. The HTTPS test uses temporary Git repositories on loopback. Add `--bazel` to that test to also build the resolved graph.

```sh
cargo build --locked --manifest-path cargo/Cargo.toml
cargo test --locked --manifest-path cargo/Cargo.toml
python3 -B -m unittest discover -s tests
python3 -B tests/https_git.py
python3 scripts/sync.py
uv build
python3 scripts/formula.py
(cd npm && npm pack --offline --pack-destination ../dist)
(cd cargo && cargo package --offline --allow-dirty)
cp cargo/target/package/rattlex-manager-0.3.0.crate dist/
docker buildx build --load -t rattlex/rpack:0.3.0 .
```

Before publishing, check versions, review the archive contents and test each distribution.
After uploading the exact sdist to PyPI, run `python3 scripts/formula.py --public`.
It verifies the PyPI digest and writes `dist/rpack.rb` for the public tap.
Do not publish the development formula with its local file URL.

## Local smoke test

From the repository root, run the following to use the existing Rattlex checkout
and test a local dependency without a network connection. Set TOOLCHAIN to the
absolute path of the inner Bazel module before running the example.

```sh
export TOOLCHAIN="$PWD/../rattle/rattlex"
export PATH="$PWD/cargo/target/debug:$PATH"
work=$(mktemp -d)
mkdir "$work/demo" "$work/helper"
echo 'module(name = "helper", version = "0.3.0")' > "$work/helper/MODULE.bazel"
cd "$work/demo"
rpack init --toolchain "$TOOLCHAIN"
rpack add helper --path ../helper
rpack check
rpack tree
rpack install --locked
```
