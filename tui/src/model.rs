use serde::Deserialize;
use serde_yaml::Value as Yaml;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

use crate::util::mtime_secs;

pub const DEFAULT_GAME: &str = "/Users/Shared/Epic Games/Cyberpunk2077";

// ---------------------------------------------------------------- frameworks

#[derive(Deserialize, Clone, Debug)]
struct FrameworkDef {
    key: String,
    label: String,
    version: String,
    dir: String,
    /// Manifest entry id when this framework also has a mods.yaml entry (dependency
    /// framework plugins like RedData/RedFileSystem). Such entries are frameworks, not
    /// mods: hidden from the MODS page, counted in the framework stack.
    #[serde(default)]
    manifest_id: Option<String>,
}

#[derive(Deserialize, Clone, Debug)]
struct FrameworksFile {
    loader: FrameworkDef,
    frameworks: Vec<FrameworkDef>,
    #[serde(default)]
    expected_plugins: Vec<String>,
}

#[derive(Clone, Debug)]
pub struct Framework {
    pub key: String,
    pub label: String,
    pub version: String,
    pub dir: String,
    pub present: bool,
    pub log_mtime: Option<u64>,
    pub manifest_id: Option<String>,
}

#[derive(Clone, Debug, Default)]
pub struct FrameworkSet {
    pub loader: Option<Framework>,
    pub plugins: Vec<Framework>,
}

impl FrameworkSet {
    pub fn find(&self, name: &str) -> Option<&Framework> {
        let n = name.trim().to_lowercase();
        let aliases: &[&str] = match n.as_str() {
            "cet" | "cyber engine tweaks" | "cyber_engine_tweaks" | "cyberenginetweaks" => {
                &["cet"]
            }
            "mod settings" | "modsettings" | "mod_settings" => &["mod settings"],
            "macwall" | "macwall gateway" | "macwall_gateway" => &["macwall gateway"],
            "red4ext" | "red4ext loader" => &["red4ext"],
            _ => &[],
        };
        if n == "red4ext" {
            if let Some(l) = &self.loader {
                return Some(l);
            }
        }
        self.plugins
            .iter()
            .find(|f| {
                f.key.eq_ignore_ascii_case(name)
                    || f.label.eq_ignore_ascii_case(name)
                    || aliases.iter().any(|a| f.key.eq_ignore_ascii_case(a))
                    || (n == "red4ext" && f.key.eq_ignore_ascii_case("red4ext"))
            })
    }

    pub fn installed_count(&self) -> usize {
        self.plugins.iter().filter(|f| f.present).count()
    }

    pub fn all_frameworks(&self) -> Vec<&Framework> {
        let mut out = Vec::new();
        if let Some(l) = &self.loader {
            out.push(l);
        }
        out.extend(self.plugins.iter());
        out
    }
}

// ------------------------------------------------------------------ manifest

#[derive(Deserialize)]
struct ManifestFile {
    #[serde(default)]
    mods: Vec<RawMod>,
}

#[derive(Deserialize)]
struct RawMod {
    #[serde(default)]
    id: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    version: Option<String>,
    #[serde(default)]
    status: Option<String>,
    #[serde(default)]
    batch: Option<Yaml>,
    #[serde(default)]
    zip: Option<String>,
    #[serde(default)]
    inputs: bool,
    #[serde(default)]
    scc: bool,
    #[serde(default)]
    requires: BTreeMap<String, Option<String>>,
    #[serde(default)]
    in_game_gate: Vec<String>,
    #[serde(default)]
    notes: Option<String>,
    #[serde(default)]
    exclude: Vec<String>,
    #[serde(default)]
    rules: Vec<String>,
    #[serde(default)]
    installed_version: Option<String>,
    /// Explicit Nexus modId alias (checked before name matching).
    #[serde(default)]
    nexus: Option<u64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StatusKind {
    Installed,
    Deferred,
}

impl StatusKind {
    /// Fixed group order used by the MODS list and its section headers.
    pub fn all() -> [StatusKind; 2] {
        [StatusKind::Installed, StatusKind::Deferred]
    }
    pub fn rank(&self) -> usize {
        match self {
            StatusKind::Installed => 0,
            StatusKind::Deferred => 1,
        }
    }
    pub fn label(&self) -> &'static str {
        match self {
            StatusKind::Installed => "INSTALLED",
            StatusKind::Deferred => "DEFERRED",
        }
    }
    pub fn word(&self) -> &'static str {
        match self {
            StatusKind::Installed => "installed",
            StatusKind::Deferred => "deferred",
        }
    }
}

#[derive(Clone, Debug)]
pub struct ModEntry {
    pub id: String,
    pub name: String,
    pub version: String,
    pub status: String,
    pub kind: StatusKind,
    pub batch: String,
    pub inputs: bool,
    pub scc: bool,
    pub zip: Option<String>,
    pub requires: Vec<(String, Option<String>)>,
    pub gates: Vec<String>,
    pub notes: String,
    pub exclude: Vec<String>,
    pub rules: Vec<String>,
    /// Explicit Nexus modId alias: when set, this manifest entry IS that
    /// catalog mod regardless of name drift (e.g. NCA Lite -> NIGHT CITY
    /// ALIVE #10395). Checked before name normalization.
    pub nexus: Option<u64>,
    pub installed_version: Option<String>,
}

