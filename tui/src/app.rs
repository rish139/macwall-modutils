use std::cell::RefCell;
use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};
use std::fs::{self, OpenOptions};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};

use crate::jobs::{spawn_job, JobKind, RunningJob};
use crate::model::{
    load_repo, load_state_summary, manifest_path, FrameworkSet, ModEntry, Repo, StatusKind,
};
use crate::perf::{load_perf_state, PerfState};
use crate::nexus::{
    catalog_path, classify, is_fresh, load_catalog, load_files_cache, manifest_match_entry,
    match_catalog_for_entry, max_age_days, norm_name, Classification, Catalog, FilesCache,
    NexusMod, Tier,
};
use crate::util::{fmt_log_stamp, now_secs, tz_offset_secs};
use ratatui::layout::Rect;

/// Re-validation cadence for the tracked game session on the app tick.
const GAME_POLL_INTERVAL: Duration = Duration::from_secs(2);
/// Newest per-session launch logs kept in `out/`.
const LAUNCH_LOG_KEEP: usize = 20;
/// Upper bound on the pre-launch state snapshot; the game launches anyway after it.
const STATE_SNAPSHOT_TIMEOUT: Duration = Duration::from_secs(30);

/// Whether the game-state history wiring runs (`MACWALL_STATE=off` skips it).
pub fn state_wiring_enabled() -> bool {
    !std::env::var("MACWALL_STATE")
        .map(|v| v.trim().eq_ignore_ascii_case("off"))
        .unwrap_or(false)
}

/// `python3` argv for the status cache refresh.
pub fn state_status_argv() -> Vec<String> {
    vec![
        "tools/macwall_state.py".to_string(),
        "status".to_string(),
        "--write-cache".to_string(),
    ]
}

/// `python3` argv for a state snapshot with a message and tag.
pub fn state_snapshot_argv(message: &str, tag: &str) -> Vec<String> {
    vec![
        "tools/macwall_state.py".to_string(),
        "snapshot".to_string(),
        "-m".to_string(),
        message.to_string(),
        "--tag".to_string(),
        tag.to_string(),
        "--quiet".to_string(),
    ]
}

/// `python3` argv for the one-line report on the run that just ended.
pub fn run_report_argv() -> Vec<String> {
    vec!["tools/run_report.py".to_string(), "--brief".to_string()]
}

/// Toast for a finished run report: exit 1 means something broke, 2 means there was no run to read.
pub fn run_report_toast(code: Option<i32>, line: &str) -> Option<(String, ToastKind)> {
    let line = line.trim();
    match code {
        Some(0) if !line.is_empty() => Some((line.to_string(), ToastKind::Good)),
        Some(1) if line.starts_with("last run:") => Some((line.to_string(), ToastKind::Bad)),
        Some(2) => None,
        _ => Some((
            "run report failed: python3 tools/run_report.py".to_string(),
            ToastKind::Warn,
        )),
    }
}

/// UTC stamp shared by a launch's before/after snapshot tags.
pub fn launch_state_stamp(secs: u64) -> String {
    fmt_log_stamp(secs, 0)
}

