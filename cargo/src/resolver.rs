//! Preserve compatible pins, then backtrack over newer stable revisions.
//! Only conflicts are recoverable. Never hide malformed metadata or Git errors.
use super::*;
use anyhow::{anyhow, bail};
use serde::Deserialize;
use std::fmt;

#[derive(Debug)]
struct Conflict(String);
impl fmt::Display for Conflict {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(f)
    }
}
impl std::error::Error for Conflict {}

#[derive(Clone, Deserialize)]
struct Package {
    source: Spec,
    version: String,
    module_sha256: String,
    requires: Dependencies,
    #[serde(flatten)]
    pin: Option<Pin>,
}
#[derive(Clone, Deserialize)]
struct Pin {
    commit: String,
    tags: Vec<String>,
}

impl Package {
    fn locked(&self, requests: &Dependencies) -> Value {
        let mut result = json!({"source":self.source,"version":self.version,"module_sha256":self.module_sha256,"dependencies":self.requires.keys().collect::<Vec<_>>()});
        if let Some(pin) = &self.pin {
            let mut by = requests.clone();
            for spec in by.values_mut() {
                spec.remove("git");
            }
            result["requested_by"] = json!(by);
            result["commit"] = json!(pin.commit);
            result["tags"] = json!(pin.tags);
            result["requires"] = json!(self.requires);
        }
        result
    }

    fn valid_pin(&self) -> bool {
        valid_hex(&self.module_sha256, 64)
            && !self.version.chars().any(char::is_control)
            && self.pin.as_ref().is_some_and(|p| {
                valid_hex(&p.commit, 40)
                    && p.tags.windows(2).all(|w| w[0] < w[1])
                    && p.tags.iter().all(|t| {
                        tag_version(t).is_some() && t.trim_start_matches('v') == self.version
                    })
            })
    }
}

fn metadata(name: &str, source: Spec, files: BTreeMap<String, String>) -> Result<Package> {
    let module = files.get(MODULE).context("missing MODULE.bazel")?;
    let child = files.get(MANIFEST).map(|s| manifest(s)).transpose()?;
    let deps = child
        .as_ref()
        .map(dependencies)
        .transpose()?
        .unwrap_or_default();
    let remote = source.contains_key("git");
    let (actual, mut version) = bazel::identity(module, deps.keys().filter(|_| remote))?;
    ensure!(actual == name, "expected {name}, found {actual}");
    if let Some(child) = child {
        ensure!(
            child["package"]["name"] == name,
            "Package name mismatch in {name}"
        );
        let declared = child["package"]["version"].as_str().unwrap();
        ensure!(
            version.is_empty() || version == declared,
            "Version mismatch in {name}"
        );
        version = declared.to_owned();
    }
    Ok(Package {
        source,
        version,
        module_sha256: digest(module),
        requires: deps,
        pin: None,
    })
}

fn normalize(mut deps: Dependencies, folder: Option<&Path>, parent: &str) -> Result<Dependencies> {
    let cwd = env::current_dir()?;
    for (name, spec) in &mut deps {
        validate(name, spec)?;
        if let Some(path) = spec.get_mut("path") {
            let folder = folder.with_context(|| {
                format!("{parent}: Git packages cannot use local paths ({name})")
            })?;
            let full = folder.join(&*path);
            // A conflicting path may not exist. Report the graph conflict before trying to load it.
            let canonical = full.canonicalize().unwrap_or(std::path::absolute(&full)?);
            let relative = pathdiff::diff_paths(&canonical, &cwd).unwrap_or(canonical);
            *path = if relative.as_os_str().is_empty() {
                ".".into()
            } else {
                relative
                    .to_str()
                    .context("Expected a UTF-8 path")?
                    .to_owned()
            };
        }
    }
    Ok(deps)
}

