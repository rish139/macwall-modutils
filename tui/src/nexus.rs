use serde::Deserialize;
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

use crate::model::{FrameworkSet, ModEntry, StatusKind};
use crate::util::mtime_secs;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Tier {
    DropIn,
    PortedStack,
    NeedsDep,
    FitOld,
    NeedsBump,
    KnownIssue,
    NeedsPort,
    Unknown,
}

impl Tier {
    pub fn all() -> [Tier; 8] {
        [
            Tier::DropIn,
            Tier::PortedStack,
            Tier::NeedsDep,
            Tier::FitOld,
            Tier::NeedsBump,
            Tier::KnownIssue,
            Tier::NeedsPort,
            Tier::Unknown,
        ]
    }
    pub fn label(&self) -> &'static str {
        match self {
            Tier::DropIn => "DROP-IN",
            Tier::PortedStack => "PORTED STACK",
            Tier::NeedsDep => "NEEDS DEP",
            Tier::FitOld => "viable @ older",
            Tier::NeedsBump => "NEEDS BUMP",
            Tier::KnownIssue => "KNOWN ISSUE",
            Tier::NeedsPort => "NEEDS PORT",
            Tier::Unknown => "UNKNOWN",
        }
    }
    pub fn glyph(&self) -> &'static str {
        match self {
            Tier::DropIn => "▲",
            Tier::PortedStack => "◉",
            Tier::NeedsDep => "◇",
            Tier::FitOld => "▼",
            Tier::NeedsBump => "◆",
            Tier::KnownIssue => "!",
            Tier::NeedsPort => "■",
            Tier::Unknown => "?",
        }
    }
    pub fn index(&self) -> usize {
        match self {
            Tier::DropIn => 0,
            Tier::PortedStack => 1,
            Tier::NeedsDep => 2,
            Tier::FitOld => 3,
            Tier::NeedsBump => 4,
            Tier::KnownIssue => 5,
            Tier::NeedsPort => 6,
            Tier::Unknown => 7,
        }
    }
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct NameRef {
    pub name: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct NexusMod {
    pub mod_id: u64,
    pub uid: Option<String>,
    pub name: String,
    pub version: Option<String>,
    pub author: Option<String>,
    pub summary: Option<String>,
    pub description: Option<String>,
    pub category: Option<String>,
    #[serde(default)]
    pub tags: Vec<NameRef>,
    pub mod_category: Option<NameRef>,
    #[serde(default)]
    pub media_urls: Vec<String>,
    pub downloads: Option<u64>,
    pub endorsements: Option<u64>,
    pub file_size: Option<u64>,
    pub created_at: Option<String>,
    pub updated_at: Option<String>,
    pub adult_content: Option<bool>,
    pub status: Option<String>,
    pub legacy_mod_requirements_enabled: Option<bool>,
    pub mod_requirements: Option<ModRequirements>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ModRequirements {
    pub nexus_requirements: Option<ReqPage>,
    pub dlc_requirements: Option<Vec<DlcRequirement>>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ReqPage {
    pub total_count: Option<u64>,
    pub nodes: Option<Vec<ReqNode>>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ReqNode {
    pub mod_id: Option<serde_json::Value>,
    pub mod_name: Option<String>,
    pub external_requirement: Option<bool>,
    pub url: Option<String>,
    pub notes: Option<String>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct DlcRequirement {
    pub notes: Option<String>,
    pub game_expansion: Option<GameExpansion>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct GameExpansion {
    pub id: Option<serde_json::Value>,
    pub name: Option<String>,
}

#[derive(Clone, Debug)]
pub struct ReqView {
    pub name: String,
    pub detail: String,
    pub status: ReqStatus,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ReqStatus {
    Ok,
    Bump,
    Missing,
    Info,
}

#[derive(Clone, Debug)]
pub struct Classification {
    pub tier: Tier,
    pub reasons: Vec<String>,
    pub reqs: Vec<ReqView>,
    pub manifest_status: Option<StatusKind>,
    pub soft: Vec<String>,
}

// Per-mod file/version probe cache written by tools/nexus_files.py
// (cache/nexus/files/<modId>.json). Every field the endpoint returns is kept.

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ModFile {
    pub name: Option<String>,
    pub version: Option<String>,
    pub category: Option<String>,
    pub detected_file_extension: Option<String>,
    pub size: Option<u64>,
    #[serde(default, deserialize_with = "u64_flexible")]
    pub size_in_bytes: Option<u64>,
    pub uri: Option<String>,
    pub mod_id: Option<serde_json::Value>,
    pub file_id: Option<serde_json::Value>,
    pub uploaded_time: Option<String>,
    pub created_at: Option<String>,
    pub updated_at: Option<String>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ModFiles {
    pub mod_id: u64,
    pub fetched_at: Option<String>,
    pub files: Vec<ModFile>,
}

#[derive(Clone, Debug, Default)]
pub struct FilesCache {
    pub by_mod: HashMap<u64, ModFiles>,
}

impl FilesCache {
    pub fn get(&self, mod_id: u64) -> Option<&ModFiles> {
        self.by_mod.get(&mod_id)
    }
}

/// The GraphQL endpoint returns sizeInBytes as a JSON string ("129213") while
/// fixtures and future endpoints may use a number; accept both.
fn u64_flexible<'de, D>(d: D) -> Result<Option<u64>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let v = Option::<serde_json::Value>::deserialize(d)?;
    Ok(v.and_then(|v| match v {
        serde_json::Value::Number(n) => n.as_u64(),
        serde_json::Value::String(s) => s.trim().parse().ok(),
        _ => None,
    }))
}

impl NexusMod {
    pub fn url(&self) -> String {
        format!("https://www.nexusmods.com/cyberpunk2077/mods/{}", self.mod_id)
    }
    /// Trimmed, non-empty tag names in catalog order, deduplicated.
    pub fn tag_names(&self) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        for tag in &self.tags {
            let name = tag.name.trim();
            if name.is_empty() || out.iter().any(|seen| seen.as_str() == name) {
                continue;
            }
            out.push(name.to_string());
        }
        out
    }
    /// The legacy `category` string, falling back to `modCategory.name`.
    pub fn category_or_mod_category(&self) -> Option<String> {
        let legacy = self
            .category
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        legacy.or_else(|| {
            self.mod_category
                .as_ref()
                .map(|c| c.name.trim().to_string())
                .filter(|s| !s.is_empty())
        })
    }
    pub fn req_nodes(&self) -> Vec<ReqNode> {
        self.mod_requirements
            .as_ref()
            .and_then(|r| r.nexus_requirements.as_ref())
            .and_then(|p| p.nodes.as_ref())
            .cloned()
            .unwrap_or_default()
    }
    pub fn dlc_names(&self) -> Vec<String> {
        self.mod_requirements
            .as_ref()
            .and_then(|r| r.dlc_requirements.as_ref())
            .map(|list| {
                list.iter()
                    .filter_map(|d| {
                        d.game_expansion
                            .as_ref()
                            .and_then(|g| g.name.clone())
                            .or_else(|| d.notes.clone())
                    })
                    .collect()
            })
            .unwrap_or_default()
    }
    pub fn text_blob(&self) -> String {
        let mut s = String::new();
        if !self.name.is_empty() {
            s.push_str(&self.name);
            s.push('\n');
        }
        if let Some(x) = &self.summary {
            s.push_str(x);
            s.push('\n');
        }
        if let Some(x) = &self.description {
            s.push_str(x);
            s.push('\n');
        }
        if let Some(x) = &self.category {
            s.push_str(x);
            s.push('\n');
        }
        s
    }
}

// ------------------------------------------------------- text/version helpers

pub fn norm_name(s: &str) -> String {
    s.to_lowercase()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect()
}

pub fn parse_version(s: &str) -> Vec<u32> {
    let mut out = Vec::new();
    for part in s.split(|c: char| !c.is_ascii_digit() && c != '.') {
        if part.is_empty() {
            continue;
        }
        for comp in part.split('.') {
            if comp.is_empty() {
                continue;
            }
            if let Ok(n) = comp.parse::<u32>() {
                out.push(n);
                if out.len() >= 4 {
                    return out;
                }
            }
        }
    }
    out
}

pub fn version_gt(a: &str, b: &str) -> bool {
    let av = parse_version(a);
    let bv = parse_version(b);
    let n = av.len().max(bv.len());
    for i in 0..n {
        let x = av.get(i).copied().unwrap_or(0);
        let y = bv.get(i).copied().unwrap_or(0);
        if x != y {
            return x > y;
        }
    }
    false
}

fn boundary_before(s: &str, mut i: usize) -> usize {
    while i > 0 && !s.is_char_boundary(i) {
        i -= 1;
    }
    i
}

fn boundary_after(s: &str, mut i: usize) -> usize {
    let len = s.len();
    while i < len && !s.is_char_boundary(i) {
        i += 1;
    }
    i.min(len)
}

fn window_at(s: &str, pos: usize, before: usize, after: usize) -> &str {
    let start = boundary_before(s, pos.saturating_sub(before));
    let end = boundary_after(s, (pos + after).min(s.len()));
    &s[start..end]
}

struct RequirementSpec {
    aliases: &'static [&'static str],
    key: &'static str,
}

const FRAMEWORK_SPECS: &[RequirementSpec] = &[
    RequirementSpec { aliases: &["tweakxl"], key: "TweakXL" },
    RequirementSpec { aliases: &["archivexl"], key: "ArchiveXL" },
    RequirementSpec { aliases: &["codeware"], key: "Codeware" },
    RequirementSpec {
        aliases: &["cet", "cyber engine tweaks", "cyberenginetweaks", "cyber_engine_tweaks"],
        key: "CET",
    },
    RequirementSpec { aliases: &["red4ext", "red4ext loader"], key: "RED4ext" },
    RequirementSpec { aliases: &["mod settings", "modsettings", "mod_settings"], key: "Mod Settings" },
    RequirementSpec { aliases: &["redscript"], key: "redscript" },
    RequirementSpec { aliases: &["reddata", "red data", "red_data"], key: "RedData" },
    RequirementSpec {
        aliases: &["redfilesystem", "red file system", "red_file_system", "red filesystem"],
        key: "RedFileSystem",
    },
];

pub fn match_framework_name(name: &str) -> Option<&'static str> {
    let n = norm_name(name);
    if n.is_empty() {
        return None;
    }
    for spec in FRAMEWORK_SPECS {
        if spec.aliases.iter().any(|a| norm_name(a) == n) {
            return Some(spec.key);
        }
    }
    None
}

fn installed_floor(fw: &FrameworkSet, key: &str) -> Option<String> {
    if let Some(f) = fw.find(key) {
        return Some(f.version.clone());
    }
    match key {
        "redscript" => Some("0.5.32".into()),
        _ => None,
    }
}

fn framework_mentions(lower: &str) -> Vec<(usize, &'static str, usize)> {
    let mut out: Vec<(usize, &'static str, usize)> = Vec::new();
    for spec in FRAMEWORK_SPECS {
        for alias in spec.aliases {
            let mut from = 0usize;
            while let Some(rel) = lower[from..].find(alias) {
                let pos = from + rel;
                let before_ok = lower[..pos]
                    .chars()
                    .last()
                    .map(|c| !c.is_ascii_alphanumeric())
                    .unwrap_or(true);
                let after_pos = pos + alias.len();
                let after_ok = lower[after_pos..]
                    .chars()
                    .next()
                    .map(|c| !c.is_ascii_alphanumeric())
                    .unwrap_or(true);
                if before_ok && after_ok {
                    out.push((pos, spec.key, after_pos));
                }
                from = pos + alias.len().max(1);
            }
        }
    }
    out.sort_by_key(|(p, _, _)| *p);
    out
}

fn read_version_after(lower: &str, end: usize) -> Option<(String, bool)> {
    let tail: String = lower[end..].chars().take(90).collect();
    let chars: Vec<char> = tail.chars().collect();
    let mut i = 0usize;
    let mut skipped = 0usize;
    while i < chars.len() {
        let c = chars[i];
        if c.is_ascii_digit() {
            break;
        }
        if c == '[' {
            // skip BBCode tags that sit between the framework name and its version
            if let Some(rel) = chars[i..].iter().position(|ch| *ch == ']') {
                if rel <= 90 {
                    i += rel + 1;
                    skipped += 1;
                    if skipped > 8 {
                        return None;
                    }
                    continue;
                }
            }
            return None;
        }
        let allowed = c.is_ascii_whitespace()
            || matches!(c, 'v' | '=' | '>' | '<' | '-' | ':' | '_' | '(' | '&' | ';' | '/')
            || "version".contains(c)
            || "nbs".contains(c);
        if !allowed {
            return None;
        }
        skipped += 1;
        if skipped > 40 {
            return None;
        }
        i += 1;
    }
    if i >= chars.len() {
        return None;
    }
    let mut ver = String::new();
    let mut j = i;
    while j < chars.len() && (chars[j].is_ascii_digit() || chars[j] == '.') {
        ver.push(chars[j]);
        j += 1;
    }
    let ver = ver.trim_matches('.').to_string();
    if ver.is_empty() || !ver.contains('.') {
        return None;
    }
    let trailing_plus = chars[j..].iter().take(4).any(|c| *c == '+');
    Some((ver, trailing_plus))
}

const FLOOR_CUES: &[&str] = &[
    "require",
    "minimum",
    "at least",
    "needed",
    "must have",
    "important",
    "or newer",
    "or higher",
    "or later",
    "or above",
    "2.5",
    "2.51",
    "tested with",
    "updated for",
    "works with",
    "supports",
];

struct MentionScan {
    bumps: Vec<(String, String, String)>,
    mentioned: HashMap<String, bool>,
}

fn scan_framework_versions(lower: &str, fw: &FrameworkSet) -> MentionScan {
    let mut bumps: Vec<(String, String, String)> = Vec::new();
    let mut mentioned: HashMap<String, bool> = HashMap::new();
    for (pos, key, alias_end) in framework_mentions(lower) {
        let ver = read_version_after(lower, alias_end);
        let entry = mentioned.entry(key.to_string()).or_insert(false);
        if let Some((ver, plus)) = &ver {
            *entry = true;
            if let Some(inst) = installed_floor(fw, key) {
                if version_gt(ver, &inst) {
                    let win = window_at(lower, pos, 250, 250).to_string();
                    let cue = *plus || FLOOR_CUES.iter().any(|c| win.contains(c));
                    if cue {
                        bumps.push((key.to_string(), ver.clone(), inst));
                    }
                }
            }
        }
    }
    bumps.sort();
    bumps.dedup();
    MentionScan { bumps, mentioned }
}

fn strip_port_noise(text: &str) -> String {
    let mut s = text.to_lowercase();
    for pat in ["<br />", "<br/>", "<br>", "[/*]", "[/list]", "[list]", "\n"] {
        s = s.replace(pat, "\n");
    }
    let mut out: Vec<String> = Vec::new();
    for seg in s.split('\n') {
        if seg.contains("thanks")
            || seg.contains("credit")
            || seg.contains("winmm.dll")
            || seg.contains("version.dll")
            || seg.contains("vc_redist")
            || seg.contains("redprelauncher.exe")
            || seg.contains("proton")
            || seg.contains("plugin examples")
        {
            continue;
        }
        out.push(seg.to_string());
    }
    out.join("\n")
}

fn contains_unplural(lower: &str, phrase: &str) -> bool {
    let mut from = 0;
    while let Some(rel) = lower[from..].find(phrase) {
        let pos = from + rel;
        let next = lower[pos + phrase.len()..].chars().next();
        if next != Some('s') {
            return true;
        }
        from = pos + phrase.len();
    }
    false
}

fn windows_exe_signal(lower: &str) -> bool {
    let mut from = 0;
    while let Some(rel) = lower[from..].find(".exe") {
        let pos = from + rel;
        let pre = window_at(lower, pos, 45, 0).to_lowercase();
        if [
            "run ",
            "open ",
            "drag ",
            "launch ",
            "double-click",
            "double click",
            "installer",
            "setup",
        ]
        .iter()
        .any(|k| pre.contains(k))
        {
            return true;
        }
        from = pos + 4;
    }
    false
}

fn native_plugin_phrase(lower: &str) -> bool {
    let mut from = 0usize;
    while let Some(rel) = lower[from..].find("native plugin") {
        let pos = from + rel;
        let tail = &lower[pos + "native plugin".len()..];
        if !tail.starts_with("s can") {
            return true;
        }
        from = pos + 1;
    }
    false
}

fn native_plugin_signal(text: &str) -> Option<String> {
    let cleaned = strip_port_noise(text);
    let lower = cleaned.to_lowercase();
    if lower.contains(".dll") {
        return Some("ships/needs a Windows .dll".into());
    }
    if lower.contains(".asi") {
        return Some("ships a Windows .asi plugin".into());
    }
    if lower.contains("red4ext/plugins") || lower.contains("red4ext\\plugins") {
        return Some("installs under red4ext/plugins (native plugin)".into());
    }
    if contains_unplural(&lower, "red4ext plugin") || native_plugin_phrase(&lower) {
        return Some("describes a RED4ext native plugin".into());
    }
    if lower.contains("runs directly on the engine") {
        return Some("runs directly on the engine (native code)".into());
    }
    if let Some(pos) = lower.find("c++") {
        let win = window_at(&lower, pos, 0, 30);
        if win.contains("plugin") {
            return Some("describes a C++ plugin".into());
        }
    }
    if windows_exe_signal(&lower) {
        return Some("Windows installer / .exe step".into());
    }
    None
}

fn known_issue_signal(
    mod_: &NexusMod,
    lower: &str,
    manifest: &[ModEntry],
) -> Vec<String> {
    let mut out = Vec::new();
    let head = format!(
        "{} {}",
        mod_.name.to_lowercase(),
        mod_.summary.clone().unwrap_or_default().to_lowercase()
    );
    let mentions_map = head.contains("map");
    let hires = [
        "4k",
        "8k",
        "16k",
        "32k",
        "hi-res",
        "high resolution",
        "high-res",
        "retexture",
        "re-render",
        "2d render",
    ]
    .iter()
    .any(|k| head.contains(k) || lower.contains(k));
    if mentions_map && hires {
        out.push("hi-res map retexture — flicker/stutter risk on this Mac renderer".into());
    }

    // conflict warning next to an installed manifest mod's name
    let cues = [
        "not compatible with",
        "incompatible with",
        "conflicts with",
        "conflict with",
        "can conflict with",
        "may conflict with",
        "will conflict with",
    ];
    let own = norm_name(&mod_.name);
    for m in manifest {
        let needle = m.name.to_lowercase();
        let n_norm = norm_name(&m.name);
        if n_norm.len() < 5 || needle.len() < 5 {
            continue;
        }
        if own.contains(&n_norm) || n_norm.contains(&own) {
            continue;
        }
        let mut from = 0;
        while let Some(rel) = lower[from..].find(&needle) {
            let pos = from + rel;
            let win = window_at(lower, pos, 160, 160);
            if cues.iter().any(|c| win.contains(c)) {
                out.push(format!("description warns it conflicts with {}", m.name));
                break;
            }
            from = pos + needle.len();
        }
        if out.len() >= 2 {
            break;
        }
    }

    // stale game-version claim
    let claims = [
        "compatible with game version 1.",
        "compatible with cyberpunk 2077 1.",
        "compatible with cyberpunk 1.",
        "in cyberpunk 2077 1.",
        "for game version 1.",
        "game version 1.6.1",
    ];
    let has_old = claims.iter().any(|c| lower.contains(c));
    let has_new = ["version 2.", "game version 2", "2.5", "2.51", "2.4", "2.3", "2.2", "2.1"]
        .iter()
        .any(|c| lower.contains(c));
    if has_old && !has_new {
        out.push("describes 1.x game compatibility only (no 2.x mention)".into());
    }
    out
}

fn contains_word(lower: &str, word: &str) -> bool {
    let mut from = 0usize;
    while let Some(rel) = lower[from..].find(word) {
        let pos = from + rel;
        let before_ok = lower[..pos]
            .chars()
            .last()
            .map(|c| !c.is_ascii_alphanumeric())
            .unwrap_or(true);
        let after_pos = pos + word.len();
        let after_ok = lower[after_pos..]
            .chars()
            .next()
            .map(|c| !c.is_ascii_alphanumeric())
            .unwrap_or(true);
        if before_ok && after_ok {
            return true;
        }
        from = pos + word.len().max(1);
    }
    false
}

fn payload_signal(lower: &str) -> bool {
    if contains_word(lower, "cet") || contains_word(lower, ".xl") || contains_word(lower, ".ini") {
        return true;
    }
    [
        ".archive",
        ".xl",
        ".reds",
        "redscript",
        "tweakxl",
        ".yaml",
        ".yml",
        ".tweak",
        ".lua",
        "cyber engine tweaks",
        "input.xml",
        ".ini",
        "red4ext",
        "codeware",
        "archivexl",
        "mod settings",
        "archive/pc/mod",
        "r6/scripts",
        "r6/tweaks",
        "r6/input",
    ]
    .iter()
    .any(|k| lower.contains(k))
}

/// The `mods.yaml` entry installed alongside this catalog mod, if any. Longest
/// normalized manifest name wins; `manifest_match` delegates here so the
/// classifier and the NEXUS counterpart block share one normalization.
/// Normalized-name match shared by forward and reverse manifest lookup.
/// Only exact normalized equality matches; name drift is handled explicitly by
/// the manifest `nexus:` modId alias (never by loose containment, which would
/// pull in translations/add-ons or parenthetical mentions like "TweakXL").
fn normalized_names_match(a: &str, b: &str) -> bool {
    !a.is_empty() && a == b
}

pub fn manifest_match_entry<'a>(
    mod_: &NexusMod,
    manifest: &'a [ModEntry],
) -> Option<&'a ModEntry> {
    // explicit nexus modId alias wins outright (name drift like
    // "NCA Lite - Standard Density" vs "NIGHT CITY ALIVE")
    if let Some(m) = manifest.iter().find(|m| m.nexus == Some(mod_.mod_id)) {
        return Some(m);
    }
    let own = norm_name(&mod_.name);
    if own.is_empty() {
        return None;
    }
    let mut best: Option<((u8, usize), &ModEntry)> = None;
    for m in manifest {
        let mn = norm_name(&m.name);
        if mn.len() < 5 {
            continue;
        }
        let matched = normalized_names_match(&own, &mn);
        if matched {
            let score = (u8::from(own != mn), own.len().abs_diff(mn.len()));
            if best.map(|(s, _)| score < s).unwrap_or(true) {
                best = Some((score, m));
            }
        }
    }
    best.map(|(_, m)| m)
}

pub fn manifest_match(mod_: &NexusMod, manifest: &[ModEntry]) -> Option<StatusKind> {
    manifest_match_entry(mod_, manifest).map(|m| m.kind)
}

/// Reverse of `manifest_match_entry`: the catalog candidate a manifest entry
/// points at. An explicit `nexus:` alias wins outright (same precedence as the
/// forward match), then the shared normalized-name containment rule. MODS
/// `[v] versions` uses this to jump to the right NEXUS row.
pub fn match_catalog_for_entry<'a>(entry: &ModEntry, catalog: &'a Catalog) -> Option<&'a NexusMod> {
    if let Some(id) = entry.nexus {
        if let Some(m) = catalog.mods.iter().find(|m| m.mod_id == id) {
            return Some(m);
        }
    }
    let own = norm_name(&entry.name);
    if own.is_empty() {
        return None;
    }
    let mut best: Option<((u8, usize), &NexusMod)> = None;
    for m in &catalog.mods {
        let mn = norm_name(&m.name);
        if mn.len() < 5 {
            continue;
        }
        let matched = normalized_names_match(&own, &mn);
        if matched {
            let score = (u8::from(own != mn), own.len().abs_diff(mn.len()));
            if best.map(|(s, _)| score < s).unwrap_or(true) {
                best = Some((score, m));
            }
        }
    }
    best.map(|(_, m)| m)
}

/// Files ordered newest-first for the VERSIONS block and versions overlay:
/// version descending, then upload date descending, then name.
pub fn files_newest_first(files: &[ModFile]) -> Vec<&ModFile> {
    let mut out: Vec<&ModFile> = files.iter().collect();
    out.sort_by(|a, b| {
        let av = a.version.as_deref().unwrap_or("");
        let bv = b.version.as_deref().unwrap_or("");
        if version_gt(av, bv) {
            std::cmp::Ordering::Less
        } else if version_gt(bv, av) {
            std::cmp::Ordering::Greater
        } else {
            b.uploaded_time
                .cmp(&a.uploaded_time)
                .then_with(|| a.name.cmp(&b.name))
        }
    });
    out
}

/// Display name for a ModFile: the basename of `uri` when it carries a
/// filename (live data returns "Equipment-EX-6945-1-3-1-....zip"), else `name`.
pub fn file_display_name(f: &ModFile) -> Option<String> {
    if let Some(uri) = f.uri.as_deref() {
        let base = uri
            .split(['?', '#'])
            .next()
            .unwrap_or(uri)
            .trim_end_matches(['/', '\\'])
            .rsplit(['/', '\\'])
            .next()
            .unwrap_or("")
            .trim();
        if !base.is_empty() && base != "." && base != ".." {
            return Some(base.to_string());
        }
    }
    f.name
        .as_deref()
        .map(str::trim)
        .filter(|n| !n.is_empty())
        .map(|n| n.to_string())
}

const GAME_251_SOFT: &str = "targets game 2.51 — unverified on our 2.5.0";

/// True when the text mentions game version 2.51 as a standalone version
/// (not inside e.g. 1.2.51 or 2.51.1).
fn mentions_game_251(lower: &str) -> bool {
    let needle = "2.51";
    let mut from = 0usize;
    while let Some(rel) = lower[from..].find(needle) {
        let pos = from + rel;
        let before = lower[..pos].chars().last();
        let after = lower[pos + needle.len()..].chars().next();
        let before_ok = before
            .map(|c| !c.is_ascii_digit() && c != '.')
            .unwrap_or(true);
        // a trailing full stop ("2.51.") is sentence punctuation; "2.51.1" is not 2.51
        let after_ok = match after {
            Some('.') => {
                let rest = &lower[pos + needle.len() + 1..];
                !rest
                    .chars()
                    .next()
                    .map(|c| c.is_ascii_digit())
                    .unwrap_or(false)
            }
            Some(c) => !c.is_ascii_digit(),
            None => true,
        };
        if before_ok && after_ok {
            return true;
        }
        from = pos + needle.len();
    }
    false
}

const SKIP_FRAMEWORK_IDS: &[u64] = &[107, 1511, 2380, 4197, 4198, 7780, 4885, 4575, 13378, 14139];

fn is_desktop_tool(name: &str) -> bool {
    let n = name.to_lowercase();
    [
        "wolvenkit",
        "save editor",
        "cybercat",
        "mod manager",
        "cyberconsole",
        "conflict checker",
    ]
    .iter()
    .any(|k| n.contains(k))
}

/// Newest cached file version strictly older than `latest`, if any parses.
fn newest_older_version(latest: &str, files: &ModFiles) -> Option<String> {
    if parse_version(latest).is_empty() {
        return None;
    }
    let mut best: Option<String> = None;
    for f in &files.files {
        let Some(ver) = f.version.as_deref() else {
            continue;
        };
        if parse_version(ver).is_empty() || !version_gt(latest, ver) {
            continue;
        }
        if best.as_deref().map(|b| version_gt(ver, b)).unwrap_or(true) {
            best = Some(ver.to_string());
        }
    }
    best
}

fn older_version_available(mod_: &NexusMod, files: &FilesCache) -> Option<String> {
    let latest = mod_.version.as_deref()?;
    let cached = files.get(mod_.mod_id)?;
    newest_older_version(latest, cached)
}

/// Metadata-only compatibility read against the installed macOS stack.
/// First matching tier wins.
pub fn classify(
    mod_: &NexusMod,
    fw: &FrameworkSet,
    manifest: &[ModEntry],
    files: &FilesCache,
) -> Classification {
    let text = mod_.text_blob();
    let lower = text.to_lowercase();
    let req_nodes = mod_.req_nodes();
    let manifest_status = manifest_match(mod_, manifest);
    let mut base_soft: Vec<String> = Vec::new();
    if mentions_game_251(&lower) {
        base_soft.push(GAME_251_SOFT.to_string());
    }

    if SKIP_FRAMEWORK_IDS.contains(&mod_.mod_id) {
        // These are the ported stack itself (RED4ext, TweakXL, ArchiveXL,
        // Codeware, CET, Mod Settings, ...). The Nexus download is a Windows
        // DLL/PE distribution; what runs here is a custom arm64 dylib port at
        // a pinned version with its own address DB and guards. Installing the
        // Nexus file would break the install - this is never a drop-in.
        let mut reasons = vec![
            "part of the installed stack as a custom macOS port at a pinned version".into(),
            "the Nexus download is a Windows build - do NOT drop it in (replaces the ported dylib)"
                .into(),
        ];
        reasons.extend(base_soft.iter().cloned());
        return Classification {
            tier: Tier::PortedStack,
            reasons,
            reqs: Vec::new(),
            manifest_status,
            soft: base_soft,
        };
    }
    if is_desktop_tool(&mod_.name) {
        let mut reasons = vec!["desktop tool, not an in-game mod".into()];
        reasons.extend(base_soft.iter().cloned());
        return Classification {
            tier: Tier::Unknown,
            reasons,
            reqs: Vec::new(),
            manifest_status,
            soft: base_soft,
        };
    }

    let mut port: Vec<String> = Vec::new();
    let mut issue: Vec<String> = Vec::new();
    let mut bump: Vec<String> = Vec::new();
    let mut dep: Vec<String> = Vec::new();
    let mut soft: Vec<String> = base_soft;
    let mut reqs: Vec<ReqView> = Vec::new();
    let mut unstated_floors: Vec<String> = Vec::new();

    // 1. native plugin / Windows-only signals from the text
    if let Some(reason) = native_plugin_signal(&text) {
        port.push(reason);
    }

    // 2. framework version floors stated in the description
    let scan = scan_framework_versions(&lower, fw);
    for (key, ver, inst) in &scan.bumps {
        let line = format!("{key} ≥ {ver} (installed {inst})");
        if !bump.contains(&line) {
            bump.push(line);
        }
    }

    // 3. structured requirement graph
    let mut req_norm_names: Vec<String> = Vec::new();
    for node in &req_nodes {
        let name = node.mod_name.clone().unwrap_or_default();
        let notes = node.notes.clone().unwrap_or_default();
        let external = node.external_requirement.unwrap_or(false);
        req_norm_names.push(norm_name(&name));

        // REDmod: Windows-only mod loader
        if norm_name(&name).contains("redmod") {
            reqs.push(ReqView {
                name: name.clone(),
                detail: "REDmod is not available on macOS".into(),
                status: ReqStatus::Missing,
            });
            port.push("requires REDmod (Windows-only)".into());
            continue;
        }
        // Input Loader: ported as a repo tool
        if norm_name(&name) == "inputloader" {
            reqs.push(ReqView {
                name,
                detail: "ported: tools/input_loader_mac.py".into(),
                status: ReqStatus::Ok,
            });
            continue;
        }
        // frameworks in our stack (plus redscript)
        if let Some(fkey) = match_framework_name(&name) {
            if let Some(inst) = installed_floor(fw, fkey) {
                let mut detail = format!("installed {inst}");
                let mut status = ReqStatus::Ok;
                let mut floor_stated = false;
                for (k, ver, i) in &scan.bumps {
                    if k.eq_ignore_ascii_case(fkey) {
                        status = ReqStatus::Bump;
                        detail = format!("needs ≥ {ver} · installed {i}");
                        floor_stated = true;
                    }
                }
                // requirement notes can carry a version floor too
                let note_lower = notes.to_lowercase();
                for (_pos, k, alias_end) in framework_mentions(&note_lower) {
                    if k.eq_ignore_ascii_case(fkey) {
                        floor_stated = true;
                        if let Some((ver, _)) = read_version_after(&note_lower, alias_end) {
                            if version_gt(&ver, &inst) {
                                status = ReqStatus::Bump;
                                detail = format!("needs ≥ {ver} · installed {inst}");
                                let line = format!("{fkey} ≥ {ver} (installed {inst})");
                                if !bump.contains(&line) {
                                    bump.push(line);
                                }
                            }
                        }
                    }
                }
                if !floor_stated && !scan.mentioned.get(fkey).copied().unwrap_or(false) {
                    unstated_floors.push(fkey.to_string());
                }
                reqs.push(ReqView {
                    name: fkey.to_string(),
                    detail,
                    status,
                });
                continue;
            }
        }
        // a mod already tracked in mods.yaml
        let manifest_dep = manifest.iter().find(|m| {
            let mn = norm_name(&m.name);
            let rn = norm_name(&name);
            !mn.is_empty()
                && (rn == mn || (mn.len() >= 5 && rn.contains(&mn)))
        });
        if let Some(m) = manifest_dep {
            let (detail, status) = match m.kind {
                StatusKind::Installed => ("installed in mods.yaml".into(), ReqStatus::Ok),
                StatusKind::Deferred => ("deferred in mods.yaml".into(), ReqStatus::Info),
                StatusKind::Quarantined => ("quarantined in mods.yaml".into(), ReqStatus::Info),
                StatusKind::Other => ("declared in mods.yaml".into(), ReqStatus::Info),
            };
            if status == ReqStatus::Missing {
                dep.push(format!("requires {name} ({detail})"));
            }
            if matches!(m.kind, StatusKind::Deferred | StatusKind::Quarantined) {
                soft.push(format!("requires {name} — {detail}"));
            }
            reqs.push(ReqView { name, detail, status });
            continue;
        }
        if notes.to_lowercase().contains("optional") {
            reqs.push(ReqView {
                name,
                detail: "optional — not required".into(),
                status: ReqStatus::Info,
            });
            continue;
        }
        // a mod in the same catalog we have not installed
        if external {
            reqs.push(ReqView {
                name: name.clone(),
                detail: "external requirement".into(),
                status: ReqStatus::Missing,
            });
            dep.push(format!("external requirement: {name}"));
        } else {
            reqs.push(ReqView {
                name: name.clone(),
                detail: "not installed".into(),
                status: ReqStatus::Missing,
            });
            dep.push(format!("requires {name}"));
        }
    }

    // RED4ext as the only requirement is the native-plugin signature
    if req_norm_names.len() == 1 && req_norm_names[0] == "red4ext" {
        port.push("requires RED4ext only (ships a native plugin)".into());
    }

    // 4. known issues
    for reason in known_issue_signal(mod_, &lower, manifest) {
        if !issue.contains(&reason) {
            issue.push(reason);
        }
    }

    // 5. soft flags (do not change the tier)
    if !unstated_floors.is_empty() && port.is_empty() && bump.is_empty() {
        unstated_floors.sort();
        unstated_floors.dedup();
        soft.push(format!(
            "floor unstated for {} — metadata lists no minimum version",
            unstated_floors.join(", ")
        ));
    }
    if ["4k texture", "8k texture", "4k skin", "8k skin", "4k body", "8k body", "4k retexture", "8k retexture"]
        .iter()
        .any(|k| lower.contains(k))
    {
        soft.push("heavy 4K/8K texture replacer — watch load time and VRAM on this Mac".into());
    }
    if let Some(status) = manifest_status {
        let overlay = match status {
            StatusKind::Installed => "already installed in mods.yaml",
            StatusKind::Deferred => "deferred in mods.yaml",
            StatusKind::Quarantined => "quarantined in mods.yaml",
            StatusKind::Other => "listed in mods.yaml",
        };
        soft.push(overlay.to_string());
    }

    // 6. tier (first match wins)
    let (tier, mut reasons) = if !port.is_empty() {
        (Tier::NeedsPort, port)
    } else if !issue.is_empty() {
        (Tier::KnownIssue, issue.clone())
    } else if !bump.is_empty() {
        match older_version_available(mod_, files) {
            Some(older) => {
                soft.push("version pick required".into());
                (
                    Tier::FitOld,
                    vec![format!(
                        "latest needs {}; {older} available — floors unverified until plan",
                        bump.join(", ")
                    )],
                )
            }
            None => (Tier::NeedsBump, bump.clone()),
        }
    } else if !dep.is_empty() {
        (Tier::NeedsDep, dep.clone())
    } else if !req_nodes.is_empty() || payload_signal(&lower) {
        (
            Tier::DropIn,
            vec![
                "metadata-only screen: no blocking signal found".into(),
                "not a guarantee - run the admission gates (tweak_lint, scc, boot, "
                    .into(),
                "in-game check) before calling it working".into(),
            ],
        )
    } else {
        (
            Tier::Unknown,
            vec!["no requirements and no file-type signal in metadata".into()],
        )
    };

    // keep secondary reasons visible so a "why" is always answerable
    let soft_flags = soft.clone();
    let mut extra: Vec<String> = Vec::new();
    for line in soft {
        extra.push(line);
    }
    // if the tier is not the strictest, still surface other findings
    for group in [&issue, &bump, &dep] {
        for line in group.iter() {
            if !reasons.contains(line) && tier != Tier::NeedsPort && tier != Tier::KnownIssue {
                extra.push(line.clone());
            }
        }
    }
    reasons.truncate(4);
    extra.truncate(4);
    reasons.extend(extra);

    Classification {
        tier,
        reasons,
        reqs,
        manifest_status,
        soft: soft_flags,
    }
}

// ------------------------------------------------------------------- catalog

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
pub struct QuotaInfo {
    pub daily_remaining: Option<u64>,
    pub hourly_remaining: Option<u64>,
    pub daily_limit: Option<u64>,
    pub hourly_limit: Option<u64>,
    pub daily_reset: Option<String>,
    pub hourly_reset: Option<String>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
pub struct StateInfo {
    pub last_fetch: Option<String>,
    pub fetched: Option<u64>,
    pub total: Option<u64>,
    pub offset: Option<u64>,
    pub requests: Option<u64>,
    pub note: Option<String>,
    pub quota: Option<QuotaInfo>,
    pub detailed: Option<u64>,
}

#[derive(Clone, Debug)]
pub struct Catalog {
    pub path: PathBuf,
    pub source_name: String,
    pub mods: Vec<NexusMod>,
    pub loaded_at: u64,
    pub state: Option<StateInfo>,
    pub parse_errors: usize,
}

/// Default freshness window: catalogue entries not updated within three years
/// are considered stale and hidden by default.
pub const MAX_AGE_DAYS: u64 = 1095;

/// Freshness window in days, honouring `MACWALL_NEXUS_MAX_AGE_DAYS`.
pub fn max_age_days() -> u64 {
    std::env::var("MACWALL_NEXUS_MAX_AGE_DAYS")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(MAX_AGE_DAYS)
}

fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap_year(year) => 29,
        2 => 28,
        _ => 0,
    }
}