/// `(before, after)` tags for one launch.
pub fn launch_state_tags(stamp: &str) -> (String, String) {
    (
        format!("before-launch-{stamp}"),
        format!("after-launch-{stamp}"),
    )
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Tab {
    Hero,
    Overview,
    Mods,
    Nexus,
    Perf,
}

impl Tab {
    pub fn all() -> [Tab; 4] {
        [Tab::Overview, Tab::Mods, Tab::Nexus, Tab::Perf]
    }
    pub fn index(&self) -> usize {
        match self {
            Tab::Hero => 0,
            Tab::Overview => 0,
            Tab::Mods => 1,
            Tab::Nexus => 2,
            Tab::Perf => 3,
        }
    }
    pub fn label(&self) -> &'static str {
        match self {
            Tab::Hero => "MACWALL-TUI",
            Tab::Overview => "OVERVIEW",
            Tab::Mods => "MODS",
            Tab::Nexus => "NEXUS",
            Tab::Perf => "PERF",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HitAction {
    Tab(Tab),
    LaunchModded,
    LaunchVanilla,
    EditArgs,
    SelectMod(usize),
    SelectPerf(usize),
    SelectNexus(usize),
    VersionRow(usize),
    CategoryPick(usize),
    StatusFilter(Option<StatusKind>),
    TierFilter(Option<Tier>),
    JumpMod(usize),
    /// MODS detail: open the `admit-<id>.report.md` report overlay.
    OpenReport,
    Key(char),
    Ctrl(char),
    Enter,
    Esc,
    Up,
    Down,
    Left,
    Right,
    PageUp,
    PageDown,
    Home,
    End,
    TabKey,
    BackTab,
}

#[derive(Clone, Copy, Debug)]
pub struct Hit {
    pub rect: Rect,
    pub action: HitAction,
}


/// Which scrollable pane a scrollbar belongs to (drag routing).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ScrollPane {
    ModsList,
    ModsDetail,
    NexusList,
    NexusDetail,
}

/// One live scrollbar: pane + track rect + the geometry needed to map a
/// pointer position back onto the scroll position. Rebuilt every frame.
#[derive(Clone, Copy, Debug)]
pub struct ScrollBarInfo {
    pub pane: ScrollPane,
    pub track: Rect,
    pub total: usize,
    pub visible: usize,
}

/// An active grab: the bar follows the pointer while the button is held.
#[derive(Clone, Copy, Debug)]
pub struct ScrollDrag {
    pub info: ScrollBarInfo,
}
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ToastKind {
    Info,
    Good,
    Warn,
    Bad,
}

pub struct Toast {
    pub text: String,
    pub kind: ToastKind,
    pub at: Instant,
}

impl Toast {
    pub fn alive(&self) -> bool {
        self.at.elapsed() < Duration::from_secs(5)
    }
}

pub enum Overlay {
    Help { scroll: usize },
    Console,
    Report { title: String, lines: Vec<String>, scroll: usize },
    Versions {
        mod_id: u64,
        mod_name: String,
        selected: usize,
    },
    Categories {
        selected: usize,
    },
}

/// What to do after the NexusFiles probe job finishes.
#[derive(Clone, Debug)]
pub enum ProbeFollow {
    /// `enter` / `v` / `R`: open the versions overlay for this mod when the
    /// probe lands.
    Versions { mod_id: u64, mod_name: String },
}

/// What the running `JobKind::Other` manifest write is doing, so its completion
/// can report honestly and continue the right flow.
#[derive(Clone, Debug)]
pub enum ManifestOp {
    /// remove-on-next-boot via tools/macwall_remove.py
    Remove { name: String },
}

#[derive(Clone, Debug)]
pub enum ConfirmAction {
    Admit { id: String, name: String },
    LaunchModded,
    LaunchVanilla,
    RefreshNexus,
    Preflight,
    Verify,
    PerfApply { id: String, label: String },
    PerfRollback,
}

impl ConfirmAction {
    pub fn title(&self) -> String {
        match self {
            ConfirmAction::Admit { id, .. } => format!("ADMIT {id}"),
            ConfirmAction::LaunchModded => "LAUNCH MODDED".into(),
            ConfirmAction::LaunchVanilla => "LAUNCH VANILLA".into(),
            ConfirmAction::RefreshNexus => "FETCH FROM NEXUS".into(),
            ConfirmAction::Preflight => "RUN PREFLIGHT".into(),
            ConfirmAction::Verify => "RUN VERIFY".into(),
            ConfirmAction::PerfApply { label, .. } => format!("APPLY PRESET {label}"),
            ConfirmAction::PerfRollback => "ROLLBACK GAME SETTINGS".into(),
        }
    }
}

pub struct ModsState {
    pub query: String,
    pub editing_query: bool,
    pub selected: usize,
    pub scroll: usize,
    pub detail_scroll: usize,
    pub status_filter: Option<StatusKind>,
    /// Card rect of the list pane from the last draw pass (wheel routing).
    pub list_rect: RefCell<Option<Rect>>,
}

impl Default for ModsState {
    fn default() -> Self {
        Self {
            query: String::new(),
            editing_query: false,
            selected: 0,
            scroll: 0,
            detail_scroll: 0,
            status_filter: None,
            list_rect: RefCell::new(None),
        }
    }
}

pub struct LaunchState {
    pub args: String,
    pub editing: bool,
}

impl Default for LaunchState {
    fn default() -> Self {
        Self {
            args: String::new(),
            editing: false,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum NexusSort {
    Endorsements,
    Downloads,
    Updated,
    Name,
}

impl NexusSort {
    pub fn label(&self) -> &'static str {
        match self {
            NexusSort::Endorsements => "endorsements",
            NexusSort::Downloads => "downloads",
            NexusSort::Updated => "updated",
            NexusSort::Name => "name",
        }
    }
    pub fn next(&self) -> NexusSort {
        match self {
            NexusSort::Endorsements => NexusSort::Downloads,
            NexusSort::Downloads => NexusSort::Updated,
            NexusSort::Updated => NexusSort::Name,
            NexusSort::Name => NexusSort::Endorsements,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AdultFilter {
    All,
    Hide18Plus,
    Only18Plus,
}

impl AdultFilter {
    pub fn label(&self) -> &'static str {
        match self {
            AdultFilter::All => "all",
            AdultFilter::Hide18Plus => "hide 18+",
            AdultFilter::Only18Plus => "18+ only",
        }
    }
    pub fn short_label(&self) -> &'static str {
        match self {
            AdultFilter::All => "all",
            AdultFilter::Hide18Plus => "hide",
            AdultFilter::Only18Plus => "only",
        }
    }
    pub fn next(&self) -> AdultFilter {
        match self {
            AdultFilter::All => AdultFilter::Hide18Plus,
            AdultFilter::Hide18Plus => AdultFilter::Only18Plus,
            AdultFilter::Only18Plus => AdultFilter::All,
        }
    }
    pub fn allows(&self, adult: bool) -> bool {
        match self {
            AdultFilter::All => true,
            AdultFilter::Hide18Plus => !adult,
            AdultFilter::Only18Plus => adult,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NexusScope {
    All,
    Frameworks,
    MyMods,
    Others,
}

impl NexusScope {
    pub fn label(&self) -> &'static str {
        match self {
            NexusScope::All => "all",
            NexusScope::Frameworks => "frameworks",
            NexusScope::MyMods => "my mods",
            NexusScope::Others => "other mods",
        }
    }
    pub fn next(&self) -> NexusScope {
        match self {
            NexusScope::All => NexusScope::Frameworks,
            NexusScope::Frameworks => NexusScope::MyMods,
            NexusScope::MyMods => NexusScope::Others,
            NexusScope::Others => NexusScope::All,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NexusSection {
    Frameworks,
    MyMods,
    Others,
}

impl NexusSection {
    pub fn label(&self) -> &'static str {
        match self {
            NexusSection::Frameworks => "ported frameworks",
            NexusSection::MyMods => "my mods",
            NexusSection::Others => "other mods",
        }
    }
    pub fn order() -> [NexusSection; 3] {
        [
            NexusSection::Frameworks,
            NexusSection::MyMods,
            NexusSection::Others,
        ]
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NexusDisplayRow {
    Header { section: NexusSection, count: usize },
    Mod {
        global: usize,
        catalog: usize,
        section: NexusSection,
    },
}

#[derive(Default)]
struct NexusCache {
    key: Option<String>,
    filtered: Vec<usize>,
    display: Vec<NexusDisplayRow>,
    tier_counts: [usize; 8],
    fresh_count: usize,
    categories: Vec<(String, usize)>,
}


pub struct NexusState {
    pub catalog: Option<Catalog>,
    pub classifications: HashMap<u64, Classification>,
    pub files: FilesCache,
    pub tier_filter: Option<Tier>,
    pub category_filter: Option<String>,
    pub adult_filter: AdultFilter,
    pub scope: NexusScope,
    pub query: String,
    pub editing_query: bool,
    pub sort: NexusSort,
    pub selected: usize,
    pub scroll: usize,
    pub detail_scroll: usize,
    /// Card rect of the list pane from the last draw pass (wheel routing).
    pub list_rect: RefCell<Option<Rect>>,
    cache: RefCell<NexusCache>,
}

impl NexusState {
    fn invalidate_cache(&self) {
        self.cache.borrow_mut().key = None;
    }
}

impl Default for NexusState {
    fn default() -> Self {
        Self {
            catalog: None,
            classifications: HashMap::new(),
            files: FilesCache::default(),
            tier_filter: None,
            category_filter: None,
            adult_filter: AdultFilter::All,
            scope: NexusScope::All,
            query: String::new(),
            editing_query: false,
            sort: NexusSort::Endorsements,
            selected: 0,
            scroll: 0,
            detail_scroll: 0,
            list_rect: RefCell::new(None),
            cache: RefCell::new(NexusCache::default()),
        }
    }
}

/// Snapshot built on a worker thread so interactive launch never waits on
/// parsing/classifying the whole Nexus index.
struct NexusLoad {
    catalog: Option<Catalog>,
    classifications: HashMap<u64, Classification>,
    files: FilesCache,
}

fn write_classifications_snapshot(
    root: &Path,
    catalog: Option<&Catalog>,
    classifications: &HashMap<u64, Classification>,
) {
    if cfg!(test) {
        return;
    }
    let dir = root.join("cache/nexus");
    if !dir.is_dir() {
        return;
    }
    let Some(cat) = catalog else {
        return;
    };
    let mut out = String::new();
    for m in &cat.mods {
        let Some(c) = classifications.get(&m.mod_id) else {
            continue;
        };
        let tier = match c.tier {
            Tier::DropIn => "DropIn",
            Tier::PortedStack => "PortedStack",
            Tier::NeedsDep => "NeedsDep",
            Tier::FitOld => "FitOld",
            Tier::NeedsBump => "NeedsBump",
            Tier::KnownIssue => "KnownIssue",
            Tier::NeedsPort => "NeedsPort",
            Tier::Unknown => "Unknown",
        };
        out.push_str(&format!(
            "{{\"modId\":{},\"tier\":\"{}\"}}\n",
            m.mod_id, tier
        ));
    }
    let path = dir.join("classifications.jsonl");
    let tmp = dir.join("classifications.jsonl.tmp");
    if fs::write(&tmp, out).is_ok() {
        let _ = fs::rename(&tmp, &path);
    }
}

fn build_nexus_snapshot(
    root: &Path,
    frameworks: &FrameworkSet,
    manifest: &[ModEntry],
) -> NexusLoad {
    let catalog = load_catalog(root);
    let files = load_files_cache(root);
    let mut classifications = HashMap::with_capacity(
        catalog.as_ref().map(|c| c.mods.len()).unwrap_or(0),
    );
    if let Some(cat) = &catalog {
        for m in &cat.mods {
            classifications.insert(m.mod_id, classify(m, frameworks, manifest, &files));
        }
    }
    write_classifications_snapshot(root, catalog.as_ref(), &classifications);
    NexusLoad {
        catalog,
        classifications,
        files,
    }
}

pub struct App {
    pub root: PathBuf,
    pub game_override: Option<PathBuf>,
    pub repo: Repo,
    pub tab: Tab,
    pub hero_focus: usize,
    pub perf: PerfState,
    pub perf_selected: usize,
    pub perf_auto_ran: bool,
    pub tick: u64,
    pub tz: i64,
    pub mods: ModsState,
    pub launch: LaunchState,
    pub nexus: NexusState,
    nexus_load: Option<Receiver<NexusLoad>>,
    /// Background `macwall_state.py` run in flight; `Some(warning)` on failure.
    state_refresh: Option<Receiver<Option<String>>>,
    /// Report on the run that just ended, in flight on a worker thread.
    run_report: Option<Receiver<(Option<i32>, String)>>,
    /// UTC stamp of a launch whose post-launch state snapshot is still owed.
    pub launch_state_stamp: Option<String>,
    pub probe_pending: Option<ProbeFollow>,
    /// Which manifest write the running `JobKind::Other` job performs.
    pub manifest_op: Option<ManifestOp>,
    /// Live scrollbar registry (pane + track rect + geometry), recorded each
    /// draw pass so mouse grabs can hit-test and map dragging.
    pub scrollbar_rects: RefCell<Vec<ScrollBarInfo>>,
    /// Active scrollbar grab (set on LeftDown over a bar, cleared on Up).
    pub scroll_drag: Option<ScrollDrag>,
    pub job: Option<RunningJob>,
    pub overlay: Option<Overlay>,
    pub confirm: Option<ConfirmAction>,
    pub toast: Option<Toast>,
    pub started: Instant,
    pub game_pid: Option<u32>,
    /// Spawned game child, kept so `try_wait` reaps it on exit (a zombie still
    /// answers `kill -0` and used to latch the running state forever).
    pub game_child: Option<Child>,
    pub game_started: Option<Instant>,
    pub game_mode: String,
    pub last_game_check: Instant,
    /// Test seam: replaces the child/pid liveness probe.
    #[cfg(test)]
    pub game_alive_stub: Option<bool>,
    /// Test seam: replaces the `pgrep -x Cyberpunk2077` fallback.
    #[cfg(test)]
    pub game_pgrep_stub: Option<Option<u32>>,
    pub quit: bool,
    pub hits: RefCell<Vec<Hit>>,
    pub mouse: Option<(u16, u16)>,
}

impl App {
    /// Synchronous construction: used by `--dump`/`--explain`/tests.
    pub fn new(root: PathBuf, game_override: Option<PathBuf>) -> App {
        let mut app = Self::assemble(root, game_override);
        app.load_nexus_sync();
        app
    }

    /// Interactive launch: return immediately with an empty NEXUS state and
    /// load/classify the explorer index on a worker thread.
    pub fn new_lazy(root: PathBuf, game_override: Option<PathBuf>) -> App {
        let mut app = Self::assemble(root, game_override);
        app.start_nexus_load();
        app.refresh_state_status();
        app
    }

    fn assemble(root: PathBuf, game_override: Option<PathBuf>) -> App {
        let repo = load_repo(&root, game_override.as_deref());
        let perf = load_perf_state(&root);
        App {
            root,
            game_override,
            repo,
            tab: Tab::Hero,
            hero_focus: 0,
            perf,
            perf_selected: 0,
            perf_auto_ran: false,
            tick: 0,
            tz: tz_offset_secs(),
            mods: ModsState::default(),
            launch: LaunchState::default(),
            nexus: NexusState::default(),
            nexus_load: None,
            state_refresh: None,
            run_report: None,
            launch_state_stamp: None,
            probe_pending: None,
            manifest_op: None,
            scrollbar_rects: RefCell::new(Vec::new()),
            scroll_drag: None,
            job: None,
            overlay: None,
            confirm: None,
            toast: None,
            started: Instant::now(),
            game_pid: None,
            game_child: None,
            game_started: None,
            game_mode: String::new(),
            last_game_check: Instant::now(),
            #[cfg(test)]
            game_alive_stub: None,
            #[cfg(test)]
            game_pgrep_stub: None,
            quit: false,
            hits: RefCell::new(Vec::new()),
            mouse: None,
        }
    }

    pub fn reload(&mut self) {
        self.repo = load_repo(&self.root, self.game_override.as_deref());
        self.reclassify();
        let n = self.mods_filtered().len();
        if self.mods.selected >= n {
            self.mods.selected = n.saturating_sub(1);
        }
        let nn = self.nexus_filtered().len();
        if self.nexus.selected >= nn {
            self.nexus.selected = nn.saturating_sub(1);
        }
        self.reload_perf();
    }

    /// Re-read `out/perf/state.json` and keep the preset selection in range.
    pub fn reload_perf(&mut self) {
        self.perf = load_perf_state(&self.root);
        let n = self.perf.presets.len();
        if self.perf_selected >= n {
            self.perf_selected = n.saturating_sub(1);
        }
    }

    // ------------------------------------------------------- game state history

    /// Re-read `out/state/status.json` (the game-state history summary).
    pub fn reload_state(&mut self) {
        self.repo.state = load_state_summary(&self.root);
    }

    /// Kick off `macwall_state.py status --write-cache` on a worker thread; the
    /// summary is picked up by `poll_state_refresh` on a later tick.
    pub fn refresh_state_status(&mut self) {
        if self.state_refresh.is_some() {
            return;
        }
        self.spawn_state_commands(vec![state_status_argv()], "state status");
    }

    /// Run state helper commands in order on a worker thread (never the UI
    /// thread). Exit 3 (not initialised) is a silent skip; any other non-zero
    /// exit becomes a warning toast when the worker reports back.
    fn spawn_state_commands(&mut self, cmds: Vec<Vec<String>>, label: &str) {
        if !state_wiring_enabled() || cfg!(test) {
            return;
        }
        let root = self.root.clone();
        let label = label.to_string();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let mut warning = None;
            for argv in cmds {
                let code = Command::new("python3")
                    .args(&argv)
                    .current_dir(&root)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status()
                    .ok()
                    .and_then(|s| s.code())
                    .unwrap_or(-1);
                if code != 0 && code != 3 && warning.is_none() {
                    warning = Some(format!("{label} failed (exit {code})"));
                }
            }
            let _ = tx.send(warning);
        });
        self.state_refresh = Some(rx);
    }

    /// Explain the session that just ended (crashes, plugins that did not load, what changed). Read-only.
    fn start_run_report(&mut self) {
        if cfg!(test) {
            return;
        }
        let root = self.root.clone();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let done = Command::new("python3")
                .args(run_report_argv())
                .current_dir(&root)
                .stdin(Stdio::null())
                .stderr(Stdio::null())
                .output();
            let _ = tx.send(match done {
                Ok(out) => (
                    out.status.code(),
                    String::from_utf8_lossy(&out.stdout).to_string(),
                ),
                Err(_) => (None, String::new()),
            });
        });
        self.run_report = Some(rx);
    }

    pub fn poll_run_report(&mut self) {
        let outcome = match &self.run_report {
            None => return,
            Some(rx) => rx.try_recv(),
        };
        match outcome {
            Ok((code, line)) => {
                self.run_report = None;
                if let Some((text, kind)) = run_report_toast(code, &line) {
                    self.toast(text, kind);
                }
            }
            Err(mpsc::TryRecvError::Empty) => {}
            Err(mpsc::TryRecvError::Disconnected) => self.run_report = None,
        }
    }

    pub fn poll_state_refresh(&mut self) {
        let outcome = match &self.state_refresh {
            None => return,
            Some(rx) => rx.try_recv(),
        };
        match outcome {
            Ok(warning) => {
                self.state_refresh = None;
                self.reload_state();
                if let Some(w) = warning {
                    self.toast(w, ToastKind::Warn);
                }
            }
            Err(mpsc::TryRecvError::Empty) => {}
            Err(mpsc::TryRecvError::Disconnected) => {
                self.state_refresh = None;
            }
        }
    }

    /// Best-effort `snapshot -m "before launch"` before the game starts, bounded
    /// by STATE_SNAPSHOT_TIMEOUT so a slow scan never holds up the launch.
    pub fn pre_launch_snapshot(&mut self, stamp: &str) {
        if !state_wiring_enabled() || cfg!(test) {
            return;
        }
        let (before, _) = launch_state_tags(stamp);
        let argv = state_snapshot_argv("before launch", &before);
        let root = self.root.clone();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let code = Command::new("python3")
                .args(&argv)
                .current_dir(&root)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .ok()
                .and_then(|s| s.code())
                .unwrap_or(-1);
            let _ = tx.send(code);
        });
        match rx.recv_timeout(STATE_SNAPSHOT_TIMEOUT) {
            Ok(0) | Ok(3) => {}
            Ok(code) => self.toast(
                format!("state snapshot before launch failed (exit {code})"),
                ToastKind::Warn,
            ),
            Err(_) => self.toast(
                "state snapshot before launch timed out — launching anyway",
                ToastKind::Warn,
            ),
        }
    }

    /// Post-launch hook: snapshot the game folder once the tracked session ends,
    /// then refresh the status cache.
    fn post_launch_state(&mut self, stamp: &str) {
        let (_, after) = launch_state_tags(stamp);
        let cmds = vec![
            state_snapshot_argv("after launch", &after),
            state_status_argv(),
        ];
        self.spawn_state_commands(cmds, "state snapshot after launch");
    }

    /// Launch the game with the before/after state snapshots wired in.
    fn launch_with_state_snapshots(&mut self, label: &str, prog: &str, args: &[String]) {
        let stamp = launch_state_stamp(now_secs());
        if state_wiring_enabled() {
            self.pre_launch_snapshot(&stamp);
            self.launch_state_stamp = Some(stamp);
        }
        self.launch_detached(label, prog, args);
        if self.game_pid.is_none() {
            // The spawn failed: nothing will exit, so drop the post-launch hook.
            self.launch_state_stamp = None;
        }
    }

    /// Refresh job completion: sync in tests, non-blocking thread in production.
    fn load_nexus(&mut self) {
        if cfg!(test) {
            self.load_nexus_sync();
        } else {
            self.start_nexus_load();
        }
    }

    fn load_nexus_sync(&mut self) {
        let snap = build_nexus_snapshot(&self.root, &self.repo.frameworks, &self.repo.mods);
        self.apply_nexus_snapshot(snap);
    }

    fn start_nexus_load(&mut self) {
        if self.nexus_load.is_some() {
            return;
        }
        let root = self.root.clone();
        let frameworks = self.repo.frameworks.clone();
        let manifest = self.repo.mods.clone();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let snap = build_nexus_snapshot(&root, &frameworks, &manifest);
            let _ = tx.send(snap);
        });
        self.nexus_load = Some(rx);
    }

    fn apply_nexus_snapshot(&mut self, snap: NexusLoad) {
        self.nexus.catalog = snap.catalog;
        self.nexus.classifications = snap.classifications;
        self.nexus.files = snap.files;
        self.nexus.invalidate_cache();
        let n = self.nexus_shown_count();
        if self.nexus.selected >= n {
            self.nexus.selected = n.saturating_sub(1);
        }
    }

    pub fn nexus_loading(&self) -> bool {
        self.nexus_load.is_some()
    }

    pub fn poll_nexus_load(&mut self) {
        let outcome = match &self.nexus_load {
            None => return,
            Some(rx) => rx.try_recv(),
        };
        match outcome {
            Ok(snap) => {
                self.nexus_load = None;
                self.apply_nexus_snapshot(snap);
            }
            Err(mpsc::TryRecvError::Empty) => {}
            Err(mpsc::TryRecvError::Disconnected) => {
                self.nexus_load = None;
                self.toast("nexus index load failed", ToastKind::Warn);
            }
        }
    }

    fn reclassify(&mut self) {
        self.nexus.classifications.clear();
        self.nexus.files = load_files_cache(&self.root);
        let Some(cat) = &self.nexus.catalog else {
            return;
        };
        let mut map = HashMap::with_capacity(cat.mods.len());
        for m in &cat.mods {
            let c = classify(m, &self.repo.frameworks, &self.repo.mods, &self.nexus.files);
            map.insert(m.mod_id, c);
        }
        self.nexus.classifications = map;
        self.nexus.invalidate_cache();
        self.write_classifications_cache();
    }

    /// Persist compact tiers for tools/nexus_media.py (production runs only).
    fn write_classifications_cache(&self) {
        if cfg!(test) {
            return;
        }
        let dir = self.root.join("cache/nexus");
        if !dir.is_dir() {
            return;
        }
        let Some(cat) = &self.nexus.catalog else {
            return;
        };
        let mut out = String::new();
        for m in &cat.mods {
            let Some(c) = self.nexus.classifications.get(&m.mod_id) else {
                continue;
            };
            let tier = match c.tier {
                Tier::DropIn => "DropIn",
                Tier::PortedStack => "PortedStack",
                Tier::NeedsDep => "NeedsDep",
                Tier::FitOld => "FitOld",
                Tier::NeedsBump => "NeedsBump",
                Tier::KnownIssue => "KnownIssue",
                Tier::NeedsPort => "NeedsPort",
                Tier::Unknown => "Unknown",
            };
            out.push_str(&format!(
                "{{\"modId\":{},\"tier\":\"{}\"}}\n",
                m.mod_id, tier
            ));
        }
        let path = dir.join("classifications.jsonl");
        let tmp = dir.join("classifications.jsonl.tmp");
        if fs::write(&tmp, out).is_ok() {
            let _ = fs::rename(&tmp, &path);
        }
    }

    pub fn toast(&mut self, text: impl Into<String>, kind: ToastKind) {
        self.toast = Some(Toast {
            text: text.into(),
            kind,
            at: Instant::now(),
        });
    }

    pub fn add_hit(&self, rect: Rect, action: HitAction) {
        self.hits.borrow_mut().push(Hit { rect, action });
    }

    pub fn hovered(&self, rect: Rect) -> bool {
        self.mouse
            .map(|(x, y)| x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height)
            .unwrap_or(false)
    }

    /// True while the pointer sits on a scrollbar (or one is being dragged):
    /// row hover markers in the lists yield to the bar in that case.
    pub fn on_scrollbar(&self) -> bool {
        if self.scroll_drag.is_some() {
            return true;
        }
        self.mouse
            .map(|(x, y)| self.scrollbar_at(x, y).is_some())
            .unwrap_or(false)
    }

    pub fn scrollbar_at(&self, x: u16, y: u16) -> Option<ScrollBarInfo> {
        self.scrollbar_rects
            .borrow()
            .iter()
            .find(|b| {
                x >= b.track.x
                    && x < b.track.x + b.track.width
                    && y >= b.track.y
                    && y < b.track.y + b.track.height
            })
            .cloned()
    }

    /// Map a pointer row onto the grabbed pane's scroll position; the thumb
    /// centers under the pointer while the button is held.
    pub fn scroll_follow(&mut self, y: u16) {
        let Some(drag) = self.scroll_drag else { return };
        let info = drag.info;
        // rows span the full track: top row maps to 0.0, bottom row to 1.0
        let span = (info.track.height.max(2) - 1) as f32;
        let frac = ((y.saturating_sub(info.track.y) as f32) / span).clamp(0.0, 1.0);
        match info.pane {
            ScrollPane::ModsList => {
                let len = self.mods_filtered().len();
                if len > 0 {
                    self.mods.selected = (frac * (len - 1) as f32).round() as usize;
                }
            }
            ScrollPane::NexusList => {
                let rows = self.nexus_display_rows();
                if !rows.is_empty() {
                    let target = (frac * (rows.len() - 1) as f32).round() as usize;
                    let mut best: Option<(usize, usize)> = None;
                    for (di, row) in rows.iter().enumerate() {
                        if let NexusDisplayRow::Mod { global, .. } = row {
                            let dist = di.abs_diff(target);
                            if best.map(|(bd, _)| dist < bd).unwrap_or(true) {
                                best = Some((dist, *global));
                            }
                        }
                    }
                    if let Some((_, global)) = best {
                        self.nexus.selected = global;
                    }
                }
            }
            ScrollPane::ModsDetail => {
                let max = info.total.saturating_sub(info.visible);
                self.mods.detail_scroll = (frac * max as f32).round() as usize;
            }
            ScrollPane::NexusDetail => {
                let max = info.total.saturating_sub(info.visible);
                self.nexus.detail_scroll = (frac * max as f32).round() as usize;
            }
        }
    }

    pub fn hit_at(&self, x: u16, y: u16) -> Option<HitAction> {
        self.hits
            .borrow()
            .iter()
            .rev()
            .find(|h| x >= h.rect.x && x < h.rect.x + h.rect.width && y >= h.rect.y && y < h.rect.y + h.rect.height)
            .map(|h| h.action)
    }
    pub fn job_running(&self) -> bool {
        self.job.as_ref().map(|j| j.running()).unwrap_or(false)
    }

    pub fn console_open(&self) -> bool {
        matches!(self.overlay, Some(Overlay::Console))
    }

    pub fn poll_job(&mut self) {
        let finished = self.job.as_mut().map(|j| j.poll()).unwrap_or(false);
        if !finished {
            return;
        }
        let Some(job) = &self.job else { return };
        let code = job.code.unwrap_or(-1);
        let kind = job.kind;
        let title = job.title.clone();
        let target = job.target.clone();
        match kind {
            JobKind::Admit => {
                if code == 0 {
                    self.reload();
                    self.toast(format!("✓ {title} passed"), ToastKind::Good);
                } else {
                    self.toast(format!("✗ {title} failed (exit {code})"), ToastKind::Bad);
                }
            }
            JobKind::NexusRefresh => {
                if code == 0 {
                    self.load_nexus();
                    self.toast("✓ catalog refreshed", ToastKind::Good);
                } else {
                    self.toast(format!("✗ nexus fetch failed (exit {code})"), ToastKind::Bad);
                }
            }
            JobKind::NexusFiles => {
                if code == 0 {
                    // reclassify reloads the files cache and every tier, so the
                    // probe is visible immediately (tiers strip, VERSIONS block)
                    self.reclassify();
                    self.toast(format!("✓ {title} — versions cached"), ToastKind::Good);
                    match self.probe_pending.take() {
                        Some(ProbeFollow::Versions { mod_id, mod_name }) => {
                            let has_files = self
                                .nexus
                                .files
                                .get(mod_id)
                                .map(|f| !f.files.is_empty())
                                .unwrap_or(false);
                            if has_files {
                                self.open_versions_overlay_for(mod_id, mod_name);
                            } else {
                                self.overlay = None;
                                self.toast(
                                    format!("probe finished but #{mod_id} listed no files"),
                                    ToastKind::Warn,
                                );
                            }
                        }
                        None => {
                            if self.console_open() {
                                self.overlay = None;
                            }
                        }
                    }
                } else {
                    let _ = self.probe_pending.take();
                    let why = if code == 3 {
                        "probe stopped: Nexus hourly/daily quota low".to_string()
                    } else {
                        format!("version probe failed (exit {code})")
                    };
                    self.toast(format!("✗ {why}"), ToastKind::Bad);
                }
            }
            JobKind::Preflight | JobKind::Verify => {
                if code == 0 {
                    self.reload();
                    self.toast(format!("✓ {title} passed"), ToastKind::Good);
                } else {
                    self.reload();
                    self.toast(format!("✗ {title} failed (exit {code})"), ToastKind::Bad);
                }
            }
            JobKind::Launch => {
                if code == 0 {
                    self.reload();
                    self.toast("✓ game session ended cleanly", ToastKind::Good);
                } else {
                    self.reload();
                    self.toast(
                        format!("game exited with code {code}"),
                        if code == 143 || code == 0 { ToastKind::Info } else { ToastKind::Warn },
                    );
                }
            }
            JobKind::CheckedBoot => {
                self.reload();
                if code == 0 {
                    self.toast(format!("✓ {title} — PASS"), ToastKind::Good);
                } else {
                    self.toast(format!("✗ {title} — FAIL (exit {code})"), ToastKind::Bad);
                }
            }
            JobKind::Plan => {
                if code == 0 {
                    self.toast(format!("✓ {title} done"), ToastKind::Good);
                } else {
                    self.toast(format!("✗ {title} exited {code}"), ToastKind::Bad);
                }
            }
            JobKind::Other => {
                let op = self.manifest_op.take();
                if code == 0 {
                    self.reload();
                    match op {
                        Some(ManifestOp::Remove { name }) => {
                            self.toast(format!("✓ {name} removed · deferred for next boot"), ToastKind::Good);
                        }
                        None => self.toast(format!("✓ {title} — manifest updated"), ToastKind::Good),
                    }
                } else {
                    match op {
                        Some(ManifestOp::Remove { name }) => {
                            self.toast(format!("✗ remove {name} failed (exit {code})"), ToastKind::Bad);
                        }
                        None => self.toast(format!("✗ {title} exited {code}"), ToastKind::Bad),
                    }
                }
            }
            JobKind::Perf => {
                if code == 0 {
                    self.reload_perf();
                    self.toast(format!("✓ {title}"), ToastKind::Good);
                } else if code == 2 {
                    self.toast(
                        "refused: game running or preset invalid — see c",
                        ToastKind::Warn,
                    );
                } else {
                    self.toast(format!("✗ {title} failed (exit {code})"), ToastKind::Bad);
                }
            }
        }
        let _ = target;
    }

    // ------------------------------------------------------------- mods view

    /// Filtered MODS rows in display order: fixed status groups
    /// (installed → deferred), alphabetical inside.
    pub fn mods_filtered(&self) -> Vec<usize> {
        let q = self.mods.query.trim().to_lowercase();
        let mut idx: Vec<usize> = self
            .repo
            .mods
            .iter()
            .enumerate()
            .filter(|(_, m)| {
                if self.repo.is_framework_mod(m) {
                    return false;
                }
                if let Some(f) = self.mods.status_filter {
                    if m.effective_kind() != f {
                        return false;
                    }
                }
                if q.is_empty() {
                    return true;
                }
                m.name.to_lowercase().contains(&q)
                    || m.id.to_lowercase().contains(&q)
                    || m.notes.to_lowercase().contains(&q)
                    || m.batch.to_lowercase().contains(&q)
            })
            .map(|(i, _)| i)
            .collect();
        idx.sort_by(|a, b| {
            let ma = &self.repo.mods[*a];
            let mb = &self.repo.mods[*b];
            ma.effective_kind()
                .rank()
                .cmp(&mb.effective_kind().rank())
                .then_with(|| ma.name.to_lowercase().cmp(&mb.name.to_lowercase()))
                .then_with(|| ma.id.to_lowercase().cmp(&mb.id.to_lowercase()))
        });
        idx
    }

    pub fn selected_mod(&self) -> Option<&ModEntry> {
        let filtered = self.mods_filtered();
        filtered
            .get(self.mods.selected)
            .and_then(|i| self.repo.mods.get(*i))
    }

    pub fn mods_move(&mut self, delta: isize) {
        let n = self.mods_filtered().len();
        if n == 0 {
            self.mods.selected = 0;
            return;
        }
        let cur = self.mods.selected as isize + delta;
        self.mods.selected = cur.clamp(0, n as isize - 1) as usize;
        self.mods.detail_scroll = 0;
    }

    pub fn cycle_status_filter(&mut self) {
        self.mods.status_filter = match self.mods.status_filter {
            None => Some(StatusKind::Installed),
            Some(StatusKind::Installed) => Some(StatusKind::Deferred),
            Some(StatusKind::Deferred) => None,
        };
        self.mods.selected = 0;
        self.mods.scroll = 0;
    }

    // ------------------------------------------------------------ nexus view

    fn nexus_is_framework(&self, m: &NexusMod) -> bool {
        self.nexus
            .classifications
            .get(&m.mod_id)
            .map(|c| c.tier == Tier::PortedStack)
            .unwrap_or(false)
    }

    fn nexus_is_my_mod(&self, m: &NexusMod) -> bool {
        manifest_match_entry(m, &self.repo.mods).is_some()
    }

    fn nexus_section_for(&self, m: &NexusMod) -> NexusSection {
        if self.nexus_is_framework(m) {
            NexusSection::Frameworks
        } else if self.nexus_is_my_mod(m) {
            NexusSection::MyMods
        } else {
            NexusSection::Others
        }
    }

    /// Shared NEXUS candidate predicate. `apply_category` is false only for
    /// `nexus_categories`, which counts alternatives while ignoring the active
    /// category filter.
    fn nexus_matches(
        &self,
        m: &NexusMod,
        q: &str,
        q_norm: &str,
        now: u64,
        max_age: u64,
        apply_tier: bool,
        apply_category: bool,
    ) -> bool {
        if apply_tier {
            if let Some(tier) = self.nexus.tier_filter {
                match self.nexus.classifications.get(&m.mod_id) {
                    Some(c) if c.tier == tier => {}
                    _ => return false,
                }
            }
        }
        if apply_category {
            if let Some(want) = self
                .nexus
                .category_filter
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                let hit = m
                    .category_or_mod_category()
                    .map(|got| got.eq_ignore_ascii_case(want))
                    .unwrap_or(false);
                if !hit {
                    return false;
                }
            }
        }
        if !self
            .nexus
            .adult_filter
            .allows(m.adult_content.unwrap_or(false))
        {
            return false;
        }
        let is_frameworks = self.nexus_is_framework(m);
        let is_mine = self.nexus_is_my_mod(m);
        let scope_ok = match self.nexus.scope {
            NexusScope::All => true,
            NexusScope::Frameworks => is_frameworks,
            NexusScope::MyMods => is_mine && !is_frameworks,
            NexusScope::Others => !is_frameworks && !is_mine,
        };
        if !scope_ok {
            return false;
        }
        if !is_mine && !is_fresh(m, now, max_age) {
            return false;
        }
        if q.is_empty() {
            return true;
        }
        let hay = format!(
            "{} {} {} {} {} {}",
            m.name,
            m.mod_id,
            m.author.as_deref().unwrap_or(""),
            m.summary.as_deref().unwrap_or(""),
            m.category_or_mod_category().unwrap_or_default(),
            m.tag_names().join(" ")
        )
        .to_lowercase();
        hay.contains(q) || (!q_norm.is_empty() && norm_name(&hay).contains(q_norm))
    }

    fn nexus_cache_key(&self) -> String {
        let mut h = DefaultHasher::new();
        for e in &self.repo.mods {
            e.id.hash(&mut h);
            e.name.hash(&mut h);
            e.nexus.hash(&mut h);
        }
        let (cat_len, cat_loaded) = self
            .nexus
            .catalog
            .as_ref()
            .map(|c| (c.mods.len(), c.loaded_at))
            .unwrap_or((0, 0));
        format!(
            "{}|{:?}|{:?}|{:?}|{:?}|{}|{}|{}|{}|{}|{}|{}",
            self.nexus.query,
            self.nexus.tier_filter,
            self.nexus.category_filter,
            self.nexus.adult_filter,
            self.nexus.scope,
            self.nexus.sort.label(),
            cat_len,
            cat_loaded,
            self.nexus.classifications.len(),
            self.repo.mods.len(),
            h.finish(),
            now_secs() / 86_400,
        )
    }

    /// One pass builds every derived NEXUS view: filtered display order,
    /// section headers, tier counts, category counts and fresh count. Cached in
    /// `NexusState.cache` so each frame is O(1) instead of rescanning/sorting
    /// the whole catalog several times.
    fn compute_nexus_cache(&self, key: &str) -> NexusCache {
        let mut cache = NexusCache {
            key: Some(key.to_string()),
            ..NexusCache::default()
        };
        let Some(cat) = &self.nexus.catalog else {
            return cache;
        };
        let q = self.nexus.query.trim().to_lowercase();
        let q_norm = norm_name(&q);
        let now = now_secs();
        let max_age = max_age_days();
        let want_cat = self
            .nexus
            .category_filter
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());

        let mut alias_ids: HashSet<u64> = HashSet::new();
        let mut exact_names: HashSet<String> = HashSet::new();
        for e in &self.repo.mods {
            if let Some(id) = e.nexus {
                alias_ids.insert(id);
            }
            let n = norm_name(&e.name);
            if n.len() >= 5 {
                exact_names.insert(n);
            }
        }

        let mut entries: Vec<(usize, NexusSection)> = Vec::new();
        let mut cat_counts: HashMap<String, usize> = HashMap::new();
        let mut tier_counts = [0usize; 8];
        let mut fresh_count = 0usize;

        for (idx, m) in cat.mods.iter().enumerate() {
            let own = norm_name(&m.name);
            let is_mine = alias_ids.contains(&m.mod_id)
                || (!own.is_empty() && exact_names.contains(&own));
            let tier = self.nexus.classifications.get(&m.mod_id).map(|c| c.tier);
            let is_framework = tier == Some(Tier::PortedStack);
            let section = if is_framework {
                NexusSection::Frameworks
            } else if is_mine {
                NexusSection::MyMods
            } else {
                NexusSection::Others
            };
            let fresh = is_mine || is_fresh(m, now, max_age);
            if fresh {
                fresh_count += 1;
            }
            let scope_ok = match self.nexus.scope {
                NexusScope::All => true,
                NexusScope::Frameworks => is_framework,
                NexusScope::MyMods => is_mine && !is_framework,
                NexusScope::Others => !is_framework && !is_mine,
            };
            if !scope_ok
                || !fresh
                || !self
                    .nexus
                    .adult_filter
                    .allows(m.adult_content.unwrap_or(false))
            {
                continue;
            }
            let cat_opt = m.category_or_mod_category();
            if !q.is_empty() {
                let hay = format!(
                    "{} {} {} {} {} {}",
                    m.name,
                    m.mod_id,
                    m.author.as_deref().unwrap_or(""),
                    m.summary.as_deref().unwrap_or(""),
                    cat_opt.as_deref().unwrap_or(""),
                    m.tag_names().join(" ")
                )
                .to_lowercase();
                if !(hay.contains(&q) || (!q_norm.is_empty() && norm_name(&hay).contains(&q_norm)))
                {
                    continue;
                }
            }
            let cat_ok = match want_cat {
                Some(want) => cat_opt
                    .as_deref()
                    .map(|got| got.eq_ignore_ascii_case(want))
                    .unwrap_or(false),
                None => true,
            };
            let tier_ok = match self.nexus.tier_filter {
                Some(tf) => tier == Some(tf),
                None => true,
            };
            if cat_ok {
                if let Some(t) = tier {
                    tier_counts[t.index()] += 1;
                }
            }
            if tier_ok {
                if let Some(cat_name) = cat_opt {
                    *cat_counts.entry(cat_name).or_insert(0) += 1;
                }
            }
            if cat_ok && tier_ok {
                entries.push((idx, section));
            }
        }

        let rank = |s: NexusSection| match s {
            NexusSection::Frameworks => 0u8,
            NexusSection::MyMods => 1,
            NexusSection::Others => 2,
        };
        let sort = self.nexus.sort;
        entries.sort_by(|(ia, sa), (ib, sb)| {
            rank(*sa).cmp(&rank(*sb)).then_with(|| {
                let ma = &cat.mods[*ia];
                let mb = &cat.mods[*ib];
                let primary = match sort {
                    NexusSort::Endorsements => {
                        mb.endorsements.unwrap_or(0).cmp(&ma.endorsements.unwrap_or(0))
                    }
                    NexusSort::Downloads => mb.downloads.unwrap_or(0).cmp(&ma.downloads.unwrap_or(0)),
                    NexusSort::Updated => mb.updated_at.cmp(&ma.updated_at),
                    NexusSort::Name => ma.name.to_lowercase().cmp(&mb.name.to_lowercase()),
                };
                primary.then_with(|| {
                    mb.endorsements.unwrap_or(0).cmp(&ma.endorsements.unwrap_or(0))
                })
            })
        });

        cache.filtered = entries.iter().map(|(idx, _)| *idx).collect();
        let mut i = 0usize;
        while i < entries.len() {
            let section = entries[i].1;
            let start = i;
            while i < entries.len() && entries[i].1 == section {
                i += 1;
            }
            cache.display.push(NexusDisplayRow::Header {
                section,
                count: i - start,
            });
            for (off, (catalog, _)) in entries[start..i].iter().enumerate() {
                cache.display.push(NexusDisplayRow::Mod {
                    global: start + off,
                    catalog: *catalog,
                    section,
                });
            }
        }
        let mut cats: Vec<(String, usize)> = cat_counts.into_iter().collect();
        cats.sort_by(|a, b| {
            a.0.to_lowercase()
                .cmp(&b.0.to_lowercase())
                .then_with(|| a.0.cmp(&b.0))
        });
        cache.tier_counts = tier_counts;
        cache.fresh_count = fresh_count;
        cache.categories = cats;
        cache
    }

    fn ensure_nexus_cache(&self) -> std::cell::Ref<'_, NexusCache> {
        let key = self.nexus_cache_key();
        let stale = {
            let c = self.nexus.cache.borrow();
            c.key.as_deref() != Some(key.as_str())
        };
        if stale {
            let computed = self.compute_nexus_cache(&key);
            *self.nexus.cache.borrow_mut() = computed;
        }
        self.nexus.cache.borrow()
    }

    pub fn nexus_filtered(&self) -> Vec<usize> {
        self.ensure_nexus_cache().filtered.clone()
    }

    pub fn nexus_shown_count(&self) -> usize {
        self.ensure_nexus_cache().filtered.len()
    }

    /// Runtime categories sorted alphabetically, with counts computed under the
    /// current tier/adult/scope/freshness/query filters but ignoring the active
    /// category filter itself.
    pub fn nexus_categories(&self) -> Vec<(String, usize)> {
        self.ensure_nexus_cache().categories.clone()
    }

    pub fn nexus_selected(&self) -> Option<(&NexusMod, Option<&Classification>)> {
        let cat = self.nexus.catalog.as_ref()?;
        let i = {
            let cache = self.ensure_nexus_cache();
            *cache.filtered.get(self.nexus.selected)?
        };
        let m = cat.mods.get(i)?;
        Some((m, self.nexus.classifications.get(&m.mod_id)))
    }

    pub fn nexus_move(&mut self, delta: isize) {
        let n = self.nexus_shown_count();
        if n == 0 {
            self.nexus.selected = 0;
            return;
        }
        let cur = self.nexus.selected as isize + delta;
        self.nexus.selected = cur.clamp(0, n as isize - 1) as usize;
        self.nexus.detail_scroll = 0;
    }

    /// Sectioned display rows for the NEXUS list: fixed section groups
    /// (ported frameworks → my mods → other mods), filtered order preserved
    /// inside each group. `global` is the position in `nexus_filtered()` and
    /// `catalog` the index into `catalog.mods`.
    pub fn nexus_display_rows(&self) -> Vec<NexusDisplayRow> {
        self.ensure_nexus_cache().display.clone()
    }

    pub fn cycle_tier_filter(&mut self) {
        let tiers = Tier::all();
        self.nexus.tier_filter = match self.nexus.tier_filter {
            None => Some(tiers[0]),
            Some(cur) => {
                let pos = tiers.iter().position(|t| *t == cur).unwrap_or(tiers.len() - 1);
                if pos + 1 < tiers.len() {
                    Some(tiers[pos + 1])
                } else {
                    None
                }
            }
        };
        self.nexus.selected = 0;
        self.nexus.scroll = 0;
        self.nexus.detail_scroll = 0;
    }

    pub fn cycle_adult_filter(&mut self) {
        self.nexus.adult_filter = self.nexus.adult_filter.next();
        self.nexus.selected = 0;
        self.nexus.scroll = 0;
        self.nexus.detail_scroll = 0;
    }


    pub fn cycle_nexus_scope(&mut self) {
        self.nexus.scope = self.nexus.scope.next();
        self.nexus.selected = 0;
        self.nexus.scroll = 0;
        self.nexus.detail_scroll = 0;
    }

    pub fn set_category_filter(&mut self, category: Option<String>) {
        self.nexus.category_filter = category
            .map(|c| c.trim().to_string())
            .filter(|c| !c.is_empty());
        self.nexus.selected = 0;
        self.nexus.scroll = 0;
        self.nexus.detail_scroll = 0;
    }

    pub fn category_filter_label(&self) -> String {
        self.nexus
            .category_filter
            .clone()
            .map(|c| c.trim().to_string())
            .filter(|c| !c.is_empty())
            .unwrap_or_else(|| "all".to_string())
    }

    pub fn clear_nexus_filters(&mut self) {
        self.nexus.tier_filter = None;
        self.nexus.category_filter = None;
        self.nexus.adult_filter = AdultFilter::All;
        self.nexus.scope = NexusScope::All;
        self.nexus.selected = 0;
        self.nexus.scroll = 0;
        self.nexus.detail_scroll = 0;
    }

    pub fn open_categories_overlay(&mut self) {
        let categories = self.nexus_categories();
        let selected = self
            .nexus
            .category_filter
            .as_deref()
            .map(str::trim)
            .filter(|c| !c.is_empty())
            .and_then(|current| {
                categories
                    .iter()
                    .position(|(name, _)| name.eq_ignore_ascii_case(current))
            })
            .map(|pos| pos + 1)
            .unwrap_or(0);
        self.overlay = Some(Overlay::Categories { selected });
    }

    pub fn categories_move(&mut self, delta: isize) {
        if !matches!(self.overlay.as_ref(), Some(Overlay::Categories { .. })) {
            return;
        }
        let len = 1 + self.nexus_categories().len();
        let Some(Overlay::Categories { selected }) = self.overlay.as_mut() else {
            return;
        };
        let cur = *selected as isize + delta;
        *selected = cur.clamp(0, len as isize - 1) as usize;
    }

    pub fn categories_confirm(&mut self, index: usize) {
        let categories = self.nexus_categories();
        let chosen = if index == 0 {
            None
        } else {
            categories.get(index - 1).map(|(name, _)| name.clone())
        };
        self.overlay = None;
        self.set_category_filter(chosen);
    }

    pub fn tier_counts(&self) -> [usize; 8] {
        self.ensure_nexus_cache().tier_counts
    }

    /// Count of catalog entries within the freshness window (plus manifest
    /// keepers outside it), for the cache line.
    pub fn nexus_fresh_count(&self) -> usize {
        self.ensure_nexus_cache().fresh_count
    }

    // ------------------------------------------------------------- job launch

    pub fn start_job(
        &mut self,
        title: &str,
        kind: JobKind,
        target: Option<String>,
        program: &str,
        args: &[String],
    ) {
        if self.job_running() {
            self.toast("a task is already running — press c to view", ToastKind::Warn);
            return;
        }
        let job = spawn_job(title, kind, target, program, args, &self.root);
        self.job = Some(job);
        self.toast(format!("▶ {title}"), ToastKind::Info);
    }

    pub fn launch_command(&self, mode: usize) -> (String, Vec<String>, &'static str) {
        let extra: Vec<String> = self
            .launch
            .args
            .split_whitespace()
            .map(|s| s.trim_matches('"').to_string())
            .filter(|s| !s.is_empty())
            .collect();
        if mode == 1 {
            let script = self.repo.game.join("launch_epic_test.sh");
            (script.to_string_lossy().to_string(), extra, "VANILLA")
        } else {
            let script = self.repo.game.join("launch_epic_modded.sh");
            (script.to_string_lossy().to_string(), extra, "MODDED")
        }
    }

    pub fn launch_command_preview(&self, mode: usize) -> String {
        let (prog, args, _) = self.launch_command(mode);
        let game = self.repo.game.to_string_lossy().to_string();
        let pretty = |raw: &str| -> String {
            if let Some(rest) = raw.strip_prefix(&game) {
                format!("$GAME{rest}")
            } else {
                shell_quote(raw)
            }
        };
        let mut parts = vec![pretty(&prog)];
        for a in args {
            parts.push(pretty(&a));
        }
        parts.join(" ")
    }

    pub fn begin_confirm(&mut self, action: ConfirmAction) {
        let is_launch = matches!(
            action,
            ConfirmAction::LaunchModded | ConfirmAction::LaunchVanilla
        );
        let is_perf = matches!(
            action,
            ConfirmAction::PerfApply { .. } | ConfirmAction::PerfRollback
        );
        if is_launch {
            // Freshness check before gating/confirming: reaps the spawned child
            // and falls back to pgrep, so a stale session cannot block relaunch.
            if self.revalidate_game(true) {
                self.toast("a game session is already running", ToastKind::Warn);
                return;
            }
        } else if is_perf {
            // Belt and braces: the Python tool refuses too, but presets stay
            // locked in the TUI while a game session is alive.
            if self.perf_locked() {
                self.toast("game running — presets locked", ToastKind::Warn);
                return;
            }
            if self.job_running() {
                self.toast("a task is already running — wait for it or open c", ToastKind::Warn);
                return;
            }
        } else if self.job_running() {
            self.toast("a task is already running — wait for it or open c", ToastKind::Warn);
            return;
        }
        self.confirm = Some(action);
    }

    pub fn confirm_selected(&mut self) {
        let Some(action) = self.confirm.take() else {
            return;
        };
        match action {
            ConfirmAction::Admit { id, name } => {
                let title = format!("admit {id}");
                let config = manifest_path(&self.root).to_string_lossy().to_string();
                let args = vec![
                    "tools/macwall_admit.py".to_string(),
                    "--config".to_string(),
                    config,
                    "--apply".to_string(),
                    id.clone(),
                ];
                self.start_job(&title, JobKind::Admit, Some(id), "python3", &args);
                self.toast(format!("admit {name} — see c"), ToastKind::Info);
            }
            ConfirmAction::LaunchModded => {
                let (prog, args, label) = self.launch_command(0);
                self.launch_with_state_snapshots(label, &prog, &args);
            }
            ConfirmAction::LaunchVanilla => {
                let (prog, args, label) = self.launch_command(1);
                self.launch_with_state_snapshots(label, &prog, &args);
            }
            ConfirmAction::RefreshNexus => {
                let limit = std::env::var("MACWALL_NEXUS_LIMIT").or_else(|_| std::env::var("NIGHTKIT_NEXUS_LIMIT"))
                    .ok()
                    .and_then(|v| v.parse::<u64>().ok())
                    .unwrap_or(500);
                let args = vec![
                    "tools/nexus_index.py".to_string(),
                    "--refresh".to_string(),
                    "--limit".to_string(),
                    limit.to_string(),
                    "--detail-limit".to_string(),
                    limit.to_string(),
                    "--max-requests".to_string(),
                    "60".to_string(),
                    "--delay".to_string(),
                    "0.8".to_string(),
                ];
                self.start_job("nexus index refresh", JobKind::NexusRefresh, None, "python3", &args);
            }
            ConfirmAction::Preflight => {
                let args = vec!["tools/preflight.py".to_string()];
                self.start_job("preflight", JobKind::Preflight, None, "python3", &args);
            }
            ConfirmAction::Verify => {
                let game = self.repo.game.to_string_lossy().to_string();
                let args = vec!["scripts/verify.sh".to_string(), game];
                self.start_job("verify", JobKind::Verify, None, "bash", &args);
            }
            ConfirmAction::PerfApply { id, label: _ } => {
                let title = format!("perf apply {id}");
                let args = vec![
                    "tools/perf_bench.py".to_string(),
                    "apply".to_string(),
                    id.clone(),
                    "--yes".to_string(),
                ];
                self.start_job(&title, JobKind::Perf, Some(id), "python3", &args);
            }
            ConfirmAction::PerfRollback => {
                let args = vec![
                    "tools/perf_bench.py".to_string(),
                    "rollback".to_string(),
                ];
                self.start_job("perf rollback", JobKind::Perf, None, "python3", &args);
            }
        }
    }

    /// Jump to a `repo.mods` index (Overview attention rows / NEXUS `[j]`):
    /// clears the MODS filters and selects its position in the grouped list.
    pub fn jump_to_mod(&mut self, index: usize) {
        self.tab = Tab::Mods;
        self.mods.query.clear();
        self.mods.editing_query = false;
        self.mods.status_filter = None;
        let filtered = self.mods_filtered();
        self.mods.selected = filtered.iter().position(|i| *i == index).unwrap_or(0);
        self.mods.detail_scroll = 0;
    }

    /// `mods.yaml` entry matching the selected NEXUS candidate (index, entry).
    pub fn nexus_counterpart(&self) -> Option<(usize, &ModEntry)> {
        let (m, _) = self.nexus_selected()?;
        let entry = manifest_match_entry(m, &self.repo.mods)?;
        let idx = self.repo.mods.iter().position(|e| e.id == entry.id)?;
        Some((idx, &self.repo.mods[idx]))
    }

    /// NEXUS `[j] open in mods`: jump to the installed counterpart (same
    /// semantics as the Overview attention `JumpMod`).
    pub fn jump_to_counterpart_mod(&mut self) {
        let Some(idx) = self.nexus_counterpart().map(|(i, _)| i) else {
            return;
        };
        self.jump_to_mod(idx);
    }

    /// MODS `[x] on nexus`: switch to NEXUS and prefill the search with the
    /// mod's normalized name so the candidate list filters to it.
    pub fn open_selected_mod_on_nexus(&mut self) {
        let Some(name) = self.selected_mod().map(|m| m.name.clone()) else {
            return;
        };
        let q = norm_name(&name);
        if q.is_empty() {
            self.toast("mod has no searchable name", ToastKind::Warn);
            return;
        }
        self.tab = Tab::Nexus;
        self.mods.editing_query = false;
        self.nexus.query = q;
        self.nexus.editing_query = false;
        self.nexus.tier_filter = None;
        self.nexus.category_filter = None;
        self.nexus.adult_filter = AdultFilter::All;
        self.nexus.scope = NexusScope::All;
        self.nexus.selected = 0;
        self.nexus.scroll = 0;
        self.nexus.detail_scroll = 0;
    }

    /// NEXUS `[enter]` / `[v] versions`: open the read-only versions overlay for
    /// the focused mod, probing once when nothing is cached yet.
    pub fn open_nexus_versions(&mut self) {
        let Some((mod_id, mod_name)) = self
            .nexus_selected()
            .map(|(m, _)| (m.mod_id, m.name.clone()))
        else {
            return;
        };
        self.open_versions_overlay_for(mod_id, mod_name);
    }

    /// Open the versions overlay for one mod, probing once when uncached.
    pub fn open_versions_overlay_for(&mut self, mod_id: u64, mod_name: String) {
        let has_files = self
            .nexus
            .files
            .get(mod_id)
            .map(|f| !f.files.is_empty())
            .unwrap_or(false);
        if has_files {
            self.overlay = Some(Overlay::Versions {
                mod_id,
                mod_name,
                selected: 0,
            });
        } else {
            self.start_nexus_files_probe(mod_id, mod_name, false);
        }
    }

    /// NEXUS `[R] reprobe`: re-run tools/nexus_files.py with `--refresh` for the
    /// focused mod, then reopen the versions overlay on success.
    pub fn reprobe_nexus_files(&mut self) {
        let Some((mod_id, mod_name)) = self
            .nexus_selected()
            .map(|(m, _)| (m.mod_id, m.name.clone()))
        else {
            return;
        };
        self.start_nexus_files_probe(mod_id, mod_name, true);
    }

    pub fn versions_move(&mut self, delta: isize) {
        let Some(Overlay::Versions { mod_id, .. }) = self.overlay.as_ref() else {
            return;
        };
        let mod_id = *mod_id;
        let len = self
            .nexus
            .files
            .get(mod_id)
            .map(|f| f.files.len())
            .unwrap_or(0);
        let Some(Overlay::Versions { selected, .. }) = self.overlay.as_mut() else {
            return;
        };
        if len == 0 {
            *selected = 0;
            return;
        }
        let cur = *selected as isize + delta;
        *selected = cur.clamp(0, len as isize - 1) as usize;
    }

    /// Explicit, user-triggered probe: run tools/nexus_files.py for one mod with
    /// its output streamed in the console overlay, then open the versions
    /// overlay. `refresh` adds `--refresh` so an existing cache is re-probed.
    pub fn start_nexus_files_probe(&mut self, mod_id: u64, mod_name: String, refresh: bool) {
        if self.job_running() {
            self.toast("a task is already running — wait for it or open c", ToastKind::Warn);
            return;
        }
        let title = if refresh {
            format!("reprobe versions #{mod_id}")
        } else {
            format!("probe versions #{mod_id}")
        };
        let mut args = vec![
            "tools/nexus_files.py".to_string(),
            "--mod-id".to_string(),
            mod_id.to_string(),
        ];
        if refresh {
            args.push("--refresh".to_string());
        }
        self.start_job(
            &title,
            JobKind::NexusFiles,
            Some(mod_id.to_string()),
            "python3",
            &args,
        );
        self.probe_pending = Some(ProbeFollow::Versions { mod_id, mod_name });
        if let Some(job) = self.job.as_mut() {
            job.show_console = true;
        }
        self.overlay = Some(Overlay::Console);
    }

    // ------------------------------------------------------------ mod actions

    /// MODS `[a] add · next boot`: the existing admit pipeline
    /// (`macwall_admit.py --apply <id>` behind its confirm), greyed out when the
    /// mod is already loaded.
    pub fn admit_selected_mod(&mut self) {
        let Some(m) = self.selected_mod().cloned() else {
            return;
        };
        if mod_is_loaded(&m) {
            return; // greyed: already loaded for the next boot
        }
        self.begin_confirm(ConfirmAction::Admit {
            id: m.id.clone(),
            name: m.name.clone(),
        });
    }

    /// MODS `[r] remove · next boot`: tools/macwall_remove.py snapshots, deletes
    /// the destinations the admit report recorded and flips the entry to
    /// deferred. Streamed in the console; state reloads on success.
    pub fn remove_selected_mod(&mut self) {
        let Some(m) = self.selected_mod().cloned() else {
            return;
        };
        if !mod_is_loaded(&m) {
            return; // greyed: nothing loaded to remove
        }
        if self.job_running() {
            self.toast("a task is already running — wait for it or open c", ToastKind::Warn);
            return;
        }
        let config = manifest_path(&self.root);
        let game = self.repo.game.to_string_lossy().to_string();
        let args = vec![
            "tools/macwall_remove.py".to_string(),
            "--config".to_string(),
            config.to_string_lossy().to_string(),
            "--id".to_string(),
            m.id.clone(),
            "--game".to_string(),
            game,
        ];
        self.manifest_op = Some(ManifestOp::Remove {
            name: m.name.clone(),
        });
        let title = format!("remove {}", m.id);
        self.start_job(&title, JobKind::Other, Some(m.id.clone()), "python3", &args);
        if let Some(job) = self.job.as_mut() {
            job.show_console = true;
        }
        self.overlay = Some(Overlay::Console);
    }

    /// MODS `[v] versions`: resolve the selected mod's catalog candidate
    /// (explicit `nexus:` alias first, then name matching), jump to NEXUS on that
    /// row and open the read-only versions overlay (probing once when uncached).
    pub fn open_selected_mod_versions(&mut self) {
        let Some(m) = self.selected_mod().cloned() else {
            return;
        };
        let found = self.nexus.catalog.as_ref().and_then(|cat| {
            match_catalog_for_entry(&m, cat).map(|c| (c.mod_id, c.name.clone()))
        });
        let Some((mod_id, mod_name)) = found else {
            if self.nexus.catalog.is_none() {
                self.toast(
                    "no Nexus catalog cached — press r on NEXUS to fetch",
                    ToastKind::Info,
                );
            } else {
                self.toast(format!("no Nexus candidate for {}", m.name), ToastKind::Info);
            }
            return;
        };
        self.tab = Tab::Nexus;
        self.mods.editing_query = false;
        self.nexus.query.clear();
        self.nexus.editing_query = false;
        self.nexus.tier_filter = None;
        self.nexus.category_filter = None;
        self.nexus.adult_filter = AdultFilter::All;
        self.nexus.scope = NexusScope::All;
        self.focus_nexus_mod(mod_id);
        self.nexus.detail_scroll = 0;
        self.open_versions_overlay_for(mod_id, mod_name);
    }

    /// Focus one catalog mod by id in the current (filtered, sorted) NEXUS list.
    fn focus_nexus_mod(&mut self, mod_id: u64) {
        let Some(cat) = &self.nexus.catalog else { return };
        let Some(idx) = cat.mods.iter().position(|m| m.mod_id == mod_id) else {
            return;
        };
        let pos = self
            .nexus_filtered()
            .iter()
            .position(|i| *i == idx)
            .unwrap_or(0);
        self.nexus.selected = pos;
    }

    pub fn open_selected_report(&mut self) {
        let Some(m) = self.selected_mod().cloned() else {
            return;
        };
        let path = self.repo.report_path(&m.id);
        let text = match std::fs::read_to_string(&path) {
            Ok(t) => t,
            Err(_) => {
                self.toast(format!("no admit report for {}", m.id), ToastKind::Warn);
                return;
            }
        };
        let lines: Vec<String> = text.lines().map(|l| l.to_string()).collect();
        self.overlay = Some(Overlay::Report {
            title: format!("admit-{}.report.md", m.id),
            lines,
            scroll: 0,
        });
    }

    pub fn open_nexus_in_browser(&mut self) {
        let Some((m, _)) = self.nexus_selected() else {
            return;
        };
        let url = m.url();
        let _ = Command::new("open").arg(&url).spawn();
        self.toast(format!("opened {url}"), ToastKind::Info);
    }

    pub fn refresh_nexus_request(&mut self) {
        self.begin_confirm(ConfirmAction::RefreshNexus);
    }

    // ------------------------------------------------------------- perf view

    /// Switch tabs. The first visit to PERF in a session kicks off one
    /// automatic `tools/perf_bench.py state` scan: the game rewrites
    /// UserSettings.json and adds benchmark runs on its own, so a state file
    /// left from an earlier session is likely stale.
    pub fn enter_tab(&mut self, tab: Tab) {
        self.tab = tab;
        if tab == Tab::Perf && !self.perf_auto_ran {
            self.perf_auto_ran = true;
            if !self.job_running() {
                self.start_perf_state_job();
            }
        }
    }

    fn start_perf_state_job(&mut self) {
        let args = vec![
            "tools/perf_bench.py".to_string(),
            "state".to_string(),
        ];
        self.start_job("perf state", JobKind::Perf, None, "python3", &args);
    }

    /// PERF `[r]`: rescan the perf state without a confirm.
    pub fn perf_rescan(&mut self) {
        self.start_perf_state_job();
    }

    /// Selected preset in the PERF list, clamped to the available presets.
    pub fn selected_perf_preset(&self) -> Option<&crate::perf::Preset> {
        let n = self.perf.presets.len();
        if n == 0 {
            None
        } else {
            self.perf.presets.get(self.perf_selected.min(n - 1))
        }
    }

    pub fn perf_move(&mut self, delta: isize) {
        let n = self.perf.presets.len();
        if n == 0 {
            self.perf_selected = 0;
            return;
        }
        let cur = self.perf_selected as isize + delta;
        self.perf_selected = cur.clamp(0, n as isize - 1) as usize;
    }

    /// Presets are locked while the game runs, decided live: the tracked
    /// session or the `pgrep` fallback. The state file's `game_running` is a
    /// snapshot from the last scan and would keep presets locked after the
    /// game quit, so it is not consulted (the Python tool re-checks anyway).
    pub fn perf_locked(&mut self) -> bool {
        self.revalidate_game(true)
    }

    /// PERF `[a]`: confirm applying the selected preset.
    pub fn perf_apply_selected(&mut self) {
        if self.perf_locked() {
            self.toast("game running — presets locked", ToastKind::Warn);
            return;
        }
        let Some(p) = self.selected_perf_preset().cloned() else {
            self.toast("no preset selected — press r to scan", ToastKind::Info);
            return;
        };
        self.begin_confirm(ConfirmAction::PerfApply {
            id: p.id,
            label: p.label,
        });
    }

    /// PERF `[b]`: confirm rolling UserSettings.json back to the newest backup.
    pub fn perf_rollback(&mut self) {
        if self.perf_locked() {
            self.toast("game running — presets locked", ToastKind::Warn);
            return;
        }
        self.begin_confirm(ConfirmAction::PerfRollback);
    }

    pub fn nexus_cache_age(&self) -> String {
        match &self.nexus.catalog {
            Some(c) => crate::util::ago(c.loaded_at),
            None => "never".into(),
        }
    }

    pub fn launch_detached(&mut self, label: &str, prog: &str, args: &[String]) {
        let stamp = fmt_log_stamp(now_secs(), tz_offset_secs());
        let opened = open_launch_log(&self.root, &stamp).ok();
        let log_path = opened.as_ref().map(|(path, _)| path.clone());
        let (stdout, stderr) = match opened {
            Some((_, f)) => {
                let f2 = f.try_clone().ok();
                (Stdio::from(f), f2.map(Stdio::from).unwrap_or_else(Stdio::null))
            }
            None => (Stdio::null(), Stdio::null()),
        };
        let child = Command::new(prog)
            .args(args)
            .current_dir(&self.repo.game)
            .stdin(Stdio::null())
            .stdout(stdout)
            .stderr(stderr)
            .spawn();
        match child {
            Ok(c) => {
                let pid = c.id();
                if let Some(path) = &log_path {
                    if let Some(dir) = path.parent() {
                        prune_launch_logs(dir, path);
                    }
                }
                self.game_pid = Some(pid);
                self.game_child = Some(c);
                self.game_started = Some(Instant::now());
                self.game_mode = label.to_string();
                self.last_game_check = Instant::now();
                let shown = log_path
                    .as_ref()
                    .and_then(|p| p.strip_prefix(&self.root).ok())
                    .map(|p| p.display().to_string())
                    .unwrap_or_else(|| format!("out/{}", launch_log_name(&stamp)));
                self.toast(
                    format!("launched {label} (pid {pid}) — log {shown}"),
                    ToastKind::Good,
                );
            }
            Err(e) => {
                if let Some(path) = &log_path {
                    let _ = fs::remove_file(path);
                }
                self.toast(format!("launch failed: {e}"), ToastKind::Bad);
            }
        }
    }

    /// Tick-cadence session check: reaps the spawned child, re-validates the
    /// tracked pid and reports when the game quits so the `● MODDED <s>` pulse
    /// and the launch gate clear without restarting the TUI.
    pub fn poll_game(&mut self) {
        if self.game_pid.is_none() {
            return;
        }
        if self.last_game_check.elapsed() < GAME_POLL_INTERVAL {
            return;
        }
        let mode = self.game_mode.clone();
        let secs = self
            .game_started
            .map(|t| t.elapsed().as_secs())
            .unwrap_or(0);
        if self.revalidate_game(true) {
            return;
        }
        self.reload();
        self.toast(
            format!("{mode} session ended after {secs}s"),
            ToastKind::Info,
        );
    }

    /// Fresh liveness check used by the tick poll and by the launch-click gate.
    /// `force` bypasses the poll throttle. A tracked child is reaped by
    /// `try_wait` so a zombie no longer counts as running; the
    /// `pgrep -x Cyberpunk2077` fallback adopts a still-live game process,
    /// covering launches made outside the TUI.
    pub fn revalidate_game(&mut self, force: bool) -> bool {
        if self.game_pid.is_none() {
            if !force {
                return false;
            }
            if let Some(pid) = self.game_fallback_pid() {
                self.adopt_external_game(pid);
                return true;
            }
            return false;
        }
        if !force && self.last_game_check.elapsed() < GAME_POLL_INTERVAL {
            return true;
        }
        self.last_game_check = Instant::now();
        let pid = self.game_pid.unwrap_or(0);
        if self.tracked_game_alive(pid) {
            return true;
        }
        if let Some(next) = self.game_fallback_pid() {
            if Some(next) != self.game_pid {
                self.game_pid = Some(next);
                self.game_child = None;
            }
            return true;
        }
        self.clear_game_state();
        false
    }

    fn adopt_external_game(&mut self, pid: u32) {
        self.game_pid = Some(pid);
        self.game_child = None;
        self.game_started = Some(Instant::now());
        self.game_mode = "GAME".to_string();
        self.last_game_check = Instant::now();
    }

    fn clear_game_state(&mut self) {
        self.game_pid = None;
        self.game_child = None;
        self.game_started = None;
        self.game_mode.clear();
        // The session that just ended wrote a fresh per-session launch log:
        // rescan so the hero's recent runs reflect it without a TUI restart.
        self.reload();
        // Post-launch hook: snapshot what the session changed and refresh the
        // status cache once the game is gone.
        if let Some(stamp) = self.launch_state_stamp.take() {
            self.post_launch_state(&stamp);
        }
        self.start_run_report();
    }

    fn tracked_game_alive(&mut self, pid: u32) -> bool {
        if let Some(child) = self.game_child.as_mut() {
            match child.try_wait() {
                Ok(Some(_)) => return false,
                Ok(None) => return true,
                Err(_) => {}
            }
        }
        #[cfg(test)]
        {
            if let Some(alive) = self.game_alive_stub {
                return alive;
            }
        }
        pid_alive(pid)
    }

    #[cfg(test)]
    fn game_fallback_pid(&mut self) -> Option<u32> {
        self.game_pgrep_stub.flatten()
    }

    #[cfg(not(test))]
    fn game_fallback_pid(&mut self) -> Option<u32> {
        pgrep_cyberpunk()
    }

    pub fn cache_path(&self) -> PathBuf {
        catalog_path(&self.root)
    }

    pub fn uptime(&self) -> String {
        let s = self.started.elapsed().as_secs();
        if s < 60 {
            format!("{s}s")
        } else {
            format!("{}m", s / 60)
        }
    }
}