impl ModEntry {
    pub fn requires_text(&self) -> String {
        let parts: Vec<String> = self
            .requires
            .iter()
            .filter_map(|(k, v)| v.as_ref().map(|ver| format!("{k} ≥ {ver}")))
            .collect();
        if parts.is_empty() {
            "none".into()
        } else {
            parts.join(" · ")
        }
    }

    /// True when an older version is installed on disk while `version` above
    /// is a held upgrade candidate (manifest `installed_version:`), regardless
    /// of the manifest status (`installed` or `deferred`).
    pub fn installed_at_older(&self) -> bool {
        self.installed_version
            .as_deref()
            .map(|v| {
                let v = v.trim();
                !v.is_empty() && !v.eq_ignore_ascii_case(self.version.trim())
            })
            .unwrap_or(false)
    }

    /// Presentation status: a mod with `installed_version` IS installed on
    /// disk; the manifest status describes the held upgrade, not the install.
    /// Admit gating keeps using `kind`.
    pub fn effective_kind(&self) -> StatusKind {
        if self.installed_at_older() {
            StatusKind::Installed
        } else {
            self.kind
        }
    }
}

/// Epoch seconds for a `YYYY-MM-DD HH:MM:SS` timestamp embedded anywhere in
/// `line` (launch logs carry them mid-line). Naive local-clock math — only
/// deltas between two such lines are meaningful.
fn line_epoch(line: &str) -> Option<i64> {
    let b = line.as_bytes();
    if b.len() < 19 {
        return None;
    }
    let d = |k: usize| b[k].is_ascii_digit();
    for i in 0..=b.len() - 19 {
        if d(i)
            && d(i + 1)
            && d(i + 2)
            && d(i + 3)
            && b[i + 4] == b'-'
            && d(i + 5)
            && d(i + 6)
            && b[i + 7] == b'-'
            && d(i + 8)
            && d(i + 9)
            && b[i + 10] == b' '
            && d(i + 11)
            && d(i + 12)
            && b[i + 13] == b':'
            && d(i + 14)
            && d(i + 15)
            && b[i + 16] == b':'
            && d(i + 17)
            && d(i + 18)
        {
            let num = |from: usize, to: usize| -> i64 { line[from..to].parse().unwrap_or(0) };
            let y = num(i, i + 4);
            let mo = num(i + 5, i + 7);
            let da = num(i + 8, i + 10);
            let h = num(i + 11, i + 13);
            let mi = num(i + 14, i + 16);
            let s = num(i + 17, i + 19);
            if !(1..=12).contains(&mo) || !(1..=31).contains(&da) {
                continue;
            }
            // days from civil (Hinnant), valid for the Gregorian calendar
            let y = if mo <= 2 { y - 1 } else { y };
            let era = if y >= 0 { y } else { y - 399 } / 400;
            let yoe = y - era * 400;
            let mp = if mo > 2 { mo - 3 } else { mo + 9 };
            let doy = (153 * mp + 2) / 5 + da - 1;
            let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
            let days = era * 146097 + doe + 719468;
            return Some(days * 86400 + h * 3600 + mi * 60 + s);
        }
    }
    None
}

fn yaml_to_string(v: &Option<Yaml>) -> String {
    match v {
        None | Some(Yaml::Null) => String::new(),
        Some(Yaml::String(s)) => s.clone(),
        Some(Yaml::Number(n)) => n.to_string(),
        Some(Yaml::Bool(b)) => b.to_string(),
        Some(other) => format!("{other:?}"),
    }
}

fn status_kind(status: &str) -> StatusKind {
    match status.trim().to_lowercase().as_str() {
        // Manifest entries still written as `staged` are presented as installed.
        "installed" | "staged" => StatusKind::Installed,
        "deferred" | "pending" => StatusKind::Deferred,
        // Backward-compat: the retired `quarantined` status (and any other
        // legacy status) is treated as deferred.
        _ => StatusKind::Deferred,
    }
}

// ------------------------------------------------------------------- verdict

#[derive(Deserialize, Clone, Debug, Default)]
pub struct Verdict {
    #[serde(default)]
    pub verdict: String,
    #[serde(default)]
    pub outcome: String,
    #[serde(default)]
    pub target: Option<String>,
    #[serde(default)]
    pub tag: Option<String>,
    #[serde(default)]
    pub plugins_loaded: Option<u32>,
    #[serde(default)]
    pub run_s: Option<f64>,
    #[serde(default)]
    pub first_tick_s: Option<f64>,
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub stages_s: BTreeMap<String, f64>,
    #[serde(default)]
    pub warnings: Vec<String>,
    #[serde(default)]
    pub attach_failures: Option<serde_json::Value>,
    #[serde(default)]
    pub crash_markers: Option<serde_json::Value>,
    /// true for entries synthesized from the hero's own launch logs (not a
    /// checked boot) — the hero's recent-runs list shows them, the overview's
    /// boot-verdict panels and counts do not.
    #[serde(default)]
    pub synthetic: bool,
    #[serde(skip)]
    pub file_mtime: u64,
}

