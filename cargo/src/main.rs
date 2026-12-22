//! Native rpack command. Git is invoked only for remote resolution.
mod bazel;
mod git;
mod resolver;

use anyhow::{ensure, Context, Result};
use clap::{Parser, Subcommand};
use regex::Regex;
use semver::{Version, VersionReq};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs,
    io::Write,
    path::Path,
    sync::LazyLock,
};

const MANIFEST: &str = "rattle.toml";
const LOCK: &str = "rattle.lock";
const MODULE: &str = "MODULE.bazel";
type Spec = BTreeMap<String, String>;
type Dependencies = BTreeMap<String, Spec>;

#[derive(Parser)]
#[command(
    name = "rpack",
    version,
    about = "Manage local and Git dependencies for Rattlex Bazel projects"
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Create rattle.toml
    Init {
        #[arg(long)]
        name: Option<String>,
        #[arg(long)]
        toolchain: Option<String>,
    },
    /// Add a local module or an HTTPS Git dependency
    Add {
        name: String,
        #[arg(long, required_unless_present = "git", conflicts_with = "git")]
        path: Option<String>,
        #[arg(long)]
        git: Option<String>,
        #[arg(long)]
        tag: Option<String>,
        #[arg(long)]
        commit: Option<String>,
        /// Stable X.Y.Z, ^X.Y.Z, ~X.Y.Z or comma-separated comparisons
        #[arg(long)]
        version: Option<String>,
    },
    /// Remove a direct dependency
    Remove { name: String },
    /// Resolve dependencies and generate Bazel overrides
    Install {
        #[arg(long)]
        locked: bool,
    },
    /// Refresh Git tags and choose the newest compatible versions
    Update,
    /// Verify declarations offline
    Check,
    /// Show the locked graph
    Tree,
}

fn valid_name(name: &str) -> Result<()> {
    ensure!(
        name.starts_with(|c: char| c.is_ascii_lowercase())
            && name
                .bytes()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_'),
        "Invalid module name. Use lowercase letters, digits and underscores."
    );
    Ok(())
}

fn valid_hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
}

fn quoted(text: &str) -> String {
    Value::String(text.to_owned()).to_string()
}
fn digest(text: &str) -> String {
    format!("{:x}", Sha256::digest(text.as_bytes()))
}

fn stable(text: &str) -> Option<Version> {
    Version::parse(text)
        .ok()
        .filter(|v| v.pre.is_empty() && v.build.is_empty())
}
fn tag_version(tag: &str) -> Option<Version> {
    stable(tag.strip_prefix('v').unwrap_or(tag))
}

fn requirements(expr: &str) -> Result<Vec<VersionReq>> {
    const EXPECT: &str = "Expected X.Y.Z, ^X.Y.Z, ~X.Y.Z or comparisons such as >=1.2.0,<2.0.0";
    if expr.starts_with(['^', '~']) {
        ensure!(stable(&expr[1..]).is_some(), "{EXPECT}");
        return Ok(vec![VersionReq::parse(expr)?]);
    }
    expr.split(',')
        .map(|s| {
            let s = s.trim();
            let (op, value) = [">=", "<=", ">", "<", "="]
                .into_iter()
                .find_map(|op| s.strip_prefix(op).map(|v| (op, v.trim())))
                .unwrap_or(("=", s));
            ensure!(stable(value).is_some(), "{EXPECT}");
            Ok(VersionReq::parse(&format!("{op}{value}"))?)
        })
        .collect()
}

fn validate(name: &str, spec: &Spec) -> Result<()> {
    static URL: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^https://[A-Za-z0-9.-]+(?::[0-9]+)?/[A-Za-z0-9_./-]+$").unwrap()
    });
    valid_name(name)?;
    ensure!(name != "rattlex", "Configure rattlex in [toolchain]");
    ensure!(
        spec.values().all(|s| !s.is_empty()),
        "{name}: expected a dependency table with nonempty strings"
    );
    if spec.len() == 1 && spec.contains_key("path") {
        return Ok(());
    }
    ensure!(
        spec.len() == 2
            && spec.contains_key("git")
            && ["version", "tag", "commit"]
                .iter()
                .any(|&k| spec.contains_key(k)),
        "{name}: specify path or git with exactly one tag, commit or version"
    );
    let url = &spec["git"];
    ensure!(
        URL.is_match(url) && !url.split('/').any(|s| matches!(s, "." | "..")),
        "{name}: use an HTTPS Git URL without credentials"
    );
    if let Some(value) = spec.get("version") {
        requirements(value)?;
    } else if let Some(tag) = spec.get("tag") {
        ensure!(
            tag_version(tag).is_some(),
            "{name}: expected a tag like v1.2.3"
        );
    } else {
        ensure!(
            valid_hex(&spec["commit"], 40),
            "{name}: expected a full Git SHA"
        );
    }
    Ok(())
}