/// Days since 1970-01-01 for a proleptic Gregorian civil date (Howard
/// Hinnant's algorithm; correct across leap years and century boundaries).
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = if month > 2 {
        month as i64 - 3
    } else {
        month as i64 + 9
    };
    let doy = (153 * mp + 2) / 5 + day as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Parse an ISO `YYYY-MM-DDTHH:MM:SSZ` timestamp into Unix epoch seconds.
fn parse_iso_secs(text: &str) -> Option<u64> {
    let s = text.trim();
    let bytes = s.as_bytes();
    if bytes.len() != 20 {
        return None;
    }
    if bytes[4] != b'-'
        || bytes[7] != b'-'
        || bytes[10] != b'T'
        || bytes[13] != b':'
        || bytes[16] != b':'
        || bytes[19] != b'Z'
    {
        return None;
    }
    let digits = |a: usize, b: usize| s.get(a..b)?.parse::<u64>().ok();
    let year = digits(0, 4)? as i64;
    let month = digits(5, 7)? as u32;
    let day = digits(8, 10)? as u32;
    let hour = digits(11, 13)?;
    let minute = digits(14, 16)?;
    let second = digits(17, 19)?;
    if !(1..=12).contains(&month) || day == 0 || day > days_in_month(year, month) {
        return None;
    }
    if hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    let days = days_from_civil(year, month, day);
    if days < 0 {
        return None;
    }
    Some(days as u64 * 86_400 + hour * 3_600 + minute * 60 + second)
}