#[derive(Default)]
struct Requirements {
    tests: Vec<VersionReq>,
    tags: BTreeSet<String>,
    commits: BTreeSet<String>,
}
impl Requirements {
    fn new(specs: &Dependencies) -> Result<Self> {
        let mut req = Self::default();
        for spec in specs.values() {
            if let Some(expr) = spec.get("version") {
                req.tests.extend(requirements(expr)?);
            }
            if let Some(tag) = spec.get("tag") {
                req.tags.insert(tag.clone());
            }
            if let Some(sha) = spec.get("commit") {
                req.commits.insert(sha.clone());
            }
        }
        Ok(req)
    }
    fn accepts(&self, pkg: &Package) -> bool {
        let pin = pkg.pin.as_ref().unwrap();
        self.commits.iter().all(|sha| sha == &pin.commit)
            && self.tags.iter().all(|tag| pin.tags.contains(tag))
            && (self.tests.is_empty()
                || (!pin.tags.is_empty()
                    && stable(&pkg.version)
                        .is_some_and(|v| self.tests.iter().all(|r| r.matches(&v)))))
    }
}

fn incompatible(name: &str, requests: &Dependencies) -> Conflict {
    let detail = requests
        .iter()
        .map(|(parent, spec)| {
            let value = spec.iter().find(|(key, _)| *key != "git").unwrap().1;
            format!("{parent} requires {value}")
        })
        .collect::<Vec<_>>()
        .join(", ");
    Conflict(format!("No compatible revision for {name} ({detail})"))
}

fn cycles(
    name: &str,
    edges: &BTreeMap<String, Dependencies>,
    seen: &mut BTreeSet<String>,
    stack: &mut Vec<String>,
) -> Result<()> {
    if stack.iter().any(|n| n == name) {
        bail!(Conflict(format!("Cycle: {} -> {name}", stack.join(" -> "))));
    }
    if seen.insert(name.to_owned()) {
        if let Some(children) = edges.get(name) {
            stack.push(name.to_owned());
            for child in children.keys() {
                cycles(child, edges, seen, stack)?;
            }
            stack.pop();
        }
    }
    Ok(())
}

#[derive(Default)]
struct Graph {
    edges: BTreeMap<String, Dependencies>,
    selected: BTreeMap<String, Package>,
}

struct Resolver<'a> {
    root: &'a str,
    previous: &'a Value,
    refresh: bool,
    frozen: bool,
    refs: BTreeMap<String, BTreeMap<String, String>>,
    metadata: BTreeMap<(String, String, String), Package>,
    attempts: usize,
}