fn manifest(text: &str) -> Result<Value> {
    let mut data: Value =
        toml::from_str(text).map_err(|_| anyhow::anyhow!("Invalid TOML in {MANIFEST}"))?;
    ensure!(data["package"].is_object(), "Missing [package]");
    if data.get("dependencies").is_none() {
        data["dependencies"] = json!({});
    }
    ensure!(data["dependencies"].is_object(), "Invalid [dependencies]");
    ensure!(
        data.get("toolchain").is_none_or(Value::is_object),
        "Invalid [toolchain]"
    );
    valid_name(data["package"]["name"].as_str().unwrap_or_default())?;
    ensure!(
        data["package"]["version"]
            .as_str()
            .and_then(stable)
            .is_some(),
        "Expected package.version X.Y.Z"
    );
    Ok(data)
}

fn dependencies(data: &Value) -> Result<Dependencies> {
    serde_json::from_value(data["dependencies"].clone())
        .map_err(|_| anyhow::anyhow!("Expected a dependency table with nonempty strings"))
}

fn edit(text: &str, cmd: &Command) -> Result<String> {
    let mut data = manifest(text)?;
    let deps = data["dependencies"].as_object_mut().unwrap();
    let result = match cmd {
        Command::Add {
            name,
            path,
            git,
            tag,
            commit,
            version,
        } => {
            valid_name(name)?;
            ensure!(!deps.contains_key(name), "{name} already declared");
            let fields = [
                ("path", path),
                ("git", git),
                ("tag", tag),
                ("commit", commit),
                ("version", version),
            ];
            let spec: Spec = fields
                .iter()
                .filter_map(|(k, v)| v.as_ref().map(|v| (k.to_string(), v.clone())))
                .collect();
            validate(name, &spec)?;
            let entries = fields
                .iter()
                .filter_map(|(k, v)| v.as_ref().map(|v| format!("{k} = {}", quoted(v))))
                .collect::<Vec<_>>();
            let line = format!("{name} = {{ {} }}", entries.join(", "));
            deps.insert(name.clone(), json!(spec));
            if let Some(header) = Regex::new(r"(?m)^\[dependencies\][ \t]*(?:#.*)?$")?.find(text) {
                let (a, b) = text.split_at(header.end());
                format!("{a}\n{line}{b}")
            } else {
                format!("{}\n\n[dependencies]\n{line}\n", text.trim_end())
            }
        }
        Command::Remove { name } => {
            valid_name(name)?;
            ensure!(deps.remove(name).is_some(), "Unknown dependency {name}");
            Regex::new(&format!(r"(?m)^{name}[ \t]*=[ \t]*\{{[^\n]*\}}[ \t]*\n?"))?
                .replace_all(text, "")
                .into_owned()
        }
        _ => unreachable!(),
    };
    ensure!(
        manifest(&result)? == data,
        "Edit this dependency manually in rattle.toml"
    );
    Ok(result)
}

fn writable(path: &Path) -> Result<()> {
    match path.symlink_metadata() {
        Ok(info) => ensure!(info.is_file(), "Refusing to replace {}", path.display()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.into()),
    }
    Ok(())
}
fn write(name: &str, text: &str) -> Result<()> {
    let path = Path::new(name);
    writable(path)?;
    if path.exists() && fs::read_to_string(path)? == text {
        return Ok(());
    }
    let mut tmp = tempfile::NamedTempFile::new_in(".")?;
    tmp.write_all(text.as_bytes())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = if path.exists() {
            path.metadata()?.permissions().mode() & 0o777
        } else {
            0o644
        };
        tmp.as_file()
            .set_permissions(fs::Permissions::from_mode(mode))?;
    }
    tmp.persist(path)?;
    Ok(())
}

fn init(name: Option<String>, toolchain: Option<String>) -> Result<()> {
    ensure!(!Path::new(MANIFEST).exists(), "{MANIFEST} already exists");
    let (default, version, existing) = if Path::new(MODULE).exists() {
        let text = fs::read_to_string(MODULE)?;
        let (name, version) = bazel::identity(&text, std::iter::empty())?;
        (name, version, bazel::toolchain(&text)?)
    } else {
        (
            env::current_dir()?
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_lowercase()
                .replace('-', "_"),
            String::new(),
            None,
        )
    };
    let name = name.unwrap_or(default);
    valid_name(&name)?;
    ensure!(
        name != "rattlex",
        "Choose a project name other than rattlex"
    );
    let version = if version.is_empty() {
        "0.1.0"
    } else {
        &version
    };
    let tool = toolchain
        .or(existing)
        .unwrap_or_else(|| "../rattlex/rattlex".into());
    let text = format!(
        "[package]\nname = \"{name}\"\nversion = {}\n\n[toolchain]\npath = {}\n\n[dependencies]\n",
        quoted(version),
        quoted(&tool)
    );
    manifest(&text)?;
    write(MANIFEST, &text)?;
    println!("Created rattle.toml. Check the toolchain path, then run rpack install.");
    Ok(())
}

