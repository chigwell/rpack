"""End-to-end test with annotated tags and a read-only loopback Git server.

Run with python3 tests/https_git.py. Add --bazel to also load the generated
dependency graph with Bazel. The test uses no public repositories or credentials.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
from urllib.parse import urlsplit


CLI = Path(__file__).resolve().parents[1] / "src/rattle_pack/cli.py"


class GitHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if not (url.path.endswith("/info/refs") or url.path.endswith("/git-upload-pack")):
            return self.send_error(404)
        size = int(self.headers.get("Content-Length", 0))
        result = subprocess.check_output(
            ["git", "http-backend"],
            input=self.rfile.read(size),
            env=dict(os.environ, GIT_PROJECT_ROOT=str(self.server.projects),
                     GIT_HTTP_EXPORT_ALL="1", REQUEST_METHOD=self.command, PATH_INFO=url.path,
                     QUERY_STRING=url.query, HTTP_GIT_PROTOCOL=self.headers.get("Git-Protocol", ""),
                     CONTENT_TYPE=self.headers.get("Content-Type", ""), CONTENT_LENGTH=str(size)),
        )
        headers, body = result.split(b"\r\n\r\n", 1)
        self.send_response(200)
        for line in headers.decode().splitlines():
            key, value = line.split(": ", 1)
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


def publish(root, base, name, version, requirement=None):
    folder = root / f"{name}.git"

    def git(*args):
        return subprocess.check_output(["git", "-C", folder, "-c", "user.name=Test",
                                        "-c", "user.email=test@example.invalid", *args], text=True).strip()

    if not folder.exists():
        folder.mkdir()
        git("init", "--quiet", "--template=")
        git("config", "uploadpack.allowFilter", "true")
    module = f'module(name = "{name}", version = "{version}")\n'
    manifest = f'[package]\nname = "{name}"\nversion = "{version}"\n'
    deps = []
    if requirement:
        module += 'bazel_dep(name = "shared")\n'
        manifest += (f'[dependencies]\nshared = {{git = "{base}/shared.git", '
                     f'version = "{requirement}"}}\n')
        deps.append("@shared//:shared")
    (folder / "MODULE.bazel").write_text(module)
    (folder / "rattle.toml").write_text(manifest)
    (folder / "BUILD.bazel").write_text(
        f'filegroup(name = "{name}", srcs = {deps!r}, visibility = ["//visibility:public"])\n')
    git("add", ".")
    git("commit", "--quiet", "-m", version)
    git("tag", "-a", "v" + version, "-m", version)
    return git("rev-parse", "HEAD")


def exercise(root, with_bazel):
    app = root / "app"
    app.mkdir()
    tool = root / "rattlex/rattlex"
    tool.mkdir(parents=True)
    (tool / "MODULE.bazel").write_text('module(name = "rattlex")\n')
    (app / "BUILD.bazel").write_text(
        'filegroup(name = "app", srcs = ["@left//:left", "@right//:right"])\n')
    cert = root / "server.pem"
    key = root / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", key, "-out", cert], check=True, stderr=subprocess.DEVNULL)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    env = dict(os.environ, GIT_SSL_CAINFO=str(cert))

    def rpack(*args):
        subprocess.run([sys.executable, "-I", CLI, *args], cwd=app, env=env, check=True, timeout=60)

    def locked():
        return json.loads((app / "rattle.lock").read_text())["packages"]["shared"]["commit"]

    rpack("init")
    with ThreadingHTTPServer(("127.0.0.1", 0), GitHandler) as server:
        server.projects = root / "repositories"
        server.projects.mkdir()
        server.socket = context.wrap_socket(server.socket, server_side=True)
        base = f"https://127.0.0.1:{server.server_port}"
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            older = publish(server.projects, base, "shared", "1.0.1")
            newer = publish(server.projects, base, "shared", "1.2.0")
            publish(server.projects, base, "left", "1.0.0", "^1.0.0")
            right = publish(server.projects, base, "right", "1.0.0", "~1.0.0")
            rpack("add", "left", "--git", base + "/left.git", "--tag", "v1.0.0")
            assert locked() == newer
            rpack("add", "right", "--git", base + "/right.git", "--commit", right)
            assert locked() == older
            latest = publish(server.projects, base, "shared", "1.0.2")
            rpack("install")
            assert locked() == older
            rpack("update")
            assert locked() == latest
            module = (app / "MODULE.bazel").read_text()
            assert module.count('git_override(module_name = "shared"') == 1
            assert 'bazel_dep(name = "shared")' not in module
            if with_bazel:
                subprocess.run(["bazel", "build", "--repo_env=GIT_SSL_CAINFO", "//:app"],
                               cwd=app, env=env, check=True)
        finally:
            server.shutdown()
    # Frozen operations must work even after the remotes disappear.
    (app / "MODULE.bazel").unlink()
    rpack("install", "--locked")
    assert (app / "MODULE.bazel").read_text() == module
    rpack("check")
    rpack("tree")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bazel", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp), args.bazel)