impl Verdict {
    pub fn pass(&self) -> bool {
        self.verdict.eq_ignore_ascii_case("PASS")
    }
    pub fn menu_s(&self) -> Option<f64> {
        self.stages_s.get("menu").copied()
    }
    pub fn tag_or(&self) -> String {
        self.tag
            .clone()
            .or_else(|| self.outcome.clone().into())
            .unwrap_or_else(|| "run".into())
    }
    pub fn attachment_failures(&self) -> usize {
        match &self.attach_failures {
            Some(serde_json::Value::Array(a)) => a.len(),
            _ => 0,
        }
    }
}

// ----------------------------------------------------------------- preflight

#[derive(Clone, Debug, Default)]
pub struct PreflightSummary {
    pub generated: Option<String>,
    pub pass: usize,
    pub fail: usize,
    pub skip: usize,
    pub dylibs: Vec<String>,
    pub mtime: Option<u64>,
}

// ------------------------------------------------------------------- summaries

#[derive(Clone, Debug, Default)]
pub struct DbStats {
    pub total: usize,
    pub verified: usize,
    pub game_version: String,
    pub uuid: String,
}

#[derive(Clone, Debug, Default)]
pub struct RuleSummary {
    pub open: usize,
    pub declined: usize,
    pub total: usize,
}

#[derive(Clone, Debug, Default)]
pub struct CacheInfo {
    pub modded_blob: bool,
    pub modded_blob_mtime: Option<u64>,
    pub input_fragments: usize,
    pub input_fragments_newest: Option<u64>,
    pub input_merged: Option<u64>,
    pub input_stale: bool,
    pub game_db_total: usize,
    pub game_db_verified: usize,
    pub game_db_synced: Option<bool>,
}

// ----------------------------------------------------------------- game state

/// Cache written by `python3 tools/macwall_state.py status --write-cache`.
pub const STATE_STATUS_REL: &str = "out/state/status.json";
/// Schema string the cache must carry; anything else is treated as unknown.
pub const STATE_SCHEMA: &str = "macwall.state.v1";

/// Parsed `macwall.state.v1` summary. `None` in `Repo::state` means the cache
/// is missing, unparsable or from a stale schema.
#[derive(Clone, Debug, PartialEq)]
pub struct StateSummary {
    pub initialised: bool,
    /// Short (7 char) head hash; empty when not initialised.
    pub head: String,
    pub message: String,
    pub time: u64,
    pub commits: usize,
    pub clean: bool,
    /// expected + unexpected worktree changes.
    pub changes: usize,
    pub unexpected: usize,
    pub root_unexpected: usize,
}

#[derive(Deserialize, Default)]
struct RawStateChanges {
    #[serde(default)]
    expected: u64,
    #[serde(default)]
    unexpected: u64,
    #[serde(default)]
    root_unexpected: Vec<String>,
}

fn default_true() -> bool {
    true
}

#[derive(Deserialize)]
struct RawStateStatus {
    #[serde(default)]
    schema: String,
    #[serde(default)]
    initialized: bool,
    #[serde(default)]
    head: Option<String>,
    #[serde(default)]
    head_message: Option<String>,
    #[serde(default)]
    head_time: Option<i64>,
    #[serde(default)]
    commits: u64,
    #[serde(default = "default_true")]
    clean: bool,
    #[serde(default)]
    changes: RawStateChanges,
}

/// Read `out/state/status.json` under `root`. Missing file, unparsable JSON or
/// an unknown schema all yield `None` (state unknown) without panicking.
pub fn load_state_summary(root: &Path) -> Option<StateSummary> {
    let text = fs::read_to_string(root.join(STATE_STATUS_REL)).ok()?;
    let raw: RawStateStatus = serde_json::from_str(&text).ok()?;
    if raw.schema != STATE_SCHEMA {
        return None;
    }
    let expected = raw.changes.expected as usize;
    let unexpected = raw.changes.unexpected as usize;
    Some(StateSummary {
        initialised: raw.initialized,
        head: raw
            .head
            .unwrap_or_default()
            .chars()
            .take(7)
            .collect::<String>(),
        message: raw.head_message.unwrap_or_default(),
        time: raw.head_time.unwrap_or(0).max(0) as u64,
        commits: raw.commits as usize,
        clean: raw.clean,
        changes: expected + unexpected,
        unexpected,
        root_unexpected: raw.changes.root_unexpected.len(),
    })
}

// ---------------------------------------------------------------------- repo

#[derive(Clone, Debug)]
pub struct Repo {
    pub root: PathBuf,
    pub manifest_path: PathBuf,
    pub manifest_full: bool,
    pub game: PathBuf,
    pub game_present: bool,
    pub mods: Vec<ModEntry>,
    pub manifest_error: Option<String>,
    pub frameworks: FrameworkSet,
    pub db: DbStats,
    pub verdicts: Vec<Verdict>,
    pub preflight: Option<PreflightSummary>,
    pub admit_reports: Vec<String>,
    pub cache: CacheInfo,
    pub rules: RuleSummary,
    /// Game-state history summary; `None` when unknown.
    pub state: Option<StateSummary>,
}


