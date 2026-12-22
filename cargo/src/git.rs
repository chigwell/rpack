//! Fetch only regular metadata blobs. Never check out or execute package code.
use crate::{MANIFEST, MODULE};
use anyhow::{ensure, Result};
use std::{
    collections::BTreeMap,
    env,
    io::{Read, Seek},
    path::Path,
    process::{Command, Stdio},
    time::Duration,
};
use wait_timeout::ChildExt;

const MIB: u64 = 1024 * 1024;

#[cfg(unix)]
fn limit_files(command: &mut Command) {
    use std::os::unix::process::CommandExt;
    // SAFETY: the child only calls getrlimit and setrlimit before exec.
    unsafe {
        command.pre_exec(|| {
            let mut limit = libc::rlimit {
                rlim_cur: 0,
                rlim_max: 0,
            };
            if libc::getrlimit(libc::RLIMIT_FSIZE, &mut limit) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            limit.rlim_cur = limit.rlim_cur.min(64 * MIB as libc::rlim_t);
            if libc::setrlimit(libc::RLIMIT_FSIZE, &limit) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
}

fn run(dir: &Path, args: &[&str]) -> Result<String> {
    let mut out = tempfile::tempfile()?;
    let mut cmd = Command::new("git");
    cmd.env_clear();
    for key in [
        "PATH",
        "SYSTEMROOT",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "GIT_SSL_CAINFO",
    ] {
        if let Some(value) = env::var_os(key) {
            cmd.env(key, value);
        }
    }
    let null = if cfg!(windows) { "NUL" } else { "/dev/null" };
    cmd.current_dir(dir)
        .env("HOME", dir)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", null)
        .env("GIT_ALLOW_PROTOCOL", "https")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_CEILING_DIRECTORIES", dir.parent().unwrap())
        .args([
            "-c",
            &format!("core.hooksPath={null}"),
            "-c",
            "http.followRedirects=false",
            "-c",
            "fetch.unpackLimit=1",
        ])
        .args(args)
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(out.try_clone()?);
    #[cfg(unix)]
    limit_files(&mut cmd);
    let mut child = cmd.spawn()?;
    let Some(status) = child.wait_timeout(Duration::from_secs(45))? else {
        let _ = child.kill();
        child.wait()?;
        anyhow::bail!("Git {} timed out", args[0]);
    };
    ensure!(
        status.success(),
        "Git {} failed. Check the public HTTPS repository, tag or commit.",
        args[0]
    );
    let limit = if args.starts_with(&["cat-file", "blob"]) {
        MIB
    } else {
        8 * MIB
    };
    ensure!(
        out.metadata()?.len() <= limit,
        "Git response exceeds the size limit"
    );
    out.rewind()?;
    let mut data = Vec::new();
    out.take(limit + 1).read_to_end(&mut data)?;
    ensure!(
        data.len() as u64 <= limit,
        "Git response exceeds the size limit"
    );
    if args[0] == "ls-remote" {
        Ok(String::from_utf8_lossy(&data).into_owned())
    } else {
        Ok(String::from_utf8(data)?)
    }
}

pub fn tags(url: &str) -> Result<BTreeMap<String, String>> {
    let tmp = tempfile::tempdir()?;
    let mut tags = BTreeMap::new();
    for line in run(tmp.path(), &["ls-remote", "--tags", url])?.lines() {
        let mut fields = line.split_ascii_whitespace();
        let Some((sha, reference)) = fields.next().zip(fields.next()) else {
            continue;
        };
        let Some(raw) = reference.strip_prefix("refs/tags/") else {
            continue;
        };
        let tag = raw.strip_suffix("^{}").unwrap_or(raw);
        if crate::valid_hex(sha, 40)
            && crate::tag_version(tag).is_some()
            && (raw != tag || !tags.contains_key(tag))
        {
            tags.insert(tag.to_owned(), sha.to_owned());
        }
    }
    Ok(tags)
}

pub fn files(url: &str, sha: &str) -> Result<BTreeMap<String, String>> {
    let tmp = tempfile::tempdir()?;
    let git = |args: &[&str]| run(tmp.path(), args);
    git(&["init", "-q", "--bare", "--template="])?;
    git(&["remote", "add", "origin", url])?;
    git(&[
        "fetch",
        "--quiet",
        "--depth=1",
        "--no-tags",
        "--no-recurse-submodules",
        "--filter=blob:none",
        "origin",
        sha,
    ])?;
    ensure!(
        git(&["rev-parse", "--verify", &format!("{sha}^{{commit}}")])?.trim() == sha,
        "Expected a commit SHA, not a tag or tree object"
    );
    let mut files = BTreeMap::new();
    for line in git(&["ls-tree", sha, "--", MODULE, MANIFEST])?.lines() {
        let fields = line.split_ascii_whitespace().collect::<Vec<_>>();
        let [mode, kind, oid, name] = fields.as_slice() else {
            anyhow::bail!("Invalid Git tree")
        };
        ensure!(
            *kind == "blob" && matches!(*mode, "100644" | "100755") && crate::valid_hex(oid, 40),
            "{name} must be a regular file"
        );
        ensure!(
            git(&["cat-file", "-s", oid])?.trim().parse::<u64>()? <= MIB,
            "{name} is larger than 1 MiB"
        );
        files.insert(name.to_string(), git(&["cat-file", "blob", oid])?);
    }
    Ok(files)
}
