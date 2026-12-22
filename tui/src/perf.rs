//! Read-only view of `out/perf/state.json`: the game's watched settings, the settings
//! presets (`data/perf_presets.json`, applied by `tools/perf_bench.py`) and the game's
//! benchmark runs. This is settings and measurement tooling; the MacWall Observer plugin
//! (`porting/macwall_observer/`) is a separate, measure-only observer.

use serde::Deserialize;
use serde_json::Value;
use std::path::{Path, PathBuf};

use crate::util::mtime_secs;

/// Repo-relative location of the perf benchmark state written by
/// `tools/perf_bench.py state`.
pub const STATE_REL: &str = "out/perf/state.json";

/// Plugin folders under the game dir: observer first, legacy perf fallback for old data.
pub const PLUGIN_DIR_RELS: [&str; 2] = [
    "red4ext/plugins/macwall_observer",
    "red4ext/plugins/macwall_perf",
];

/// Both the observer and the legacy perf live.json schema strings are accepted.
pub const LIVE_SCHEMAS: [&str; 2] = ["macwall.observer.live.v1", "macwall.perf.live.v1"];

/// Plugin folder under `root`: observer if present, else legacy perf, else observer.
pub fn plugin_dir(root: &Path) -> PathBuf {
    for rel in PLUGIN_DIR_RELS {
        let candidate = root.join(rel);
        if candidate.is_dir() {
            return candidate;
        }
    }
    root.join(PLUGIN_DIR_RELS[0])
}

/// First existing plugin file from the observer folder, falling back to old perf data.
pub fn plugin_file(root: &Path, relative: &str) -> Option<PathBuf> {
    PLUGIN_DIR_RELS
        .iter()
        .map(|rel| root.join(rel).join(relative))
        .find(|candidate| candidate.is_file())
}

pub fn live_schema_supported(schema: &str) -> bool {
    LIVE_SCHEMAS.contains(&schema)
}

// ------------------------------------------------------------------- schema
// Every field is Option/default-tolerant: a missing or partial state file
// still deserializes, and unreadable JSON falls back to an empty PerfState
// with the "press r to scan" hint rather than erroring.

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
struct RawState {
    schema: Option<String>,
    generated: Option<String>,
    game_dir: Option<String>,
    settings_path: Option<String>,
    settings_found: Option<bool>,
    game_running: Option<bool>,
    current: Option<Vec<RawCurrent>>,
    presets: Option<Vec<RawPreset>>,
    active_preset: Option<String>,
    backups: Option<Vec<RawBackup>>,
    runs: Option<Vec<RawRun>>,
    fit: Option<RawFit>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
struct RawCurrent {
    group: Option<String>,
    name: Option<String>,
    value: Option<Value>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
struct RawChange {
    group: Option<String>,
    name: Option<String>,
    from: Option<Value>,
    to: Option<Value>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
struct RawPreset {
    id: Option<String>,
    label: Option<String>,
    description: Option<String>,
    changes: Option<Vec<RawChange>>,
    pending: Option<usize>,
    valid: Option<bool>,
    invalid_reason: Option<String>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
struct RawBackup {
    file: Option<String>,
    time: Option<String>,
    bytes: Option<u64>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
struct RawRun {
    id: Option<String>,
    time: Option<String>,
    game_version: Option<String>,
    output: Option<String>,
    upscaler: Option<String>,
    upscaler_quality: Option<String>,
    frame_gen: Option<String>,
    drs: Option<String>,
    vsync: Option<bool>,
    avg_fps: Option<f64>,
    min_fps: Option<f64>,
    max_fps: Option<f64>,
    real_frames: Option<u64>,
    displayed_frames: Option<u64>,
    real_ms_p50: Option<f64>,
    real_ms_p95: Option<f64>,
    real_ms_p99: Option<f64>,
    real_fps: Option<f64>,
    gpu_mb_max: Option<f64>,
    cpu_mb_max: Option<f64>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
struct RawFit {
    fixed_ms: Option<f64>,
    ms_per_render_mpx: Option<f64>,
    n: Option<usize>,
    note: Option<String>,
}

// ---------------------------------------------------------------- normalized

#[derive(Debug, Clone, PartialEq)]
pub struct CurrentSetting {
    pub group: String,
    pub name: String,
    pub value: Value,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Change {
    pub group: String,
    pub name: String,
    pub from: Value,
    pub to: Value,
}

impl Change {
    /// A change is pending when the value on disk differs from the target.
    pub fn pending(&self) -> bool {
        self.from != self.to
    }