/// True when `updated_at` (else `created_at`) falls within `max_age_days` of
/// `now_secs`. Missing or unparseable dates are stale.
pub fn is_fresh(m: &NexusMod, now_secs: u64, max_age_days: u64) -> bool {
    let stamp = m
        .updated_at
        .as_deref()
        .or(m.created_at.as_deref())
        .and_then(parse_iso_secs);
    let Some(stamp) = stamp else {
        return false;
    };
    let limit = max_age_days.saturating_mul(86_400);
    now_secs.saturating_sub(stamp) <= limit
}

pub fn index_path(root: &Path) -> PathBuf {
    root.join("cache/nexus/index.jsonl")
}

pub fn catalog_path(root: &Path) -> PathBuf {
    root.join("cache/nexus/catalog.jsonl")
}

pub fn sample_path(root: &Path) -> PathBuf {
    root.join("cache/nexus/sample.jsonl")
}

pub fn load_catalog(root: &Path) -> Option<Catalog> {
    let mut path = index_path(root);
    if !path.exists() {
        path = catalog_path(root);
        if !path.exists() {
            path = sample_path(root);
            if !path.exists() {
                return None;
            }
        }
    }
    let text = fs::read_to_string(&path).ok()?;
    let mut by_id: HashMap<u64, NexusMod> = HashMap::new();
    let mut order: Vec<u64> = Vec::new();
    let mut parse_errors = 0usize;
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        match serde_json::from_str::<NexusMod>(line) {
            Ok(m) => {
                let id = m.mod_id;
                if !by_id.contains_key(&id) {
                    order.push(id);
                }
                by_id.insert(id, m);
            }
            Err(_) => parse_errors += 1,
        }
    }
    let mut mods: Vec<NexusMod> = order.into_iter().filter_map(|id| by_id.remove(&id)).collect();
    if path == index_path(root) {
        // Compact index rows omit descriptions/requirements until Stage B
        // upgrades them; enrich from the raw catalog cache when it exists so
        // classification and detail stay complete even before detail fetch.
        let raw_path = catalog_path(root);
        if let Ok(raw_text) = fs::read_to_string(&raw_path) {
            let mut raw_by_id: HashMap<u64, NexusMod> = HashMap::new();
            for line in raw_text.lines() {
                let line = line.trim();
                if line.is_empty() {
                    continue;
                }
                if let Ok(raw) = serde_json::from_str::<NexusMod>(line) {
                    raw_by_id.insert(raw.mod_id, raw);
                }
            }
            for m in mods.iter_mut() {
                let Some(raw) = raw_by_id.get(&m.mod_id) else {
                    continue;
                };
                if m.description.is_none() {
                    m.description = raw.description.clone();
                }
                if m.mod_requirements.is_none() {
                    m.mod_requirements = raw.mod_requirements.clone();
                }
                if m.tags.is_empty() {
                    m.tags = raw.tags.clone();
                }
                if m.mod_category.is_none() {
                    m.mod_category = raw.mod_category.clone();
                }
                if m.summary.is_none() {
                    m.summary = raw.summary.clone();
                }
                if m.category.is_none() {
                    m.category = raw.category.clone();
                }
                if m.created_at.is_none() {
                    m.created_at = raw.created_at.clone();
                }
                if m.updated_at.is_none() {
                    m.updated_at = raw.updated_at.clone();
                }
                if m.adult_content.is_none() {
                    m.adult_content = raw.adult_content;
                }
                if m.version.is_none() {
                    m.version = raw.version.clone();
                }
            }
        }
    }
    let state_text = fs::read_to_string(root.join("cache/nexus/state.json")).ok();
    let state = state_text.and_then(|t| serde_json::from_str::<StateInfo>(&t).ok());
    let source_name = path
        .file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_default();
    Some(Catalog {
        loaded_at: mtime_secs(&path).unwrap_or(0),
        path,
        source_name,
        mods,
        state,
        parse_errors,
    })
}