/// The launch log basename for one session stamp (`YYYYMMDD-HHMMSS`).
fn launch_log_name(stamp: &str) -> String {
    format!("macwall-launch-{stamp}.log")
}

/// Open a fresh per-session launch log in `<root>/out/`. `create_new` guarantees
/// a previous session's log is never truncated; a `-N` suffix disambiguates two
/// launches inside the same second.
pub fn open_launch_log(root: &Path, stamp: &str) -> std::io::Result<(PathBuf, fs::File)> {
    let dir = root.join("out");
    fs::create_dir_all(&dir)?;
    for n in 0u32.. {
        let name = if n == 0 {
            launch_log_name(stamp)
        } else {
            format!("macwall-launch-{stamp}-{n}.log")
        };
        let path = dir.join(name);
        match OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(file) => return Ok((path, file)),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    }
    unreachable!("launch log suffix space exhausted")
}

/// Keep the newest `LAUNCH_LOG_KEEP` per-session launch logs, never the current.
fn prune_launch_logs(dir: &Path, keep_current: &Path) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut logs: Vec<PathBuf> = entries
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| {
            p.file_name()
                .and_then(|n| n.to_str())
                .map(|n| n.starts_with("macwall-launch-") && n.ends_with(".log"))
                .unwrap_or(false)
        })
        .collect();
    if logs.len() <= LAUNCH_LOG_KEEP {
        return;
    }
    logs.sort();
    let excess = logs.len() - LAUNCH_LOG_KEEP;
    for old in logs.into_iter().take(excess) {
        if old != keep_current {
            let _ = fs::remove_file(old);
        }
    }
}