impl Repo {
    /// Short label for the manifest in use (`private (full)` or `public`).
    pub fn manifest_label(&self) -> &'static str {
        if self.manifest_full {
            "private (full)"
        } else {
            "public"
        }
    }

    /// True when a manifest entry is actually a dependency framework plugin declared in
    /// data/frameworks.json (`manifest_id:`): frameworks are not mods and stay off the
    /// MODS page and out of the mod counts.
    pub fn is_framework_mod(&self, m: &ModEntry) -> bool {
        self.frameworks
            .plugins
            .iter()
            .any(|f| f.manifest_id.as_deref() == Some(m.id.as_str()))
    }

    /// Number of manifest entries that are mods (framework entries excluded).
    pub fn mod_count(&self) -> usize {
        self.mods.iter().filter(|m| !self.is_framework_mod(m)).count()
    }

    pub fn status_counts(&self) -> (usize, usize) {
        let mut installed = 0;
        let mut deferred = 0;
        // Presentation counts: installed_version mods count as installed
        // (the manifest status describes their held upgrade, not the install).
        for m in &self.mods {
            if self.is_framework_mod(m) {
                continue;
            }
            match m.effective_kind() {
                StatusKind::Installed => installed += 1,
                StatusKind::Deferred => deferred += 1,
            }
        }
        (installed, deferred)
    }

    pub fn latest_verdict(&self) -> Option<&Verdict> {
        self.verdicts.first()
    }

    pub fn report_path(&self, id: &str) -> PathBuf {
        self.root.join("out/macwall").join(format!("admit-{id}.report.md"))
    }

    pub fn has_report(&self, id: &str) -> bool {
        self.report_path(id).exists()
    }

    pub fn plugins_present(&self) -> usize {
        self.frameworks.installed_count()
    }

    pub fn plugins_expected(&self) -> usize {
        self.frameworks.plugins.len()
    }
}

/// Resolved manifest for a repo root: the optional local full manifest
/// (`private/mods.full.yaml`) wins when present, else the tracked public
/// `mods.yaml`. Every TUI read/write and the Python tools use the same rule.
pub fn manifest_path(root: &Path) -> PathBuf {
    let full = root.join("private").join("mods.full.yaml");
    if full.is_file() {
        full
    } else {
        root.join("mods.yaml")
    }
}

fn manifest_display(root: &Path) -> &'static str {
    if manifest_path(root) == root.join("mods.yaml") {
        "mods.yaml"
    } else {
        "private/mods.full.yaml"
    }
}

