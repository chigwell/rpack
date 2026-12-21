"""Refresh the vendored CLI and package READMEs from their canonical sources."""
from pathlib import Path
import json
import shutil
import tomllib

root = Path(__file__).resolve().parents[1]
source = root / "src/rattle_pack/cli.py"
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
assert json.loads((root / "npm/package.json").read_text())["version"] == version
assert tomllib.loads((root / "cargo/Cargo.toml").read_text())["package"]["version"] == version
assert f'VERSION = "{version}"' in source.read_text()
for folder, filename in [("npm", "bin/rpack.py"), ("cargo", "src/rpack.py")]:
    shutil.copyfile(source, root / folder / filename)
    shutil.copyfile(root / "README.md", root / folder / "README.md")