pub fn files_cache_dir(root: &Path) -> PathBuf {
    root.join("cache/nexus/files")
}

/// Read cache/nexus/files/<modId>.json into memory. Missing or malformed files are
/// skipped: without a files cache the classifier keeps its metadata-only tier.
pub fn load_files_cache(root: &Path) -> FilesCache {
    let mut cache = FilesCache::default();
    let Ok(rd) = fs::read_dir(files_cache_dir(root)) else {
        return cache;
    };
    for entry in rd.flatten() {
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("json") {
            continue;
        }
        let Ok(text) = fs::read_to_string(&path) else {
            continue;
        };
        let Ok(parsed) = serde_json::from_str::<ModFiles>(&text) else {
            continue;
        };
        cache.by_mod.insert(parsed.mod_id, parsed);
    }
    cache
}

pub fn api_key_present(root: &Path) -> bool {
    let check = |p: &Path| {
        fs::read_to_string(p)
            .map(|t| t.contains("NEXUS_API_KEY") && !t.trim().is_empty())
            .unwrap_or(false)
    };
    if check(&root.join(".nexus.env")) {
        return true;
    }
    if let Ok(home) = std::env::var("HOME") {
        if check(&PathBuf::from(&home).join(".config/nexus.env")) {
            return true;
        }
    }
    std::env::var("NEXUS_API_KEY")
        .map(|v| !v.trim().is_empty())
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::Framework;

    fn fw_set() -> FrameworkSet {
        let mut plugins = Vec::new();
        for (key, version) in [
            ("TweakXL", "1.11.4"),
            ("ArchiveXL", "1.27.4"),
            ("Codeware", "1.21.2"),
            ("CET", "1.38.1"),
            ("Mod Settings", "0.2.30"),
        ] {
            plugins.push(Framework {
                key: key.into(),
                label: key.into(),
                version: version.into(),
                dir: key.into(),
                present: true,
                log_mtime: None,
                manifest_id: None,
            });
        }
        FrameworkSet {
            loader: Some(Framework {
                key: "RED4ext".into(),
                label: "RED4ext".into(),
                version: "1.29.1".into(),
                dir: "red4ext".into(),
                present: true,
                log_mtime: None,
                manifest_id: None,
            }),
            plugins,
        }
    }

    fn mk(id: u64, name: &str, desc: &str) -> NexusMod {
        NexusMod {
            mod_id: id,
            name: name.into(),
            description: Some(desc.into()),
            ..Default::default()
        }
    }

    #[test]
    fn version_compare_works() {
        assert!(version_gt("1.29.0", "1.27.4"));
        assert!(version_gt("1.39.0", "1.38.1"));
        assert!(!version_gt("0.5.8", "0.5.32"));
        assert!(!version_gt("1.21", "1.21.2"));
        assert!(version_gt("1.22", "1.21.2"));
    }

    #[test]
    fn bbcode_version_floor_is_a_bump() {
        let fw = fw_set();
        let m = mk(
            6945,
            "Equipment-EX",
            "all requirements <br />[url=https://www.nexusmods.com/cyberpunk2077/mods/4198][color=#e3dee0]ArchiveXL[/color][/url] 1.29.0+ <br />[url=x][color=#fff]Codeware[/color][/url] 1.22.0+",
        );
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::NeedsBump, "reasons: {:?}", c.reasons);
    }

    #[test]
    fn map_texture_is_known_issue() {
        let fw = fw_set();
        let m = mk(17811, "Realistic Map 4K", "A 4k map retexture for the world map.");
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::KnownIssue, "reasons: {:?}", c.reasons);
    }

    #[test]
    fn asi_plugin_is_a_port() {
        let fw = fw_set();
        let m = mk(5176, "cybercmd", "Drop cybercmd.asi next to the game executable.");
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::NeedsPort, "reasons: {:?}", c.reasons);
    }

    #[test]
    fn red4ext_plugins_path_is_a_port_even_with_cet() {
        let fw = fw_set();
        let m = mk(
            987654,
            "Some Native Mod",
            "Requires Cyber Engine Tweaks 1.39.0+. Put it in <Cyberpunk 2077>/red4ext/plugins/SomeNativeMod.",
        );
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::NeedsPort, "reasons: {:?}", c.reasons);
    }

    #[test]
    fn native_plugins_can_is_not_a_port() {
        let fw = fw_set();
        let m = mk(
            32312,
            "RedFunctions",
            "0.23.0 - native plugins can ask for the game version. Uses redscript and red4ext.",
        );
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_ne!(c.tier, Tier::NeedsPort, "reasons: {:?}", c.reasons);
    }

    #[test]
    fn missing_dependency_is_needs_dep() {
        let fw = fw_set();
        let mut m = mk(3518, "Native Settings UI", "A redscript settings library.");
        m.description = Some("Requires ArchiveXL. Also requires Something Missing.".into());
        m.mod_requirements = Some(ModRequirements {
            nexus_requirements: Some(ReqPage {
                total_count: Some(2),
                nodes: Some(vec![
                    ReqNode {
                        mod_name: Some("ArchiveXL".into()),
                        ..Default::default()
                    },
                    ReqNode {
                        mod_name: Some("Something Missing".into()),
                        ..Default::default()
                    },
                ]),
            }),
            dlc_requirements: None,
        });
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::NeedsDep, "reasons: {:?}", c.reasons);
    }

    #[test]
    fn framework_mods_are_ported_stack_never_drop_in() {
        let fw = fw_set();
        let m = mk(107, "Cyber Engine Tweaks", "Framework that uses .dll on Windows.");
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::PortedStack, "reasons: {:?}", c.reasons);
        // The Windows-DLL signal must not push a stack framework to NEEDS PORT:
        // the PortedStack short-circuit runs first.
        assert!(c.reasons.iter().any(|r| r.contains("do NOT drop it in")));
    }

    #[test]
    fn no_signal_is_unknown() {
        let fw = fw_set();
        let m = mk(999999, "Mystery Mod", "A nice thing for the game.");
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::Unknown, "reasons: {:?}", c.reasons);
    }

    // Fixture mirroring cache/nexus/files/6945.json as written by tools/nexus_files.py.
    const FIXTURE_FILES_6945: &str = r#"{
      "modId": 6945,
      "fetchedAt": "2026-12-18T15:00:00Z",
      "files": [
        {"name": "Equipment-EX 1.3.3", "version": "1.3.3", "category": "MAIN",
         "detectedFileExtension": ".zip", "size": 2560, "sizeInBytes": 2621440,
         "uri": "https://www.nexusmods.com/cyberpunk2077/mods/6945", "modId": 6945,
         "fileId": 100001, "uploadedTime": "2026-11-25T20:14:07Z"},
        {"name": "Equipment-EX 1.3.1", "version": "1.3.1", "category": "MAIN",
         "detectedFileExtension": ".zip", "size": 2500, "sizeInBytes": 2560000,
         "uri": "https://www.nexusmods.com/cyberpunk2077/mods/6945", "modId": 6945,
         "fileId": 100000, "uploadedTime": "2026-08-01T10:00:00Z"},
        {"name": "Equipment-EX 1.2.9", "version": "1.2.9", "category": "OPTIONAL",
         "detectedFileExtension": ".zip", "size": 1800, "sizeInBytes": 1843200,
         "uri": "https://www.nexusmods.com/cyberpunk2077/mods/6945", "modId": 6945,
         "fileId": 99999, "uploadedTime": "2025-03-12T08:30:00Z"}
      ]
    }"#;

    fn files_with(parsed: ModFiles) -> FilesCache {
        let mut cache = FilesCache::default();
        cache.by_mod.insert(parsed.mod_id, parsed);
        cache
    }

    fn equipment_ex() -> NexusMod {
        let mut m = mk(
            6945,
            "Equipment-EX",
            "all requirements <br />ArchiveXL 1.29.0+ <br />Codeware 1.22.0+",
        );
        m.version = Some("1.3.3".into());
        m
    }

    #[test]
    fn fit_old_tier_sits_between_needs_dep_and_needs_bump() {
        let tiers = Tier::all();
        assert_eq!(tiers.len(), 8);
        let fit = tiers.iter().position(|t| *t == Tier::FitOld).expect("FitOld in all");
        assert_eq!(tiers[fit - 1], Tier::NeedsDep);
        assert_eq!(tiers[fit + 1], Tier::NeedsBump);
        assert_eq!(Tier::FitOld.glyph(), "▼");
        assert_eq!(Tier::FitOld.label(), "viable @ older");
        for (i, t) in tiers.iter().enumerate() {
            assert_eq!(t.index(), i, "index mismatch for {t:?}");
        }
    }

    #[test]
    fn needs_bump_without_files_cache_stays_needs_bump() {
        let fw = fw_set();
        let c = classify(&equipment_ex(), &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::NeedsBump, "reasons: {:?}", c.reasons);
    }

    #[test]
    fn needs_bump_with_older_file_is_fit_old() {
        let fw = fw_set();
        let parsed: ModFiles =
            serde_json::from_str(FIXTURE_FILES_6945).expect("files fixture parses");
        let cache = files_with(parsed);
        let c = classify(&equipment_ex(), &fw, &[], &cache);
        assert_eq!(c.tier, Tier::FitOld, "reasons: {:?}", c.reasons);
        let first = c.reasons.first().expect("reason line");
        assert!(first.contains("latest needs"), "floor not named: {first}");
        assert!(
            first.contains("1.3.1 available"),
            "newest older version not named: {first}"
        );
        assert!(first.contains("floors unverified until plan"), "caveat missing: {first}");
        assert!(
            c.soft.iter().any(|s| s == "version pick required"),
            "soft flag missing: {:?}",
            c.soft
        );
    }

    #[test]
    fn files_without_an_older_version_keep_needs_bump() {
        let fw = fw_set();
        let parsed: ModFiles = serde_json::from_str(
            r#"{"modId": 6945, "fetchedAt": "2026-12-18T15:00:00Z",
                "files": [{"name": "Equipment-EX 1.3.3", "version": "1.3.3"},
                          {"name": "Equipment-EX 1.3.3 hotfix", "version": "1.3.3"}]}"#,
        )
        .expect("fixture parses");
        let cache = files_with(parsed);
        let c = classify(&equipment_ex(), &fw, &[], &cache);
        assert_eq!(c.tier, Tier::NeedsBump, "reasons: {:?}", c.reasons);
        assert!(c.soft.iter().all(|s| s != "version pick required"));
    }

    #[test]
    fn files_cache_never_reclassifies_port_issue_or_stack() {
        let fw = fw_set();
        let cache_for = |id: u64| {
            files_with(ModFiles {
                mod_id: id,
                fetched_at: Some("2026-12-18T15:00:00Z".into()),
                files: vec![ModFile {
                    version: Some("0.9.0".into()),
                    ..Default::default()
                }],
            })
        };
        let mut port = mk(5176, "cybercmd", "Drop cybercmd.asi next to the game executable.");
        port.version = Some("2.0.0".into());
        assert_eq!(
            classify(&port, &fw, &[], &cache_for(5176)).tier,
            Tier::NeedsPort
        );

        let mut issue = mk(17811, "Realistic Map 4K", "A 4k map retexture for the world map.");
        issue.version = Some("2.0.0".into());
        assert_eq!(
            classify(&issue, &fw, &[], &cache_for(17811)).tier,
            Tier::KnownIssue
        );

        let mut stack = mk(4197, "TweakXL", "TweakDB modifications loader.");
        stack.version = Some("1.13.0".into());
        assert_eq!(
            classify(&stack, &fw, &[], &cache_for(4197)).tier,
            Tier::PortedStack
        );
    }

    #[test]
    fn game_251_mention_is_soft_only() {
        let fw = fw_set();
        let m = mk(
            31337,
            "Some Archive Mod",
            "Updated for game version 2.51. Drop the .archive into archive/pc/mod.",
        );
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::DropIn, "soft flag must not force a tier: {:?}", c.reasons);
        assert!(
            c.soft.iter().any(|s| s == "targets game 2.51 — unverified on our 2.5.0"),
            "soft flags: {:?}",
            c.soft
        );
        assert!(
            c.reasons.iter().any(|s| s.contains("2.51")),
            "reason lines: {:?}",
            c.reasons
        );
    }

    #[test]
    fn game_251_only_matches_standalone_version() {
        let fw = fw_set();
        let m = mk(
            31338,
            "Versioned Archive",
            "Mod version 1.2.51 includes .archive files for the base game.",
        );
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert!(
            c.soft.iter().all(|s| !s.contains("2.51")),
            "1.2.51 must not read as game 2.51: {:?}",
            c.soft
        );
    }

    #[test]
    fn game_251_soft_flag_survives_ported_stack_short_circuit() {
        let fw = fw_set();
        let m = mk(
            4197,
            "TweakXL",
            "TweakDB modifications loader. Works on Cyberpunk 2077 2.51+ with RED4ext 1.32.0+.",
        );
        let c = classify(&m, &fw, &[], &FilesCache::default());
        assert_eq!(c.tier, Tier::PortedStack, "reasons: {:?}", c.reasons);
        assert!(
            c.soft.iter().any(|s| s.contains("targets game 2.51")),
            "soft flags: {:?}",
            c.soft
        );
    }

    #[test]
    fn manifest_match_entry_reuses_normalization() {
        let m = mk(4210, "Always First Equip", "A mod.");
        let entries = vec![ModEntry {
            id: "always_first_equip".into(),
            name: "Always First Equip".into(),
            version: "2.2.3".into(),
            status: "installed".into(),
            kind: StatusKind::Installed,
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
        }];
        let hit = manifest_match_entry(&m, &entries).expect("manifest match");
        assert_eq!(hit.id, "always_first_equip");
        assert_eq!(manifest_match(&m, &entries), Some(StatusKind::Installed));
    }

    #[test]
    fn file_display_name_prefers_uri_basename() {
        let live = ModFile {
            name: Some("Equipment-EX".into()),
            version: Some("1.3.1".into()),
            uri: Some("Equipment-EX-6945-1-3-1-2026.zip".into()),
            ..Default::default()
        };
        assert_eq!(
            file_display_name(&live).as_deref(),
            Some("Equipment-EX-6945-1-3-1-2026.zip")
        );
        let url = ModFile {
            uri: Some("https://example.invalid/files/Mod-1.zip?dl=1".into()),
            ..Default::default()
        };
        assert_eq!(file_display_name(&url).as_deref(), Some("Mod-1.zip"));
        let fallback = ModFile {
            name: Some("Equipment-EX 1.3.1".into()),
            uri: None,
            ..Default::default()
        };
        assert_eq!(file_display_name(&fallback).as_deref(), Some("Equipment-EX 1.3.1"));
    }

    #[test]
    fn files_cache_loader_accepts_string_and_mixed_size_in_bytes() {
        let dir = std::env::temp_dir().join(format!(
            "macwall-files-str-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let files_dir = files_cache_dir(&dir);
        fs::create_dir_all(&files_dir).unwrap();
        // live API returns sizeInBytes as a JSON string; fixtures may be numeric or absent
        fs::write(
            files_dir.join("107.json"),
            r#"{"modId": 107, "fetchedAt": "2026-12-18T15:00:00Z", "files": [
                {"name": "Release", "version": "1.0", "category": "MAIN", "size": 126,
                 "sizeInBytes": "129213", "uri": "Release-107-1-0-1.zip", "modId": 107, "fileId": 1},
                {"name": "Numeric", "version": "0.9", "category": "OLD", "sizeInBytes": 2048, "fileId": 2},
                {"name": "Missing", "version": "0.8", "category": "OLD", "fileId": 3}
            ]}"#,
        )
        .unwrap();
        let cache = load_files_cache(&dir);
        let entry = cache.get(107).expect("string-size fixture loaded");
        assert_eq!(entry.files.len(), 3);
        assert_eq!(entry.files[0].size_in_bytes, Some(129_213));
        assert_eq!(entry.files[1].size_in_bytes, Some(2048));
        assert_eq!(entry.files[2].size_in_bytes, None);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn files_cache_loader_reads_fixture_dir() {
        let dir = std::env::temp_dir().join(format!(
            "macwall-files-cache-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let files_dir = files_cache_dir(&dir);
        fs::create_dir_all(&files_dir).unwrap();
        fs::write(files_dir.join("6945.json"), FIXTURE_FILES_6945).unwrap();
        fs::write(files_dir.join("bad.json"), "{ not json").unwrap();
        let cache = load_files_cache(&dir);
        let entry = cache.get(6945).expect("fixture mod loaded");
        assert_eq!(entry.files.len(), 3);
        assert_eq!(entry.files[0].version.as_deref(), Some("1.3.3"));
        assert_eq!(entry.files[0].size_in_bytes, Some(2621440));
        assert_eq!(entry.files[1].detected_file_extension.as_deref(), Some(".zip"));
        assert!(entry.fetched_at.as_deref() == Some("2026-12-18T15:00:00Z"));
        assert!(cache.get(9429).is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    fn entry_with(id: &str, name: &str, nexus: Option<u64>) -> ModEntry {
        ModEntry {
            id: id.into(),
            name: name.into(),
            version: "1.0".into(),
            status: "installed".into(),
            kind: crate::model::StatusKind::Installed,
            batch: "separate".into(),
            inputs: false,
            scc: false,
            zip: None,
            requires: Vec::new(),
            gates: Vec::new(),
            notes: String::new(),
            exclude: Vec::new(),
            rules: Vec::new(),
            nexus,
            installed_version: None,
        }
    }

    fn catalog_of(mods: Vec<NexusMod>) -> Catalog {
        Catalog {
            path: std::path::PathBuf::from("fixture"),
            source_name: "fixture".into(),
            mods,
            loaded_at: 0,
            state: None,
            parse_errors: 0,
        }
    }

    #[test]
    fn catalog_match_prefers_nexus_alias_then_name() {
        let catalog = catalog_of(vec![
            mk(10395, "NIGHT CITY ALIVE - Standard Density", ""),
            mk(500, "Dark Future", ""),
        ]);
        // an explicit alias wins even when the names share nothing
        let alias = entry_with("nca_lite", "NCA Lite", Some(10395));
        assert_eq!(
            match_catalog_for_entry(&alias, &catalog).map(|m| m.mod_id),
            Some(10395)
        );
        let by_name = entry_with("dark_future", "Dark Future", None);
        assert_eq!(
            match_catalog_for_entry(&by_name, &catalog).map(|m| m.mod_id),
            Some(500)
        );
        let stranger = entry_with("other", "Totally Unrelated", None);
        assert!(match_catalog_for_entry(&stranger, &catalog).is_none());
        // a dangling alias falls back to name matching, never to a random mod
        let dangling = entry_with("dark_future", "Dark Future", Some(424242));
        assert_eq!(
            match_catalog_for_entry(&dangling, &catalog).map(|m| m.mod_id),
            Some(500)
        );
    }

    #[test]
    fn name_ref_fields_deserialize_and_helpers_clean_tags_and_category() {
        let m: NexusMod = serde_json::from_str(
            r#"{
                "modId": 7,
                "name": "Tagged",
                "tags": [{"name": " RPG "}, {"name": "RPG"}, {"name": ""}, {"name": "Story"}],
                "modCategory": {"name": " Gameplay "},
                "mediaUrls": ["https://example.invalid/a.png"]
            }"#,
        )
        .expect("index line parses");
        assert_eq!(m.tag_names(), vec!["RPG".to_string(), "Story".to_string()]);
        assert_eq!(m.category_or_mod_category().as_deref(), Some("Gameplay"));
        assert_eq!(m.media_urls.len(), 1);

        let mut legacy = mk(8, "Legacy", "");
        assert_eq!(legacy.category_or_mod_category(), None);
        legacy.category = Some(" Visuals ".into());
        legacy.mod_category = Some(NameRef {
            name: "Gameplay".into(),
        });
        assert_eq!(legacy.category_or_mod_category().as_deref(), Some("Visuals"));
    }

    #[test]
    fn iso_parsing_uses_civil_days_and_rejects_bad_dates() {
        assert_eq!(parse_iso_secs("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(parse_iso_secs("2000-02-29T00:00:00Z"), Some(951_782_400));
        assert_eq!(parse_iso_secs("2024-02-29T12:34:56Z"), Some(1_709_210_096));
        assert_eq!(parse_iso_secs("1969-12-31T23:59:59Z"), None);
        assert_eq!(parse_iso_secs("2024-02-30T00:00:00Z"), None);
        assert_eq!(parse_iso_secs("2024-02-29T12:34:56"), None);
        assert_eq!(parse_iso_secs("2024-02-29 12:34:56Z"), None);
    }

    #[test]
    fn is_fresh_reads_updated_else_created_with_default_window() {
        let now = 1_797_552_000; // 2026-12-18T00:00:00Z
        let mut m = mk(1, "Fresh", "");
        m.updated_at = Some("2023-12-19T00:00:00Z".into());
        assert!(is_fresh(&m, now, MAX_AGE_DAYS), "exactly 1095 days old is fresh");
        m.updated_at = Some("2023-12-18T00:00:00Z".into());
        assert!(!is_fresh(&m, now, MAX_AGE_DAYS), "1096 days old is stale");
        m.updated_at = None;
        m.created_at = Some("2025-01-01T00:00:00Z".into());
        assert!(is_fresh(&m, now, MAX_AGE_DAYS), "created_at is the fallback");
        m.created_at = Some("not-a-date".into());
        assert!(!is_fresh(&m, now, MAX_AGE_DAYS));
        m.created_at = None;
        assert!(!is_fresh(&m, now, MAX_AGE_DAYS));
    }

    #[test]
    fn load_catalog_prefers_index_then_catalog_then_sample() {
        let dir = std::env::temp_dir().join(format!(
            "macwall-index-pref-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let cache = dir.join("cache/nexus");
        fs::create_dir_all(&cache).unwrap();
        fs::write(index_path(&dir), "{\"modId\": 1, \"name\": \"Index\"}\n").unwrap();
        fs::write(catalog_path(&dir), "{\"modId\": 2, \"name\": \"Catalog\"}\n").unwrap();
        let cat = load_catalog(&dir).expect("index catalog");
        assert_eq!(cat.source_name, "index.jsonl");
        assert_eq!(cat.mods.iter().map(|m| m.mod_id).collect::<Vec<_>>(), vec![1]);
        fs::remove_file(index_path(&dir)).unwrap();
        let cat = load_catalog(&dir).expect("catalog fallback");
        assert_eq!(cat.source_name, "catalog.jsonl");
        assert_eq!(cat.mods.iter().map(|m| m.mod_id).collect::<Vec<_>>(), vec![2]);
        fs::remove_file(catalog_path(&dir)).unwrap();
        fs::write(sample_path(&dir), "{\"modId\": 3, \"name\": \"Sample\"}\n").unwrap();
        let cat = load_catalog(&dir).expect("sample fallback");
        assert_eq!(cat.source_name, "sample.jsonl");
        assert_eq!(cat.mods.iter().map(|m| m.mod_id).collect::<Vec<_>>(), vec![3]);
        let _ = fs::remove_dir_all(&dir);
    }
    #[test]
    fn normalized_name_match_rejects_suffix_collisions() {
        let entry = |name: &str, nexus: Option<u64>| ModEntry {
            id: name.to_lowercase().replace(' ', "_"),
            name: name.into(),
            version: "1.0".into(),
            status: "installed".into(),
            kind: StatusKind::Installed,
            batch: "separate".into(),
            inputs: false,
            scc: false,
            zip: None,
            requires: Vec::new(),
            gates: Vec::new(),
            notes: String::new(),
            exclude: Vec::new(),
            rules: Vec::new(),
            nexus,
            installed_version: None,
        };
        let manifest = vec![
            entry("Unlocked Attachments (TweakXL)", None),
            entry("Virtual Atelier", None),
            entry("Realistic Map 4K", None),
            entry("Immersive First Person", None),
        ];
        assert!(
            manifest_match_entry(&mk(4197, "TweakXL", "Scripting framework."), &manifest).is_none(),
            "TweakXL must not collide with a manifest entry that only mentions it in parentheses"
        );
        assert!(
            manifest_match_entry(&mk(4242, "NC Fashion Virtual Atelier", "Shop."), &manifest)
                .is_none(),
            "an addon store must not match the base Virtual Atelier mod"
        );
        assert!(
            manifest_match_entry(&mk(1234, "Realistic Map", "Map."), &manifest).is_none(),
            "prefix add-ons must not match without an explicit nexus alias"
        );
        assert!(
            manifest_match_entry(
                &mk(2675, "Immersive First Person 2.0 - Camera Rework", "Camera."),
                &manifest
            )
            .is_none(),
            "renamed mods need an explicit nexus alias"
        );
        let aliased = vec![entry("Realistic Map 4K", Some(17811))];
        assert_eq!(
            manifest_match_entry(&mk(17811, "Realistic Map", "Map."), &aliased)
                .map(|m| m.name.as_str()),
            Some("Realistic Map 4K")
        );
        let catalog = Catalog {
            path: std::path::PathBuf::from("fixture"),
            source_name: "fixture".into(),
            mods: vec![
                mk(4242, "NC Fashion Virtual Atelier", ""),
                mk(2987, "Virtual Atelier", ""),
                mk(9999, "Virtual Atelier Delivery", ""),
            ],
            loaded_at: 0,
            state: None,
            parse_errors: 0,
        };
        let va = entry("Virtual Atelier", None);
        assert_eq!(
            match_catalog_for_entry(&va, &catalog).map(|m| m.mod_id),
            Some(2987),
            "reverse lookup should prefer the exact catalog name"
        );
    }

}