pub fn find_root(explicit: Option<PathBuf>) -> Option<PathBuf> {
    if let Some(p) = explicit {
        return Some(p);
    }
    if let Ok(p) = std::env::var("MACWALL_REPO").or_else(|_| std::env::var("NIGHTKIT_REPO")) {
        let pb = PathBuf::from(p);
        if pb.join("mods.yaml").exists() {
            return Some(pb);
        }
    }
    if let Ok(mut dir) = std::env::current_dir() {
        loop {
            if dir.join("mods.yaml").exists() && dir.join("data/epic25_db.json").exists() {
                return Some(dir);
            }
            if !dir.pop() {
                break;
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        let mut dir = exe.parent().map(|p| p.to_path_buf());
        while let Some(d) = dir {
            if d.join("mods.yaml").exists() && d.join("data/epic25_db.json").exists() {
                return Some(d);
            }
            dir = d.parent().map(|p| p.to_path_buf());
        }
    }
    None
}

fn game_path(explicit: Option<&Path>) -> PathBuf {
    if let Some(p) = explicit {
        return p.to_path_buf();
    }
    if let Ok(p) = std::env::var("CP2077_GAME") {
        if !p.is_empty() {
            return PathBuf::from(p);
        }
    }
    PathBuf::from(DEFAULT_GAME)
}

struct Loader {
    root: PathBuf,
    game: PathBuf,
    fw_defs: Vec<FrameworkDef>,
    loader_def: Option<FrameworkDef>,
    expected_plugins: Vec<String>,
}

impl Loader {
    fn dylib_present(&self, dir: &str) -> (bool, Option<u64>) {
        let base = self.game.join("red4ext/plugins").join(dir);
        let mut present = false;
        let mut newest: Option<u64> = None;
        if let Ok(rd) = fs::read_dir(&base) {
            for e in rd.flatten() {
                let name = e.file_name().to_string_lossy().to_string();
                if name.ends_with(".dylib") && !name.contains(".pre") {
                    present = true;
                    if let Some(m) = mtime_secs(&e.path()) {
                        newest = Some(newest.map_or(m, |n| n.max(m)));
                    }
                }
            }
        }
        // also consider the plugin directory's own newest log
        if let Ok(rd) = fs::read_dir(&base) {
            for e in rd.flatten() {
                let name = e.file_name().to_string_lossy().to_string();
                if name.ends_with(".log") {
                    if let Some(m) = mtime_secs(&e.path()) {
                        newest = Some(newest.map_or(m, |n| n.max(m)));
                    }
                }
            }
        }
        (present, newest)
    }

    fn load_frameworks(&self) -> FrameworkSet {
        let mut plugins = Vec::new();
        for def in &self.fw_defs {
            let (present, log_mtime) = self.dylib_present(&def.dir);
            plugins.push(Framework {
                key: def.key.clone(),
                label: def.label.clone(),
                version: def.version.clone(),
                dir: def.dir.clone(),
                present,
                log_mtime,
                manifest_id: def.manifest_id.clone(),
            });
        }
        let loader = self.loader_def.as_ref().map(|def| {
            let path = self.game.join("red4ext/RED4ext.dylib");
            Framework {
                key: def.key.clone(),
                label: def.label.clone(),
                version: def.version.clone(),
                dir: def.dir.clone(),
                present: path.exists(),
                log_mtime: mtime_secs(&path),
                manifest_id: def.manifest_id.clone(),
            }
        });
        FrameworkSet { loader, plugins }
    }

    fn load_manifest(&self) -> (Vec<ModEntry>, Option<String>) {
        let path = manifest_path(&self.root);
        let name = manifest_display(&self.root);
        let text = match fs::read_to_string(&path) {
            Ok(t) => t,
            Err(e) => return (Vec::new(), Some(format!("{name}: {e}"))),
        };
        let parsed: ManifestFile = match serde_yaml::from_str(&text) {
            Ok(p) => p,
            Err(e) => return (Vec::new(), Some(format!("{name}: {e}"))),
        };
        let mods = parsed
            .mods
            .into_iter()
            .map(|r| {
                let status = r.status.unwrap_or_else(|| "pending".into()).to_lowercase();
                let kind = status_kind(&status);
                ModEntry {
                    id: r.id,
                    name: r.name,
                    version: r.version.unwrap_or_else(|| "?".into()),
                    status,
                    kind,
                    batch: yaml_to_string(&r.batch),
                    inputs: r.inputs,
                    scc: r.scc,
                    zip: r.zip,
                    requires: r.requires.into_iter().collect(),
                    gates: r.in_game_gate,
                    notes: r.notes.unwrap_or_default(),
                    exclude: r.exclude,
                    rules: r.rules,
                    nexus: r.nexus,
                    installed_version: r
                        .installed_version
                        .filter(|v| !v.trim().is_empty()),
                }
            })
            .collect();
        (mods, None)
    }

    fn load_db(&self) -> (DbStats, CacheInfo) {
        let mut db = DbStats::default();
        let repo_path = self.root.join("data/epic25_db.json");
        if let Ok(text) = fs::read_to_string(&repo_path) {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
                db.game_version = v
                    .get("game_version")
                    .and_then(|x| x.as_str())
                    .unwrap_or("2.5.0")
                    .to_string();
                db.uuid = v
                    .get("uuid")
                    .and_then(|x| x.as_str())
                    .unwrap_or("")
                    .to_string();
                let addrs = v.get("Addresses").and_then(|x| x.as_array());
                if let Some(addrs) = addrs {
                    db.total = addrs.len();
                    db.verified = addrs
                        .iter()
                        .filter(|e| e.get("verified").and_then(|x| x.as_bool()).unwrap_or(false))
                        .count();
                } else if let Some(stats) = v.get("stats") {
                    db.total = stats
                        .get("total")
                        .and_then(|x| x.as_u64())
                        .unwrap_or(0) as usize;
                    db.verified = stats
                        .get("verified")
                        .and_then(|x| x.as_u64())
                        .unwrap_or(0) as usize;
                }
            }
        }

        let mut cache = CacheInfo::default();
        let blob = self.game.join("r6/cache/modded/final.redscripts");
        cache.modded_blob = blob.exists();
        cache.modded_blob_mtime = mtime_secs(&blob);

        if let Ok(rd) = fs::read_dir(self.game.join("r6/input")) {
            for e in rd.flatten() {
                let p = e.path();
                if p.extension().map(|x| x == "xml").unwrap_or(false) {
                    cache.input_fragments += 1;
                    if let Some(m) = mtime_secs(&p) {
                        cache.input_fragments_newest =
                            Some(cache.input_fragments_newest.map_or(m, |n| n.max(m)));
                    }
                }
            }
        }
        cache.input_merged = mtime_secs(&self.game.join("r6/cache/inputContexts.xml"));
        cache.input_stale = match (cache.input_fragments_newest, cache.input_merged) {
            (Some(frag), Some(merged)) => frag > merged,
            (Some(_), None) => true,
            _ => false,
        };

        let game_db = self.game.join("red4ext/bin/x64/cyberpunk2077_addresses.json");
        if let Ok(game_text) = fs::read_to_string(&game_db) {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(&game_text) {
                if let Some(addrs) = v.get("Addresses").and_then(|x| x.as_array()) {
                    cache.game_db_total = addrs.len();
                    cache.game_db_verified = addrs
                        .iter()
                        .filter(|e| e.get("verified").and_then(|x| x.as_bool()).unwrap_or(false))
                        .count();
                }
            }
            if let Ok(repo_text) = fs::read(&repo_path) {
                if let Ok(game_bytes) = fs::read(&game_db) {
                    cache.game_db_synced = Some(repo_text == game_bytes);
                }
            }
        }
        (db, cache)
    }

    fn load_verdicts(&self) -> Vec<Verdict> {
        let mut out = Vec::new();
        if let Ok(rd) = fs::read_dir(self.root.join("out")) {
            for e in rd.flatten() {
                let path = e.path();
                let name = e.file_name().to_string_lossy().to_string();
                if name.starts_with("launch-") && name.ends_with("-verdict.json") {
                    if let Ok(text) = fs::read_to_string(&path) {
                        if let Ok(mut v) = serde_json::from_str::<Verdict>(&text) {
                            v.file_mtime = mtime_secs(&path).unwrap_or(0);
                            if v.tag.is_none() {
                                v.tag = Some(
                                    name.trim_start_matches("launch-")
                                        .trim_end_matches("-verdict.json")
                                        .to_string(),
                                );
                            }
                            out.push(v);
                        }
                    }
                } else if name.starts_with("macwall-launch-") && name.ends_with(".log") {
                    // The hero's own launches: no checked-boot verdict exists
                    // for them, so synthesize a run entry from the per-session
                    // launch log the TUI itself writes.
                    out.push(Self::verdict_from_launch_log(
                        &path,
                        &name,
                        mtime_secs(&path).unwrap_or(0),
                    ));
                }
            }
        }
        out.sort_by(|a, b| b.file_mtime.cmp(&a.file_mtime));
        out
    }

    /// One `macwall-launch-YYYYMMDD-HHMMSS[-N].log` -> one recent-run entry.
    /// The first line names the scripts blob (modded) or not (vanilla); a clean
    /// shutdown leaves the engine's `Shutdown handler: cleanup.` line;
    /// `Loading plugin from` counts RED4ext plugins; the run length is the
    /// delta between the first and last timestamped lines in the log (both
    /// local-clock, so no timezone skew).
    fn verdict_from_launch_log(path: &std::path::Path, name: &str, mtime: u64) -> Verdict {
        let text = fs::read_to_string(path).unwrap_or_default();
        let modded = text.contains("scripts blob");
        let mode = if modded { "modded" } else { "vanilla" };
        let stem = name
            .trim_start_matches("macwall-launch-")
            .trim_end_matches(".log");
        let mut parts = stem.split('-');
        let _date = parts.next().unwrap_or("");
        let time = parts.next().unwrap_or("");
        let hh = time.get(0..2).unwrap_or("");
        let mm = time.get(2..4).unwrap_or("");
        let plugins = text.matches("Loading plugin from").count() as u32;
        let run_s = {
            let first = text.lines().find_map(line_epoch);
            let last = text.lines().rev().find_map(line_epoch);
            match (first, last) {
                (Some(a), Some(b)) if b > a => Some((b - a) as f64),
                _ => None,
            }
        };
        Verdict {
            verdict: if text.contains("Shutdown handler: cleanup.") {
                "PASS"
            } else {
                ""
            }
            .to_string(),
            outcome: mode.to_string(),
            target: None,
            tag: Some(if hh.is_empty() {
                mode.to_string()
            } else {
                format!("{mode} {hh}:{mm}")
            }),
            plugins_loaded: if modded && plugins > 0 {
                Some(plugins)
            } else {
                None
            },
            run_s,
            first_tick_s: None,
            mode: Some(mode.to_string()),
            stages_s: BTreeMap::new(),
            warnings: Vec::new(),
            attach_failures: None,
            crash_markers: None,
            synthetic: true,
            file_mtime: mtime,
        }
    }

    fn load_preflight(&self) -> Option<PreflightSummary> {
        let path = self.root.join("out/infra/preflight.json");
        let text = fs::read_to_string(&path).ok()?;
        let v: serde_json::Value = serde_json::from_str(&text).ok()?;
        let mut s = PreflightSummary::default();
        s.generated = v
            .get("generated")
            .and_then(|x| x.as_str())
            .map(|x| x.to_string());
        s.mtime = mtime_secs(&path);
        if let Some(arr) = v.get("stages").and_then(|x| x.as_array()) {
            for st in arr {
                let verdict = st
                    .get("verdict")
                    .or_else(|| st.get("status"))
                    .and_then(|x| x.as_str())
                    .unwrap_or("");
                if verdict.eq_ignore_ascii_case("PASS") {
                    s.pass += 1;
                } else if verdict.eq_ignore_ascii_case("FAIL") {
                    s.fail += 1;
                } else {
                    s.skip += 1;
                }
            }
        }
        if let Some(arr) = v.get("dylibs").and_then(|x| x.as_array()) {
            for d in arr {
                if let Some(t) = d.as_str() {
                    s.dylibs.push(t.to_string());
                }
            }
        }
        Some(s)
    }

    fn load_reports(&self) -> Vec<String> {
        let mut out = Vec::new();
        if let Ok(rd) = fs::read_dir(self.root.join("out/macwall")) {
            for e in rd.flatten() {
                let name = e.file_name().to_string_lossy().to_string();
                if name.starts_with("admit-") && name.ends_with(".report.md") {
                    out.push(name);
                }
            }
        }
        out.sort();
        out
    }

    fn load_rules(&self) -> RuleSummary {
        let mut s = RuleSummary::default();
        let path = self.root.join("data/compat_rules.json");
        if let Ok(text) = fs::read_to_string(&path) {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
                if let Some(arr) = v.get("rules").and_then(|x| x.as_array()) {
                    s.total = arr.len();
                    for r in arr {
                        match r.get("status").and_then(|x| x.as_str()).unwrap_or("") {
                            "open" => s.open += 1,
                            "declined" => s.declined += 1,
                            _ => {}
                        }
                    }
                }
            }
        }
        s
    }
}