fn pid_alive(pid: u32) -> bool {
    Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

/// `pgrep -x Cyberpunk2077`: first matching pid, covering launches made outside
/// the TUI or a game process that outlived the spawned launcher.
fn pgrep_cyberpunk() -> Option<u32> {
    let out = Command::new("pgrep")
        .args(["-x", "Cyberpunk2077"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    String::from_utf8_lossy(&out.stdout)
        .lines()
        .find_map(|l| l.trim().parse::<u32>().ok())
}

/// "Loaded for the next boot": an installed mod (a held-upgrade entry with
/// `installed_version` presents as installed — `effective_kind`). MODS
/// `[a] add` is greyed while this is true and `[r] remove` is greyed while false.
pub fn mod_is_loaded(m: &ModEntry) -> bool {
    matches!(m.effective_kind(), StatusKind::Installed)
}

pub fn shell_quote(s: &str) -> String {
    if s.is_empty() {
        return "''".into();
    }
    if s.chars()
        .all(|c| c.is_ascii_alphanumeric() || "-_./=:@,+".contains(c))
    {
        return s.to_string();
    }
    format!("'{}'", s.replace('\'', "'\\''"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn temp_root(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "macwall-app-test-{}-{}-{}",
            tag,
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn launch_log_stamp_is_a_compact_timestamp() {
        assert_eq!(crate::util::fmt_log_stamp(1_700_000_000, 0), "20231114-221320");
        assert_eq!(crate::util::fmt_log_stamp(1_700_000_000, 3600), "20231114-231320");
    }

    #[test]
    fn state_helper_argv_is_built_as_expected() {
        assert_eq!(
            state_status_argv(),
            vec![
                "tools/macwall_state.py".to_string(),
                "status".to_string(),
                "--write-cache".to_string(),
            ]
        );
        let stamp = launch_state_stamp(1_700_000_000);
        assert_eq!(stamp, "20231114-221320", "UTC stamp");
        let (before, after) = launch_state_tags(&stamp);
        assert_eq!(before, "before-launch-20231114-221320");
        assert_eq!(after, "after-launch-20231114-221320");
        assert_eq!(
            state_snapshot_argv("before launch", &before),
            vec![
                "tools/macwall_state.py".to_string(),
                "snapshot".to_string(),
                "-m".to_string(),
                "before launch".to_string(),
                "--tag".to_string(),
                "before-launch-20231114-221320".to_string(),
                "--quiet".to_string(),
            ]
        );
        assert_eq!(
            state_snapshot_argv("after launch", &after)[3],
            "after launch".to_string()
        );
    }


    #[test]
    fn run_report_result_becomes_one_toast() {
        assert_eq!(run_report_argv(), ["tools/run_report.py", "--brief"]);
        let ok = run_report_toast(Some(0), "last run: nothing broken, nothing new\n").unwrap();
        assert_eq!(ok.0, "last run: nothing broken, nothing new");
        assert!(matches!(ok.1, ToastKind::Good));
        let bad = run_report_toast(Some(1), "last run: the game crashed\n").unwrap();
        assert!(matches!(bad.1, ToastKind::Bad));
        assert!(run_report_toast(Some(2), "").is_none(), "no run to report on");
        // A Python traceback also exits 1, but prints no verdict.
        for (code, line) in [(Some(1), ""), (Some(0), ""), (None, "")] {
            let (text, kind) = run_report_toast(code, line).unwrap();
            assert!(text.starts_with("run report failed") && matches!(kind, ToastKind::Warn));
        }
    }

    #[test]
    fn per_session_launch_logs_never_truncate_a_previous_session() {
        let root = temp_root("launch-logs");
        let (first, mut f1) = open_launch_log(&root, "20261219-011500").unwrap();
        assert_eq!(
            first.file_name().unwrap().to_str().unwrap(),
            "macwall-launch-20261219-011500.log"
        );
        writeln!(f1, "first session evidence").unwrap();
        f1.flush().unwrap();

        // same-second relaunch gets a distinct file, never truncating the first
        let (second, mut f2) = open_launch_log(&root, "20261219-011500").unwrap();
        assert_ne!(first, second);
        writeln!(f2, "second session evidence").unwrap();
        f2.flush().unwrap();

        let (third, mut f3) = open_launch_log(&root, "20261220-120000").unwrap();
        assert_eq!(
            third.file_name().unwrap().to_str().unwrap(),
            "macwall-launch-20261220-120000.log"
        );
        writeln!(f3, "third session evidence").unwrap();
        f3.flush().unwrap();

        assert_eq!(fs::read_to_string(&first).unwrap(), "first session evidence\n");
        assert_eq!(fs::read_to_string(&second).unwrap(), "second session evidence\n");
        assert_eq!(fs::read_to_string(&third).unwrap(), "third session evidence\n");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn launch_log_prune_keeps_the_newest_twenty() {
        let root = temp_root("launch-prune");
        let dir = root.join("out");
        fs::create_dir_all(&dir).unwrap();
        let mut last = PathBuf::new();
        for i in 0..24u32 {
            let stamp = format!("20261219-01{:02}00", i);
            let (path, _f) = open_launch_log(&root, &stamp).unwrap();
            last = path;
        }
        prune_launch_logs(&dir, &last);
        let kept = fs::read_dir(&dir).unwrap().count();
        assert_eq!(kept, LAUNCH_LOG_KEEP, "prune should keep the newest 20 logs");
        assert!(last.exists(), "current log must survive pruning");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn adult_filter_cycles_labels_and_matches_content() {
        assert_eq!(AdultFilter::All.label(), "all");
        assert_eq!(AdultFilter::All.short_label(), "all");
        assert_eq!(AdultFilter::Hide18Plus.label(), "hide 18+");
        assert_eq!(AdultFilter::Hide18Plus.short_label(), "hide");
        assert_eq!(AdultFilter::Only18Plus.label(), "18+ only");
        assert_eq!(AdultFilter::Only18Plus.short_label(), "only");

        assert_eq!(AdultFilter::All.next(), AdultFilter::Hide18Plus);
        assert_eq!(AdultFilter::Hide18Plus.next(), AdultFilter::Only18Plus);
        assert_eq!(AdultFilter::Only18Plus.next(), AdultFilter::All);

        assert!(AdultFilter::All.allows(true));
        assert!(AdultFilter::All.allows(false));
        assert!(!AdultFilter::Hide18Plus.allows(true));
        assert!(AdultFilter::Hide18Plus.allows(false));
        assert!(AdultFilter::Only18Plus.allows(true));
        assert!(!AdultFilter::Only18Plus.allows(false));
    }

    #[test]
    fn nexus_scope_cycles_its_labels() {
        assert_eq!(NexusScope::All.label(), "all");
        assert_eq!(NexusScope::Frameworks.label(), "frameworks");
        assert_eq!(NexusScope::MyMods.label(), "my mods");
        assert_eq!(NexusScope::Others.label(), "other mods");
        assert_eq!(NexusScope::All.next(), NexusScope::Frameworks);
        assert_eq!(NexusScope::Frameworks.next(), NexusScope::MyMods);
        assert_eq!(NexusScope::MyMods.next(), NexusScope::Others);
        assert_eq!(NexusScope::Others.next(), NexusScope::All);
    }

    #[test]
    fn nexus_sections_keep_declared_order_and_labels() {
        assert_eq!(NexusSection::order(), [
            NexusSection::Frameworks,
            NexusSection::MyMods,
            NexusSection::Others
        ]);
        assert_eq!(NexusSection::Frameworks.label(), "ported frameworks");
        assert_eq!(NexusSection::MyMods.label(), "my mods");
        assert_eq!(NexusSection::Others.label(), "other mods");
    }
}