impl Resolver<'_> {
    fn solve(&mut self, graph: &mut Graph) -> Result<Value> {
        let mut demands = BTreeMap::<String, Dependencies>::new();
        for (parent, deps) in &graph.edges {
            for (name, spec) in deps {
                demands
                    .entry(name.clone())
                    .or_default()
                    .insert(parent.clone(), spec.clone());
            }
        }
        ensure!(demands.len() <= 256, "Resolution exceeds 256 modules");
        cycles(self.root, &graph.edges, &mut BTreeSet::new(), &mut vec![])?;
        for (name, requests) in &demands {
            let sources = requests
                .values()
                .map(|s| (s.get("path"), s.get("git")))
                .collect::<BTreeSet<_>>();
            if sources.len() != 1 {
                bail!(Conflict(format!(
                    "Conflicting sources for {name} via {}",
                    requests.keys().cloned().collect::<Vec<_>>().join(", ")
                )));
            }
            if let Some(pkg) = graph.selected.get(name) {
                if pkg.pin.is_some() && !Requirements::new(requests)?.accepts(pkg) {
                    bail!(incompatible(name, requests));
                }
            }
        }
        // Consider direct dependencies first to minimize speculative fetches.
        let next = graph.edges[self.root]
            .keys()
            .chain(demands.keys())
            .find(|n| !graph.selected.contains_key(*n))
            .cloned();
        let Some(name) = next else {
            return Ok(Value::Object(
                graph
                    .selected
                    .iter()
                    .map(|(n, p)| (n.clone(), p.locked(&demands[n])))
                    .collect(),
            ));
        };
        let requests = demands.remove(&name).unwrap();
        drop(demands);
        let source = requests.values().next().unwrap();
        if let Some(path) = source.get("path") {
            let mut files = BTreeMap::new();
            for file in [MODULE, MANIFEST] {
                let location = Path::new(path).join(file);
                if location.is_file() {
                    files.insert(file.to_owned(), fs::read_to_string(location)?);
                }
            }
            let pkg = metadata(&name, source.clone(), files).context(path.to_owned())?;
            return self.select(graph, &name, pkg);
        }
        self.git_candidates(graph, &name, &source["git"], &requests)
    }

    fn select(&mut self, graph: &mut Graph, name: &str, pkg: Package) -> Result<Value> {
        self.attempts += 1;
        ensure!(
            self.attempts <= 1024,
            "Too many version choices. Pin more dependencies."
        );
        let deps = normalize(
            pkg.requires.clone(),
            pkg.source.get("path").map(Path::new),
            name,
        )?;
        graph.edges.insert(name.into(), deps);
        graph.selected.insert(name.into(), pkg);
        let result = self.solve(graph);
        graph.edges.remove(name);
        graph.selected.remove(name);
        result
    }

    fn fetch(&mut self, name: &str, url: &str, sha: &str, tags: Vec<String>) -> Result<Package> {
        let key = (name.to_owned(), url.to_owned(), sha.to_owned());
        if !self.metadata.contains_key(&key) {
            let item = git::files(url, sha)
                .and_then(|files| {
                    metadata(
                        name,
                        BTreeMap::from([("git".to_owned(), url.to_owned())]),
                        files,
                    )
                })
                .with_context(|| format!("{name}@{sha}"))?;
            self.metadata.insert(key.clone(), item);
        }
        let mut item = self.metadata[&key].clone();
        if let Some(tag) = tags.first() {
            let version = tag.trim_start_matches('v');
            ensure!(
                item.version.is_empty() || item.version == version,
                "{name}: tag {tag} disagrees with declared version {}",
                item.version
            );
            item.version = version.to_owned();
        }
        item.pin = Some(Pin {
            commit: sha.to_owned(),
            tags,
        });
        Ok(item)
    }

    fn git_candidates(
        &mut self,
        graph: &mut Graph,
        name: &str,
        url: &str,
        requests: &Dependencies,
    ) -> Result<Value> {
        let req = Requirements::new(requests)?;
        let prev = &self.previous[name];
        let mut last = None;
        let mut prior = None;
        // Read remote refs only after the locked or explicit commit candidate fails.
        let mut attempt = |resolver: &mut Self, pkg: Package| -> Result<Option<Value>> {
            match resolver.select(graph, name, pkg) {
                Ok(lock) => Ok(Some(lock)),
                Err(e) if e.is::<Conflict>() => {
                    last = Some(e);
                    Ok(None)
                }
                Err(e) => Err(e),
            }
        };
        if !self.refresh && prev["source"] == json!({"git":url}) {
            let pkg = serde_json::from_value::<Package>(prev.clone())
                .ok()
                .filter(Package::valid_pin)
                .with_context(|| {
                    format!("Invalid lock for {name}. Run rpack update to refresh the lock.")
                })?;
            if req.accepts(&pkg) {
                prior = pkg.pin.clone();
                if let Some(lock) = attempt(self, pkg)? {
                    return Ok(lock);
                }
                if !req.tags.is_empty() {
                    return Err(last.unwrap());
                }
            }
        }
        if self.frozen {
            return Err(last.unwrap_or_else(|| {
                anyhow!(Conflict(format!(
                    "Missing or stale lock for {name}. Run rpack install."
                )))
            }));
        }
        // Upgrade a format-1 tag lock at the original SHA even if its tag moved.
        if !self.refresh
            && prev["source"]["tag"].is_string()
            && requests.values().any(|spec| prev["source"] == json!(spec))
        {
            let sha = prev["commit"]
                .as_str()
                .filter(|s| valid_hex(s, 40))
                .context("Invalid lock")?;
            let pkg = self.fetch(
                name,
                url,
                sha,
                vec![prev["source"]["tag"].as_str().unwrap().into()],
            )?;
            if req.accepts(&pkg) {
                return self.select(graph, name, pkg);
            }
            bail!(incompatible(name, requests));
        }
        if req.commits.len() > 1 {
            bail!(incompatible(name, requests));
        }
        if req.tests.is_empty() && req.tags.is_empty() {
            let sha = req.commits.first().unwrap();
            if prior.as_ref().is_none_or(|p| !p.tags.is_empty()) {
                let pkg = self.fetch(name, url, sha, vec![])?;
                if let Some(lock) = attempt(self, pkg)? {
                    return Ok(lock);
                }
            }
        }
        if !self.refs.contains_key(url) {
            self.refs.insert(url.into(), git::tags(url)?);
        }
        let mut grouped = BTreeMap::<Version, BTreeMap<String, Vec<String>>>::new();
        for (tag, sha) in &self.refs[url] {
            if req.commits.is_empty() || req.commits.contains(sha) {
                grouped
                    .entry(tag_version(tag).unwrap())
                    .or_default()
                    .entry(sha.clone())
                    .or_default()
                    .push(tag.clone());
            }
        }
        for (version, options) in grouped.into_iter().rev() {
            if !req.tests.iter().all(|r| r.matches(&version)) {
                continue;
            }
            ensure!(!req.tags.is_empty() || options.len()==1,"Tags {version} and v{version} point to different commits. Choose an exact tag or commit.");
            for (sha, tags) in options {
                if !req.tags.iter().all(|t| tags.contains(t))
                    || prior
                        .as_ref()
                        .is_some_and(|p| p.commit == sha && p.tags == tags)
                {
                    continue;
                }
                let pkg = self.fetch(name, url, &sha, tags)?;
                if let Some(lock) = attempt(self, pkg)? {
                    return Ok(lock);
                }
            }
        }
        Err(last.unwrap_or_else(|| anyhow!(incompatible(name, requests))))
    }
}