pub fn load_repo(root: &Path, game_override: Option<&Path>) -> Repo {
    let game = game_path(game_override);
    let game_present = game.join("Cyberpunk2077.app").exists();

    let (loader_def, fw_defs, expected_plugins) = fs::read_to_string(root.join("data/frameworks.json"))
        .ok()
        .and_then(|t| serde_json::from_str::<FrameworksFile>(&t).ok())
        .map(|f| (Some(f.loader), f.frameworks, f.expected_plugins))
        .unwrap_or((None, Vec::new(), Vec::new()));

    let loader = Loader {
        root: root.to_path_buf(),
        game: game.clone(),
        fw_defs,
        loader_def,
        expected_plugins,
    };

    let (mods, manifest_error) = loader.load_manifest();
    let frameworks = loader.load_frameworks();
    let (db, cache) = loader.load_db();
    let verdicts = loader.load_verdicts();
    let preflight = loader.load_preflight();
    let admit_reports = loader.load_reports();
    let rules = loader.load_rules();
    let state = load_state_summary(root);

    let manifest = manifest_path(root);
    let manifest_full = manifest != root.join("mods.yaml");
    Repo {
        root: root.to_path_buf(),
        manifest_path: manifest,
        manifest_full,
        game,
        game_present,
        mods,
        manifest_error,
        frameworks,
        db,
        verdicts,
        preflight,
        admit_reports,
        cache,
        rules,
        state,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manifest_path_prefers_private_full_yaml() {
        let dir = std::env::temp_dir().join(format!(
            "macwall-manifest-path-test-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("private")).unwrap();
        fs::write(dir.join("mods.yaml"), "version: 1\nmods: []\n").unwrap();
        assert_eq!(manifest_path(&dir), dir.join("mods.yaml"));
        fs::write(dir.join("private/mods.full.yaml"), "version: 1\nmods: []\n").unwrap();
        assert_eq!(manifest_path(&dir), dir.join("private/mods.full.yaml"));
        let _ = fs::remove_dir_all(&dir);
    }

    fn state_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "macwall-state-model-{name}-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("out/state")).unwrap();
        dir
    }

    fn write_status(dir: &Path, body: &str) {
        fs::write(dir.join(STATE_STATUS_REL), body).unwrap();
    }

    #[test]
    fn state_summary_parses_clean_cache() {
        let dir = state_dir("clean");
        write_status(
            &dir,
            r#"{"schema":"macwall.state.v1","initialized":true,
                "head":"0231f07c08e342f656a6c353bc1b41afa7ea3cb1",
                "head_message":"install observer","head_time":1797971070,
                "commits":3,"clean":true,"game_running":false,
                "changes":{"expected":0,"unexpected":0,"files":[],"root_unexpected":[]}}"#,
        );
        let s = load_state_summary(&dir).expect("clean cache parses");
        assert!(s.initialised);
        assert_eq!(s.head, "0231f07");
        assert_eq!(s.message, "install observer");
        assert_eq!(s.time, 1797971070);
        assert_eq!(s.commits, 3);
        assert!(s.clean);
        assert_eq!(s.changes, 0);
        assert_eq!(s.unexpected, 0);
        assert_eq!(s.root_unexpected, 0);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn state_summary_parses_dirty_cache_with_root_strays() {
        let dir = state_dir("dirty");
        write_status(
            &dir,
            r#"{"schema":"macwall.state.v1","initialized":true,
                "head":"abcdef1234567890","head_message":"x","head_time":10,
                "commits":2,"clean":false,
                "changes":{"expected":3,"unexpected":1,"files":[],
                           "root_unexpected":["stray.txt","old.log"]}}"#,
        );
        let s = load_state_summary(&dir).expect("dirty cache parses");
        assert!(!s.clean);
        assert_eq!(s.changes, 4);
        assert_eq!(s.unexpected, 1);
        assert_eq!(s.root_unexpected, 2);
        assert_eq!(s.head, "abcdef1");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn state_summary_not_initialised() {
        let dir = state_dir("uninit");
        write_status(
            &dir,
            r#"{"schema":"macwall.state.v1","initialized":false,"head":null,
                "head_message":null,"head_time":null,"commits":0,"clean":true,
                "changes":{"expected":0,"unexpected":0,"files":[],"root_unexpected":[]}}"#,
        );
        let s = load_state_summary(&dir).expect("not-initialised cache parses");
        assert!(!s.initialised);
        assert_eq!(s.head, "");
        assert_eq!(s.commits, 0);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn state_summary_missing_garbage_or_stale_schema_is_unknown() {
        let dir = state_dir("unknown");
        assert!(load_state_summary(&dir).is_none(), "missing file is unknown");
        write_status(&dir, "not json at all {{{");
        assert!(load_state_summary(&dir).is_none(), "garbage is unknown");
        write_status(
            &dir,
            r#"{"schema":"macwall.state.v0","initialized":true,"head":"abc",
                "commits":1,"clean":true,"changes":{"expected":0,"unexpected":0,
                "root_unexpected":[]}}"#,
        );
        assert!(load_state_summary(&dir).is_none(), "stale schema is unknown");
        write_status(&dir, r#"{"initialized":true,"head":"abc"}"#);
        assert!(load_state_summary(&dir).is_none(), "missing schema is unknown");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn raw_mod_installed_version_is_optional() {
        let with: ManifestFile = serde_yaml::from_str(
            "mods:\n  - id: x\n    name: X\n    installed_version: \"1.5.6\"\n",
        )
        .expect("yaml with installed_version");
        assert_eq!(with.mods[0].installed_version.as_deref(), Some("1.5.6"));

        let without: ManifestFile =
            serde_yaml::from_str("mods:\n  - id: y\n    name: Y\n").expect("yaml without");
        assert!(without.mods[0].installed_version.is_none());
    }

    #[test]
    fn status_groups_have_fixed_order_and_words() {
        let all = StatusKind::all();
        assert_eq!(
            all.iter().map(|k| k.word()).collect::<Vec<_>>(),
            vec!["installed", "deferred"]
        );
        for (i, k) in all.iter().enumerate() {
            assert_eq!(k.rank(), i);
        }
    }

    fn entry_with_kind(kind: StatusKind) -> ModEntry {
        ModEntry {
            id: kind.word().into(),
            name: kind.label().into(),
            version: "1.0.0".into(),
            status: kind.word().into(),
            kind,
            batch: "separate".into(),
            inputs: false,
            scc: false,
            zip: None,
            requires: Vec::new(),
            gates: Vec::new(),
            notes: String::new(),
            exclude: Vec::new(),
            rules: Vec::new(),
            nexus: None,
            installed_version: None,
        }
    }

    #[test]
    fn manifest_status_staged_presents_as_installed() {
        assert_eq!(status_kind("staged"), StatusKind::Installed);
        assert_eq!(status_kind("installed"), StatusKind::Installed);
        assert_eq!(status_kind("deferred"), StatusKind::Deferred);
        assert_eq!(status_kind("pending"), StatusKind::Deferred);
        // unknown/legacy statuses (the retired fourth status included) are deferred
        assert_eq!(status_kind("legacy_removed"), StatusKind::Deferred);
        assert_eq!(status_kind("mystery"), StatusKind::Deferred);

        let staged = ModEntry {
            status: "staged".into(),
            ..entry_with_kind(status_kind("staged"))
        };
        assert_eq!(staged.kind, StatusKind::Installed);
        assert_eq!(staged.status, "staged");

        // a held upgrade is installed on disk whether the manifest says installed or deferred
        let mut held = entry_with_kind(status_kind("installed"));
        held.version = "1.7.0".into();
        held.installed_version = Some("1.5.6".into());
        assert!(held.installed_at_older());
        assert_eq!(held.effective_kind(), StatusKind::Installed);
        let mut held_deferred = held.clone();
        held_deferred.kind = StatusKind::Deferred;
        assert_eq!(held_deferred.effective_kind(), StatusKind::Installed);

    }

    #[test]
    fn status_counts_are_two_groups() {
        let repo = Repo {
            root: PathBuf::new(),
            manifest_path: PathBuf::new(),
            manifest_full: false,
            game: PathBuf::new(),
            game_present: false,
            mods: vec![
                entry_with_kind(StatusKind::Installed),
                entry_with_kind(StatusKind::Installed),
                entry_with_kind(StatusKind::Deferred),
            ],
            manifest_error: None,
            frameworks: FrameworkSet::default(),
            db: DbStats::default(),
            verdicts: Vec::new(),
            preflight: None,
            admit_reports: Vec::new(),
            cache: CacheInfo::default(),
            rules: RuleSummary::default(),
            state: None,
        };
        let (installed, deferred) = repo.status_counts();
        assert_eq!((installed, deferred), (2, 1));
    }

    #[test]
    fn hero_launch_log_becomes_a_recent_run() {
        let dir = std::env::temp_dir().join("macwall-hero-run-test");
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("macwall-launch-20261219-021755.log");
        let log = "launching with scripts blob r6/cache/modded/final.redscripts\n\
                   2026-12-19 02:17:56.183 Cyberpunk2077[40023] [UE4] start\n\
                   [RED4ext.SDK] Loading plugin from x (TweakXL)\n\
                   [RED4ext.SDK] Loading plugin from x (Codeware)\n\
                   2026-12-19 02:18:45.960 Cyberpunk2077[40023] [UE4] Shutdown handler: cleanup.\n";
        std::fs::write(&path, log).unwrap();
        let v = Loader::verdict_from_launch_log(&path, "macwall-launch-20261219-021755.log", 1_000);
        assert_eq!(v.tag.as_deref(), Some("modded 02:17"));
        assert_eq!(v.mode.as_deref(), Some("modded"));
        assert!(v.pass(), "clean shutdown must read as PASS");
        assert_eq!(v.plugins_loaded, Some(2));
        let secs = v.run_s.expect("run length from first/last timestamps");
        assert!((secs - 49.8).abs() < 1.0, "expected ~50s, got {secs}");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn running_launch_log_is_not_a_pass() {
        let dir = std::env::temp_dir().join("macwall-hero-run-test2");
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("macwall-launch-20261219-040000.log");
        std::fs::write(&path, "launching vanilla\n2026-12-19 04:00:01.000 Cyberpunk2077 start\n").unwrap();
        let v = Loader::verdict_from_launch_log(&path, "macwall-launch-20261219-040000.log", 1_000);
        assert!(!v.pass(), "no shutdown marker yet");
        assert_eq!(v.mode.as_deref(), Some("vanilla"));
        assert_eq!(v.plugins_loaded, None, "vanilla logs carry no plugin lines");
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