    pub fn target_text(&self) -> String {
        val_text(&self.to)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Preset {
    pub id: String,
    pub label: String,
    pub description: String,
    pub changes: Vec<Change>,
    pub pending: usize,
    pub valid: bool,
    pub invalid_reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Backup {
    pub file: String,
    pub time: String,
    pub bytes: Option<u64>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Run {
    pub id: String,
    pub time: String,
    pub game_version: String,
    pub output: String,
    pub upscaler: String,
    pub upscaler_quality: Option<String>,
    pub frame_gen: String,
    pub drs: String,
    pub vsync: bool,
    pub avg_fps: Option<f64>,
    pub min_fps: Option<f64>,
    pub max_fps: Option<f64>,
    pub real_frames: Option<u64>,
    pub displayed_frames: Option<u64>,
    pub real_ms_p50: Option<f64>,
    pub real_ms_p95: Option<f64>,
    pub real_ms_p99: Option<f64>,
    pub real_fps: Option<f64>,
    pub gpu_mb_max: Option<f64>,
    pub cpu_mb_max: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Fit {
    pub fixed_ms: f64,
    pub ms_per_render_mpx: f64,
    pub n: usize,
    pub note: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct PerfState {
    pub path: PathBuf,
    /// File mtime in unix seconds; `None` when `out/perf/state.json` is absent.
    pub mtime: Option<u64>,
    /// True when the file was read and parsed as JSON.
    pub loaded: bool,
    pub schema: String,
    pub generated: Option<String>,
    pub game_dir: Option<String>,
    pub settings_path: Option<String>,
    pub settings_found: bool,
    pub game_running: bool,
    pub current: Vec<CurrentSetting>,
    pub presets: Vec<Preset>,
    pub active_preset: Option<String>,
    pub backups: Vec<Backup>,
    pub runs: Vec<Run>,
    pub fit: Option<Fit>,
}

impl PerfState {
    fn empty(root: &Path, mtime: Option<u64>) -> PerfState {
        PerfState {
            path: root.join(STATE_REL),
            mtime,
            loaded: false,
            schema: String::new(),
            generated: None,
            game_dir: None,
            settings_path: None,
            settings_found: false,
            game_running: false,
            current: Vec::new(),
            presets: Vec::new(),
            active_preset: None,
            backups: Vec::new(),
            runs: Vec::new(),
            fit: None,
        }
    }

    fn apply(&mut self, raw: RawState) {
        self.schema = raw.schema.unwrap_or_default();
        self.generated = raw.generated;
        self.game_dir = raw.game_dir;
        self.settings_path = raw.settings_path;
        self.settings_found = raw.settings_found.unwrap_or(false);
        self.game_running = raw.game_running.unwrap_or(false);
        self.current = raw
            .current
            .unwrap_or_default()
            .into_iter()
            .map(|c| CurrentSetting {
                group: c.group.unwrap_or_default(),
                name: c.name.unwrap_or_default(),
                value: c.value.unwrap_or(Value::Null),
            })
            .collect();
        self.presets = raw
            .presets
            .unwrap_or_default()
            .into_iter()
            .map(|p| {
                let changes: Vec<Change> = p
                    .changes
                    .unwrap_or_default()
                    .into_iter()
                    .map(|c| Change {
                        group: c.group.unwrap_or_default(),
                        name: c.name.unwrap_or_default(),
                        from: c.from.unwrap_or(Value::Null),
                        to: c.to.unwrap_or(Value::Null),
                    })
                    .collect();
                let pending = p
                    .pending
                    .unwrap_or_else(|| changes.iter().filter(|c| c.pending()).count());
                let id = p.id.unwrap_or_default();
                let label = p
                    .label
                    .filter(|l| !l.trim().is_empty())
                    .unwrap_or_else(|| id.clone());
                let invalid_reason = p.invalid_reason.filter(|r| !r.trim().is_empty());
                let valid = p.valid.unwrap_or(invalid_reason.is_none());
                Preset {
                    id,
                    label,
                    description: p.description.unwrap_or_default(),
                    changes,
                    pending,
                    valid,
                    invalid_reason,
                }
            })
            .collect();
        self.active_preset = raw.active_preset.filter(|a| !a.trim().is_empty());
        self.backups = raw
            .backups
            .unwrap_or_default()
            .into_iter()
            .map(|b| Backup {
                file: b.file.unwrap_or_default(),
                time: b.time.unwrap_or_default(),
                bytes: b.bytes,
            })
            .collect();
        self.runs = raw
            .runs
            .unwrap_or_default()
            .into_iter()
            .map(|r| Run {
                id: r.id.unwrap_or_default(),
                time: r.time.unwrap_or_default(),
                game_version: r.game_version.unwrap_or_default(),
                output: r.output.unwrap_or_default(),
                upscaler: r.upscaler.unwrap_or_default(),
                upscaler_quality: r.upscaler_quality,
                frame_gen: r.frame_gen.unwrap_or_default(),
                drs: r.drs.unwrap_or_default(),
                vsync: r.vsync.unwrap_or(false),
                avg_fps: r.avg_fps,
                min_fps: r.min_fps,
                max_fps: r.max_fps,
                real_frames: r.real_frames,
                displayed_frames: r.displayed_frames,
                real_ms_p50: r.real_ms_p50,
                real_ms_p95: r.real_ms_p95,
                real_ms_p99: r.real_ms_p99,
                real_fps: r.real_fps,
                gpu_mb_max: r.gpu_mb_max,
                cpu_mb_max: r.cpu_mb_max,
            })
            .collect();
        self.fit = raw.fit.map(|f| Fit {
            fixed_ms: f.fixed_ms.unwrap_or(0.0),
            ms_per_render_mpx: f.ms_per_render_mpx.unwrap_or(0.0),
            n: f.n.unwrap_or(0),
            note: f.note,
        });
    }
}

/// Read `<root>/out/perf/state.json`. Missing or malformed files yield an
/// empty state (with `mtime` recorded when the file exists) — never an error.
pub fn load_perf_state(root: &Path) -> PerfState {
    let path = root.join(STATE_REL);
    let mtime = mtime_secs(&path);
    let mut state = PerfState::empty(root, mtime);
    let Ok(text) = std::fs::read_to_string(&path) else {
        return state;
    };
    let Ok(raw) = serde_json::from_str::<RawState>(&text) else {
        return state;
    };
    state.apply(raw);
    state.loaded = true;
    state
}

// ------------------------------------------------------------------ helpers

/// Display text for a JSON value: strings verbatim, booleans `true`/`false`,
/// numbers trimmed (0.8500000238 -> "0.85"), null/empty as an em dash.
pub fn val_text(v: &Value) -> String {
    match v {
        Value::Null => "—".to_string(),
        Value::String(s) => s.clone(),
        Value::Bool(b) => b.to_string(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.to_string()
            } else if let Some(u) = n.as_u64() {
                u.to_string()
            } else if let Some(f) = n.as_f64() {
                let s = format!("{f:.3}");
                let trimmed = s.trim_end_matches('0').trim_end_matches('.');
                if trimmed.is_empty() || trimmed == "-0" {
                    "0".to_string()
                } else {
                    trimmed.to_string()
                }
            } else {
                n.to_string()
            }
        }
        other => other.to_string(),
    }
}

pub fn fmt_fps(v: Option<f64>) -> String {
    v.map(|x| format!("{x:.1}")).unwrap_or_else(|| "—".to_string())
}

pub fn fmt_ms(v: Option<f64>) -> String {
    v.map(|x| format!("{x:.1}ms")).unwrap_or_else(|| "—".to_string())
}

pub fn fmt_ms_compact(v: Option<f64>) -> String {
    v.map(|x| format!("{x:.0}ms")).unwrap_or_else(|| "—".to_string())
}

/// Short upscaler code for the runs table: MFX / FSR2 / FSR3 / Off.
pub fn upscaler_code(s: &str) -> String {
    match s.trim().to_ascii_lowercase().as_str() {
        "metalfx" | "mfx" => "MFX".to_string(),
        "fsr2" => "FSR2".to_string(),
        "fsr3" => "FSR3".to_string(),
        "off" => "Off".to_string(),
        "" => "—".to_string(),
        other => other.chars().take(5).collect::<String>().to_ascii_uppercase(),
    }
}

/// Short frame-generation code for the runs table: Off / MFX / FSR3.
pub fn fg_code(s: &str) -> String {
    match s.trim().to_ascii_lowercase().as_str() {
        "metalfx" | "mfx" => "MFX".to_string(),
        "fsr3" => "FSR3".to_string(),
        "off" | "" => "Off".to_string(),
        other => other.chars().take(5).collect::<String>().to_ascii_uppercase(),
    }
}

/// Combined `upscaler/frame-gen` short code, e.g. `FSR2/MFX`.
pub fn run_codes(run: &Run) -> String {
    format!("{}/{}", upscaler_code(&run.upscaler), fg_code(&run.frame_gen))
}

/// `2026-11-01` from an ISO-8601 timestamp (or `—` when missing).
pub fn date_full(iso: &str) -> String {
    let s = iso.trim();
    if s.is_empty() {
        return "—".to_string();
    }
    s.chars().take(10).collect()
}

/// `11-01` from an ISO-8601 timestamp (or `—` when missing).
pub fn date_short(iso: &str) -> String {
    let full = date_full(iso);
    if full.chars().count() >= 10 {
        full.chars().skip(5).take(5).collect()
    } else {
        full
    }
}

/// One-line FIT summary: the fitted fixed cost + per-MPx slope, or the hint
/// that there are not enough fixed-scale runs yet.
pub fn fit_line(fit: &Option<Fit>) -> String {
    match fit {
        Some(f) => format!(
            "fixed {:.2} ms + {:.2} ms/Mpx  (n={})",
            f.fixed_ms, f.ms_per_render_mpx, f.n
        ),
        None => "need 3+ fixed-scale runs".to_string(),
    }
}

/// The change a preset would make to one watched setting, if it is pending.
pub fn pending_change<'a>(preset: &'a Preset, cur: &CurrentSetting) -> Option<&'a Change> {
    preset.changes.iter().find(|ch| {
        ch.pending()
            && ch.name == cur.name
            && (ch.group.is_empty() || cur.group.is_empty() || ch.group == cur.group)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_root(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "macwall-observer-test-{}-{}-{}",
            tag,
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn write_state(root: &Path, text: &str) {
        let dir = root.join("out/perf");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("state.json"), text).unwrap();
    }

    const FIXTURE: &str = r#"{
        "schema": "macwall.perf.state.v1",
        "generated": "2026-12-20T13:46:13+01:00",
        "game_dir": "/games/Cyberpunk2077",
        "settings_path": "/Users/x/UserSettings.json",
        "settings_found": true,
        "game_running": false,
        "current": [
            {"group": "/graphics/presets", "name": "ResolutionScaling", "value": "MetalFX"},
            {"group": "/graphics/presets", "name": "MetalFX_Sharpness", "value": 0.8500000238},
            {"group": "/graphics/advanced", "name": "ContactShadows", "value": true},
            {"group": "/video/display", "name": "MaximumFPS_Value", "value": 120}
        ],
        "presets": [
            {
                "id": "stage0-balanced",
                "label": "Stage 0 · balanced",
                "description": "MetalFX frame generation instead of FSR3, DRS off.",
                "changes": [
                    {"group": "/graphics/presets", "name": "ResolutionScaling", "from": "MetalFX", "to": "MetalFX"},
                    {"group": "/graphics/presets", "name": "MetalFX_Sharpness", "from": 0.8500000238, "to": 1.0},
                    {"group": "/graphics/advanced", "name": "ContactShadows", "from": true, "to": false}
                ],
                "pending": 2,
                "valid": true,
                "invalid_reason": null
            },
            {
                "id": "stage1-broken",
                "label": "Stage 1 · broken",
                "description": "",
                "changes": [],
                "pending": 0,
                "valid": false,
                "invalid_reason": "unknown setting Nope"
            }
        ],
        "active_preset": null,
        "backups": [
            {"file": "out/perf/backups/UserSettings-20261220-130501.json", "time": "2026-12-20T13:05:01+01:00", "bytes": 2048}
        ],
        "runs": [
            {
                "id": "benchmark_2026-11-01_09-43-13", "time": "2026-11-01T09:43:13", "game_version": "2.5",
                "output": "2268x1417", "upscaler": "FSR2", "upscaler_quality": "Auto",
                "frame_gen": "MetalFX", "drs": "off", "vsync": false,
                "avg_fps": 55.325, "min_fps": 48.347, "max_fps": 68.142,
                "real_frames": 1776, "displayed_frames": 3552,
                "real_ms_p50": 36.49, "real_ms_p95": 41.332, "real_ms_p99": 42.962, "real_fps": 27.663,
                "gpu_mb_max": 4400.2, "cpu_mb_max": 2298.8
            },
            {
                "id": "benchmark_2026-10-31_18-02-00", "time": "2026-10-31T18:02:00", "game_version": "2.5",
                "output": "1920x1080", "upscaler": "Off", "upscaler_quality": null,
                "frame_gen": "Off", "drs": "off", "vsync": true,
                "avg_fps": 74.5, "min_fps": 61.0, "max_fps": 90.2,
                "real_frames": 100, "displayed_frames": 100,
                "real_ms_p50": 13.42, "real_ms_p95": 15.0, "real_ms_p99": 16.0, "real_fps": 74.5,
                "gpu_mb_max": 3900.0, "cpu_mb_max": 2100.0
            }
        ],
        "fit": {"fixed_ms": 11.528, "ms_per_render_mpx": 7.323, "n": 8, "note": "least squares"}
    }"#;

    #[test]
    fn missing_state_is_empty_without_mtime() {
        let root = temp_root("missing");
        let state = load_perf_state(&root);
        assert!(!state.loaded, "missing file must not report loaded");
        assert_eq!(state.mtime, None);
        assert!(state.current.is_empty());
        assert!(state.presets.is_empty());
        assert!(state.runs.is_empty());
        assert!(state.fit.is_none());
        assert_eq!(state.active_preset, None);
        assert!(!state.game_running);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn malformed_state_tolerates_garbage() {
        let root = temp_root("malformed");
        write_state(&root, "{not valid json");
        let state = load_perf_state(&root);
        assert!(!state.loaded, "garbage must fall back to the empty state");
        assert!(state.mtime.is_some(), "an existing bad file still records mtime");
        assert!(state.presets.is_empty());
        assert!(state.runs.is_empty());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn empty_and_null_fields_are_tolerated() {
        let root = temp_root("empty-json");
        write_state(
            &root,
            r#"{"schema": "x", "current": null, "presets": null, "runs": null, "fit": null}"#,
        );
        let state = load_perf_state(&root);
        assert!(state.loaded, "valid JSON with null fields loads");
        assert!(state.current.is_empty());
        assert!(state.presets.is_empty());
        assert!(state.runs.is_empty());
        assert!(state.fit.is_none());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn full_fixture_parses_current_presets_runs_and_fit() {
        let root = temp_root("fixture");
        write_state(&root, FIXTURE);
        let state = load_perf_state(&root);
        assert!(state.loaded);
        assert!(state.mtime.is_some());
        assert_eq!(state.schema, "macwall.perf.state.v1");
        assert_eq!(state.generated.as_deref(), Some("2026-12-20T13:46:13+01:00"));
        assert!(state.settings_found);
        assert!(!state.game_running);
        assert_eq!(state.current.len(), 4);
        assert_eq!(format_current(&state.current[1]), "MetalFX_Sharpness=0.85");
        assert_eq!(format_current(&state.current[2]), "ContactShadows=true");
        assert_eq!(format_current(&state.current[3]), "MaximumFPS_Value=120");
        assert_eq!(state.presets.len(), 2);
        let p = &state.presets[0];
        assert_eq!(p.id, "stage0-balanced");
        assert_eq!(p.label, "Stage 0 · balanced");
        assert_eq!(p.pending, 2);
        assert!(p.valid);
        assert!(p.invalid_reason.is_none());
        assert!(!p.changes[0].pending(), "from == to is not pending");
        // the sharpness change matches the watched value and carries its target
        let hit = pending_change(p, &state.current[1]).expect("pending change for sharpness");
        assert_eq!(hit.target_text(), "1");
        assert!(pending_change(p, &state.current[0]).is_none());
        let bad = &state.presets[1];
        assert!(!bad.valid);
        assert_eq!(bad.invalid_reason.as_deref(), Some("unknown setting Nope"));
        assert_eq!(state.backups.len(), 1);
        assert_eq!(state.backups[0].bytes, Some(2048));
        assert_eq!(state.runs.len(), 2);
        assert_eq!(state.runs[0].id, "benchmark_2026-11-01_09-43-13");
        assert_eq!(state.runs[0].output, "2268x1417");
        assert_eq!(state.runs[0].avg_fps, Some(55.325));
        assert_eq!(state.runs[0].real_ms_p50, Some(36.49));
        assert_eq!(state.runs[0].real_fps, Some(27.663));
        assert_eq!(state.runs[0].upscaler, "FSR2");
        assert_eq!(state.runs[0].frame_gen, "MetalFX");
        assert_eq!(state.runs[0].drs, "off");
        assert_eq!(state.runs[1].upscaler_quality, None);
        assert_eq!(state.active_preset, None);
        let fit = state.fit.as_ref().expect("fit parsed");
        assert_eq!(fit.fixed_ms, 11.528);
        assert_eq!(fit.ms_per_render_mpx, 7.323);
        assert_eq!(fit.n, 8);
        assert_eq!(fit.note.as_deref(), Some("least squares"));
        assert_eq!(
            fit_line(&state.fit),
            "fixed 11.53 ms + 7.32 ms/Mpx  (n=8)"
        );
        assert_eq!(fit_line(&None), "need 3+ fixed-scale runs");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn formatting_helpers_cover_codes_dates_and_numbers() {
        assert_eq!(upscaler_code("MetalFX"), "MFX");
        assert_eq!(upscaler_code("FSR2"), "FSR2");
        assert_eq!(upscaler_code("FSR3"), "FSR3");
        assert_eq!(upscaler_code("Off"), "Off");
        assert_eq!(upscaler_code(""), "—");
        assert_eq!(fg_code("MetalFX"), "MFX");
        assert_eq!(fg_code("FSR3"), "FSR3");
        assert_eq!(fg_code("Off"), "Off");
        assert_eq!(date_full("2026-11-01T09:43:13"), "2026-11-01");
        assert_eq!(date_full("2026-11-01T09:43:13+01:00"), "2026-11-01");
        assert_eq!(date_full(""), "—");
        assert_eq!(date_short("2026-11-01T09:43:13"), "11-01");
        assert_eq!(date_short(""), "—");
        assert_eq!(val_text(&serde_json::json!(null)), "—");
        assert_eq!(val_text(&serde_json::json!("Dynamic")), "Dynamic");
        assert_eq!(val_text(&serde_json::json!(false)), "false");
        assert_eq!(val_text(&serde_json::json!(63)), "63");
        assert_eq!(val_text(&serde_json::json!(0.8500000238)), "0.85");
        assert_eq!(fmt_fps(Some(55.325)), "55.3");
        assert_eq!(fmt_fps(None), "—");
        assert_eq!(fmt_ms(Some(36.49)), "36.5ms");
        assert_eq!(fmt_ms_compact(Some(36.49)), "36ms");
    }

    #[test]
    fn backup_config_and_state_round_trip_the_expected_rel_path() {
        let root = temp_root("rel");
        let state = load_perf_state(&root);
        assert_eq!(state.path, root.join("out/perf/state.json"));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn accepts_both_live_schemas() {
        assert!(live_schema_supported("macwall.observer.live.v1"));
        assert!(live_schema_supported("macwall.perf.live.v1"));
        assert!(!live_schema_supported("macwall.other.v1"));
    }

    #[test]
    fn plugin_dir_and_file_prefer_new_and_fall_back_old() {
        let root = temp_root("plugin-paths");
        let old = root.join("red4ext/plugins/macwall_perf");
        let new = root.join("red4ext/plugins/macwall_observer");
        assert_eq!(plugin_dir(&root), new);
        std::fs::create_dir_all(&old).unwrap();
        std::fs::write(old.join("live.json"), "{}").unwrap();
        assert_eq!(plugin_dir(&root), old);
        assert_eq!(plugin_file(&root, "live.json"), Some(old.join("live.json")));
        std::fs::create_dir_all(&new).unwrap();
        assert_eq!(plugin_dir(&root), new);
        // New folder exists but the file is old data: fall back to the old folder.
        assert_eq!(plugin_file(&root, "live.json"), Some(old.join("live.json")));
        std::fs::write(new.join("live.json"), "{}").unwrap();
        assert_eq!(plugin_file(&root, "live.json"), Some(new.join("live.json")));
        assert_eq!(plugin_file(&root, "profiles/missing.json"), None);
        let _ = std::fs::remove_dir_all(&root);
    }

    fn format_current(c: &CurrentSetting) -> String {
        format!("{}={}", c.name, val_text(&c.value))
    }
}