pub fn resolve(data: &Value, previous: &Value, refresh: bool, frozen: bool) -> Result<Value> {
    let root = data["package"]["name"].as_str().unwrap();
    ensure!(
        data.as_object()
            .unwrap()
            .keys()
            .all(|k| matches!(k.as_str(), "package" | "dependencies" | "toolchain")),
        "Unsupported manifest section. Expected package, toolchain and dependencies."
    );
    ensure!(
        root != "rattlex",
        "The project cannot shadow the rattlex toolchain"
    );
    let path = data["toolchain"]["path"]
        .as_str()
        .filter(|s| !s.is_empty())
        .context("Set [toolchain].path to the inner rattlex directory")?;
    ensure!(
        data["toolchain"].as_object().unwrap().len() == 1,
        "Only toolchain.path is supported"
    );
    let module = fs::read_to_string(Path::new(path).join(MODULE))
        .with_context(|| format!("Missing {path}/{MODULE}. Expected a Bazel module directory."))?;
    ensure!(
        bazel::identity(&module, std::iter::empty())?.0 == "rattlex",
        "Expected @rattlex in {path}"
    );
    let mut graph = Graph::default();
    graph.edges.insert(
        root.to_owned(),
        normalize(dependencies(data)?, Some(Path::new(".")), root)?,
    );
    let mut resolver = Resolver {
        root,
        previous,
        refresh,
        frozen,
        refs: BTreeMap::new(),
        metadata: BTreeMap::new(),
        attempts: 0,
    };
    let packages = resolver.solve(&mut graph)?;
    let remote = packages
        .as_object()
        .unwrap()
        .values()
        .any(|v| v.get("commit").is_some());
    Ok(
        json!({"format":if remote {2} else {1},"package":data["package"],"toolchain":{"path":path,"module_sha256":digest(&module)},"packages":packages,"dependencies":graph.edges[root].keys().collect::<Vec<_>>() }),
    )
}
