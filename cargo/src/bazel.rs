//! Read literal top-level declarations only. Starlark input is never evaluated.
use crate::{quoted, valid_name, MODULE};
use anyhow::{ensure, Result};
use rustpython_parser::{
    ast::{self, Constant, Expr, Stmt},
    Parse,
};
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::Path,
};

const START: &str = "# BEGIN rpack dependencies";
const END: &str = "# END rpack dependencies";

#[derive(Default)]
struct Call {
    function: String,
    fields: BTreeMap<String, String>,
    dev: bool,
}

impl Call {
    fn get(&self, name: &str) -> &str {
        self.fields
            .get(name)
            .map(String::as_str)
            .unwrap_or_default()
    }
}

fn calls(text: &str) -> Result<Vec<Call>> {
    let mut result = vec![];
    for stmt in ast::Suite::parse(text, MODULE)? {
        let Stmt::Expr(expr) = stmt else { continue };
        let Expr::Call(call) = *expr.value else {
            continue;
        };
        let Expr::Name(func) = *call.func else {
            continue;
        };
        let mut declaration = Call {
            function: func.id.to_string(),
            ..Default::default()
        };
        for arg in call.keywords {
            let Some(name) = arg.arg else { continue };
            let Expr::Constant(c) = arg.value else {
                continue;
            };
            match c.value {
                Constant::Str(s) => {
                    declaration.fields.insert(name.to_string(), s);
                }
                Constant::Bool(true) if name.as_str() == "dev_dependency" => declaration.dev = true,
                _ if name.as_str() == "version" && declaration.function == "module" => {
                    anyhow::bail!("Invalid module version in {MODULE}")
                }
                _ => (),
            }
        }
        result.push(declaration);
    }
    Ok(result)
}

pub fn identity<'a>(
    text: &str,
    deps: impl Iterator<Item = &'a String>,
) -> Result<(String, String)> {
    let declarations = calls(text)?;
    let mut declared = BTreeSet::new();
    for call in &declarations {
        if call.function == "bazel_dep" {
            ensure!(
                call.get("name") != "rattle",
                "{MODULE} references the old @rattle module. Migrate it to @rattlex first."
            );
            if !call.dev {
                declared.insert(call.get("name"));
            }
        }
    }
    let missing = deps
        .filter(|n| !declared.contains(n.as_str()))
        .cloned()
        .collect::<Vec<_>>();
    ensure!(missing.is_empty(), "{MODULE}: missing bazel_dep for {}. Run rpack install in the package and commit MODULE.bazel.", missing.join(", "));
    let modules: Vec<_> = declarations
        .iter()
        .filter(|c| c.function == "module")
        .collect();
    ensure!(
        modules.len() == 1,
        "Expected one module(name=...) in {MODULE}"
    );
    let module = modules[0];
    valid_name(module.get("name"))?;
    Ok((module.get("name").into(), module.get("version").into()))
}

pub fn toolchain(text: &str) -> Result<Option<String>> {
    Ok(calls(text)?
        .into_iter()
        .find(|c| c.function == "local_path_override" && c.get("module_name") == "rattlex")
        .and_then(|mut c| c.fields.remove("path")))
}

pub fn render(lock: &Value) -> Result<String> {
    let package = &lock["package"];
    let original = if Path::new(MODULE).exists() {
        fs::read_to_string(MODULE)?
    } else {
        format!(
            "module(name = {}, version = {})\n",
            package["name"], package["version"]
        )
    };
    let lines: Vec<_> = original.split_inclusive('\n').collect();
    let markers = |text: &str| {
        lines
            .iter()
            .enumerate()
            .filter_map(|(i, line)| (line.trim() == text).then_some(i))
            .collect::<Vec<_>>()
    };
    let (before, after) = match (markers(START).as_slice(), markers(END).as_slice()) {
        ([], []) => (
            format!("{}\n\n", original.trim_end_matches(['\r', '\n'])),
            String::new(),
        ),
        ([a], [b]) if a < b => (lines[..*a].concat(), lines[*b + 1..].concat()),
        _ => anyhow::bail!("Malformed rpack markers in MODULE.bazel"),
    };
    let packages = lock["packages"].as_object().unwrap();
    let tool = lock["toolchain"]["path"].as_str().unwrap();
    let (mut found, mut tool_dep, mut tool_override) = (false, false, false);
    for call in calls(&format!("{before}{after}"))? {
        if call.function == "module" {
            ensure!(
                !found
                    && call.get("name") == package["name"]
                    && (!call.fields.contains_key("version")
                        || call.get("version") == package["version"]),
                "MODULE.bazel and rattle.toml disagree on the project name or version"
            );
            found = true;
        }
        if call.function == "bazel_dep" || call.function.ends_with("_override") {
            let name = call
                .fields
                .get("name")
                .map(String::as_str)
                .unwrap_or_else(|| call.get("module_name"));
            if name == "rattlex" {
                if call.function == "bazel_dep" {
                    ensure!(!tool_dep, "Duplicate rattlex declaration");
                    tool_dep = true;
                } else {
                    ensure!(
                        !tool_override
                            && call.function == "local_path_override"
                            && fs::canonicalize(call.get("path"))? == fs::canonicalize(tool)?,
                        "Existing @rattlex override conflicts with [toolchain].path"
                    );
                    tool_override = true;
                }
            } else {
                ensure!(
                    !packages.contains_key(name),
                    "{name} already configured outside the rpack block. Review it first."
                );
            }
        }
    }
    ensure!(found, "Expected module(name=...) in MODULE.bazel");
    let mut body = vec![START.to_string()];
    if !tool_dep {
        body.push("bazel_dep(name = \"rattlex\")".to_owned());
    }
    if !tool_override {
        body.push(format!(
            "local_path_override(module_name = \"rattlex\", path = {})",
            quoted(tool)
        ));
    }
    for (name, item) in packages {
        if lock["dependencies"]
            .as_array()
            .unwrap()
            .iter()
            .any(|v| v == name)
        {
            body.push(format!("bazel_dep(name = \"{name}\")"));
        }
        if let Some(sha) = item.get("commit") {
            body.push(format!(
                "git_override(module_name = \"{name}\", remote = {}, commit = {sha})",
                item["source"]["git"]
            ));
        } else {
            body.push(format!(
                "local_path_override(module_name = \"{name}\", path = {})",
                item["source"]["path"]
            ));
        }
    }
    Ok(format!("{before}{}\n{END}\n{after}", body.join("\n")))
}