fn tree(lock: &Value) {
    fn walk(lock: &Value, names: &Value, depth: usize, shown: &mut BTreeSet<String>) {
        for entry in names.as_array().unwrap() {
            let name = entry.as_str().unwrap();
            let item = &lock["packages"][name];
            let target = if let Some(sha) = item["commit"].as_str() {
                format!("{} {sha}", item["version"].as_str().unwrap())
                    .trim()
                    .to_owned()
            } else {
                item["source"]["path"].as_str().unwrap().to_owned()
            };
            println!("{}{name} @ {target}", "  ".repeat(depth));
            if shown.insert(name.to_owned()) {
                walk(lock, &item["dependencies"], depth + 1, shown);
            }
        }
    }
    println!(
        "{}\n  rattlex @ {}",
        lock["package"]["name"].as_str().unwrap(),
        lock["toolchain"]["path"].as_str().unwrap()
    );
    walk(lock, &lock["dependencies"], 1, &mut BTreeSet::new());
}

fn run(cmd: Command) -> Result<()> {
    if let Command::Init { name, toolchain } = cmd {
        return init(name, toolchain);
    }
    ensure!(
        Path::new(MANIFEST).is_file(),
        "Run rpack init in the project root first"
    );
    let mut text = fs::read_to_string(MANIFEST)?.replace("\r\n", "\n");
    let editing = matches!(cmd, Command::Add { .. } | Command::Remove { .. });
    if editing {
        text = edit(&text, &cmd)?;
    }
    let frozen = matches!(
        cmd,
        Command::Tree | Command::Check | Command::Install { locked: true }
    );
    let old: Value = if Path::new(LOCK).exists() {
        let data: Value = serde_json::from_slice(&fs::read(LOCK)?)?;
        ensure!(
            data == json!({})
                || (matches!(data["format"].as_u64(), Some(1 | 2))
                    && data["packages"]
                        .as_object()
                        .is_some_and(|p| p.values().all(Value::is_object))),
            "Invalid rattle.lock"
        );
        data
    } else {
        json!({})
    };
    let lock = resolver::resolve(
        &manifest(&text)?,
        &old["packages"],
        matches!(cmd, Command::Update),
        frozen,
    )?;
    let module = bazel::render(&lock)?;
    ensure!(
        !frozen || old == lock,
        "Missing or stale rattle.lock. Run rpack install."
    );
    if matches!(cmd, Command::Tree | Command::Check) {
        ensure!(
            Path::new(MODULE).exists() && fs::read_to_string(MODULE)? == module,
            "Missing or stale MODULE.bazel. Run rpack install."
        );
        if matches!(cmd, Command::Tree) {
            tree(&lock);
        } else {
            println!("Manifest, lock and Bazel declarations agree.");
        }
        return Ok(());
    }
    for path in [MANIFEST, LOCK, MODULE] {
        writable(Path::new(path))?;
    }
    if editing {
        write(MANIFEST, &text)?;
    }
    if !frozen {
        write(LOCK, &format!("{lock:#}\n"))?;
    }
    write(MODULE, &module)?;
    println!(
        "Configured @rattlex and {} dependencies. Bazel fetches the pinned sources on build.",
        lock["packages"].as_object().unwrap().len()
    );
    Ok(())
}

fn main() {
    let cmd = Cli::parse().command;
    if let Err(error) = run(cmd) {
        eprintln!("rpack: {error:#}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matching() {
        for (expr, accepted, rejected) in [
            ("^1.2.3", "1.10.0", "2.0.0"),
            ("^0.2.3", "0.2.9", "0.3.0"),
            ("^0.0.3", "0.0.3", "0.0.4"),
            ("^0.0.0", "0.0.0", "0.0.1"),
            ("~1.9.0", "1.9.1", "1.10.0"),
            ("1.2.3", "1.2.3", "1.2.4"),
            ("=1.2.3", "1.2.3", "1.2.2"),
            (">1.2.0, <= 2.0.1", "2.0.1", "1.2.0"),
        ] {
            let req = requirements(expr).unwrap();
            let matches = |s: &str| req.iter().all(|r| r.matches(&stable(s).unwrap()));
            assert!(matches(accepted), "{expr}");
            assert!(!matches(rejected), "{expr}");
        }
    }

    #[test]
    fn invalid_requirements() {
        for expr in [
            "",
            "1.0",
            "latest",
            "1.0.0-beta",
            ">=01.0.0",
            "1.*",
            "^1.2.3,<2.0.0",
        ] {
            assert!(requirements(expr).is_err(), "{expr}");
        }
    }
}
