#![allow(dead_code)]

mod app;
mod jobs;
mod model;
mod nexus;
mod perf;
mod theme;
mod ui;
mod util;

use std::cell::RefCell;
use std::io::{self, IsTerminal, Write};
use ratatui::layout::Rect;
use std::path::PathBuf;
use std::time::Duration;

use crossterm::cursor::{Hide, Show};
use crossterm::event::{
    self, DisableMouseCapture, EnableMouseCapture, Event, KeyCode, KeyEvent, KeyEventKind,
    KeyModifiers, MouseButton, MouseEventKind,
};
use crossterm::execute;
use crossterm::terminal::{
    disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen,
};
use ratatui::backend::{CrosstermBackend, TestBackend};
use ratatui::style::{Color, Modifier};
use ratatui::Terminal;

use app::{
    AdultFilter, App, ConfirmAction, HitAction, NexusScope, Overlay, ScrollDrag, Tab, ToastKind,
};
use jobs::JobKind;

const HELP: &str = "\
MACWALL-TUI — terminal console for the Cyberpunk 2077 Epic 2.5 macOS toolkit

USAGE:
    macwall-tui [OPTIONS]

OPTIONS:
    --repo <DIR>      repo root (default: walk up from cwd looking for mods.yaml)
    --game <DIR>      game install (default: $CP2077_GAME or the Epic install)
    --tab <name>      start on hero | overview | mods | nexus | perf (default: hero)
    --dump            render one frame to stdout and exit (no TTY needed)
    --width <N>       dump width  (default 120)
    --height <N>      dump height (default 40)
    --ansi            with --dump, emit 24-bit ANSI colours
    --explain         print the Nexus tier classification for every cached mod
    -V, --version     print version
    -h, --help        print this help
";

fn tab_from_arg(t: &str) -> Tab {
    match t.to_lowercase().as_str() {
        "hero" | "0" => Tab::Hero,
        "overview" | "1" => Tab::Overview,
        "mods" | "2" => Tab::Mods,
        "nexus" | "3" => Tab::Nexus,
        "perf" | "4" => Tab::Perf,
        _ => Tab::Hero,
    }
}

struct TerminalGuard;

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        let _ = disable_raw_mode();
        let _ = execute!(io::stdout(), DisableMouseCapture, LeaveAlternateScreen, Show);
    }
}

fn main() {
    let mut repo_arg: Option<PathBuf> = None;
    let mut game_arg: Option<PathBuf> = None;
    let mut tab_arg: Option<String> = None;
    let mut dump = false;
    let mut explain = false;
    let mut ansi = false;
    let mut width: u16 = 120;
    let mut height: u16 = 40;

    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "-h" | "--help" => {
                print!("{HELP}");
                return;
            }
            "-V" | "--version" => {
                println!("macwall-tui {}", env!("CARGO_PKG_VERSION"));
                return;
            }
            "--repo" => repo_arg = args.next().map(PathBuf::from),
            "--game" => game_arg = args.next().map(PathBuf::from),
            "--tab" => tab_arg = args.next(),
            "--dump" => dump = true,
            "--explain" => explain = true,
            "--ansi" => ansi = true,
            "--width" => {
                width = args.next().and_then(|v| v.parse().ok()).unwrap_or(120);
            }
            "--height" => {
                height = args.next().and_then(|v| v.parse().ok()).unwrap_or(40);
            }
            other => {
                eprintln!("macwall-tui: unknown argument {other}\n");
                eprint!("{HELP}");
                std::process::exit(2);
            }
        }
    }

    let root = match model::find_root(repo_arg) {
        Some(r) => r,
        None => {
            eprintln!("macwall-tui: could not find the toolkit repo (mods.yaml + data/epic25_db.json)");
            eprintln!("run from the repo root or pass --repo <dir>");
            std::process::exit(1);
        }
    };

    let interactive = !explain && !dump;
    if interactive && !io::stdout().is_terminal() {
        eprintln!("macwall-tui: needs an interactive terminal (or use --dump)");
        std::process::exit(1);
    }
    let mut app = if interactive {
        App::new_lazy(root, game_arg)
    } else {
        App::new(root, game_arg)
    };
    if let Some(t) = tab_arg {
        app.tab = tab_from_arg(&t);
    }

    if explain {
        explain_catalog(&app);
        return;
    }
    if dump {
        dump_frame(&mut app, width, height, ansi);
        return;
    }

    if let Err(err) = run(app) {
        eprintln!("macwall-tui: {err}");
        std::process::exit(1);
    }
}

fn run(mut app: App) -> io::Result<()> {
    enable_raw_mode()?;
    execute!(io::stdout(), EnterAlternateScreen, Hide, EnableMouseCapture)?;
    let _guard = TerminalGuard;
    let backend = CrosstermBackend::new(io::stdout());
    let mut terminal = Terminal::new(backend)?;
    terminal.clear()?;
    loop {
        app.tick = app.tick.wrapping_add(1);
        app.poll_job();
        app.poll_nexus_load();
        app.poll_state_refresh();
        app.poll_run_report();
        app.poll_game();
        terminal.draw(|f| ui::draw(f, &app))?;
        if event::poll(Duration::from_millis(100))? {
            match event::read()? {
                Event::Key(key) if key.kind == KeyEventKind::Press => {
                    handle_key(&mut app, key);
                }
                Event::Mouse(me) => match me.kind {
                    MouseEventKind::Moved => {
                        app.mouse = Some((me.column, me.row));
                    }
                    MouseEventKind::Down(MouseButton::Left) => {
                        app.mouse = Some((me.column, me.row));
                        // a scrollbar grab takes priority over row hits
                        if let Some(bar) = app.scrollbar_at(me.column, me.row) {
                            app.scroll_drag = Some(ScrollDrag { info: bar });
                            app.scroll_follow(me.row);
                        } else {
                            dispatch_click(&mut app, me.column, me.row);
                        }
                    }
                    MouseEventKind::Drag(MouseButton::Left) => {
                        app.mouse = Some((me.column, me.row));
                        if app.scroll_drag.is_some() {
                            app.scroll_follow(me.row);
                        }
                    }
                    MouseEventKind::Up(MouseButton::Left) => {
                        app.scroll_drag = None;
                    }
                    MouseEventKind::ScrollUp => scroll_pane(&mut app, me.column, me.row, -3),
                    MouseEventKind::ScrollDown => scroll_pane(&mut app, me.column, me.row, 3),
                    _ => {}
                },
                _ => {}
            }
        }
        if app.quit {
            break;
        }
    }
    terminal.show_cursor()?;
    Ok(())
}

// ------------------------------------------------------------------- input

fn handle_key(app: &mut App, key: KeyEvent) {
    let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
    let code = key.code;

    // 1. confirmation modal
    if app.confirm.is_some() {
        match code {
            KeyCode::Char('y') | KeyCode::Char('Y') | KeyCode::Enter => {
                app.confirm_selected();
            }
            KeyCode::Char('n') | KeyCode::Char('N') | KeyCode::Esc => {
                app.confirm = None;
            }
            _ => {}
        }
        return;
    }

    // 2. text editing: search fields
    if app.mods.editing_query {
        match code {
            KeyCode::Esc | KeyCode::Enter => app.mods.editing_query = false,
            KeyCode::Backspace => {
                app.mods.query.pop();
                app.mods.selected = 0;
            }
            KeyCode::Char(c) if !ctrl => {
                app.mods.query.push(c);
                app.mods.selected = 0;
            }
            _ => {}
        }
        return;
    }
    if app.nexus.editing_query {
        match code {
            KeyCode::Esc | KeyCode::Enter => app.nexus.editing_query = false,
            KeyCode::Backspace => {
                app.nexus.query.pop();
                app.nexus.selected = 0;
            }
            KeyCode::Char(c) if !ctrl => {
                app.nexus.query.push(c);
                app.nexus.selected = 0;
            }
            _ => {}
        }
        return;
    }

    // 3. text editing: launch args on the hero strip
    if app.launch.editing {
        match code {
            KeyCode::Esc | KeyCode::Enter => app.launch.editing = false,
            KeyCode::Backspace => {
                app.launch.args.pop();
            }
            KeyCode::Char(c) if !ctrl => {
                app.launch.args.push(c);
            }
            _ => {}
        }
        return;
    }

    // 4. overlays
    if app.overlay.is_some() {
        let mut close = false;
        match app.overlay {
            Some(Overlay::Help { .. }) => match code {
                KeyCode::Esc | KeyCode::Char('?') | KeyCode::Char('q') => close = true,
                KeyCode::Up | KeyCode::Char('k') => {
                    if let Some(Overlay::Help { scroll }) = app.overlay.as_mut() {
                        *scroll = scroll.saturating_sub(1);
                    }
                }
                KeyCode::Down | KeyCode::Char('j') => {
                    if let Some(Overlay::Help { scroll }) = app.overlay.as_mut() {
                        *scroll += 1;
                    }
                }
                _ => {}
            },
            Some(Overlay::Console) => match code {
                KeyCode::Esc | KeyCode::Char('q') | KeyCode::Char('c') => close = true,
                KeyCode::Up | KeyCode::Char('k') => {
                    if let Some(job) = app.job.as_mut() {
                        job.scroll = job.scroll.saturating_sub(1);
                    }
                }
                KeyCode::Down | KeyCode::Char('j') => {
                    if let Some(job) = app.job.as_mut() {
                        job.scroll = job.scroll.saturating_add(1);
                    }
                }
                KeyCode::PageUp => {
                    if let Some(job) = app.job.as_mut() {
                        job.scroll = job.scroll.saturating_sub(12);
                    }
                }
                KeyCode::PageDown => {
                    if let Some(job) = app.job.as_mut() {
                        job.scroll = job.scroll.saturating_add(12);
                    }
                }
                KeyCode::Home => {
                    if let Some(job) = app.job.as_mut() {
                        job.scroll = 0;
                    }
                }
                _ => {}
            },
            Some(Overlay::Versions { .. }) => match code {
                KeyCode::Esc | KeyCode::Char('q') | KeyCode::Enter => close = true,
                KeyCode::Up | KeyCode::Char('k') => app.versions_move(-1),
                KeyCode::Down | KeyCode::Char('j') => app.versions_move(1),
                KeyCode::PageUp => app.versions_move(-8),
                KeyCode::PageDown => app.versions_move(8),
                KeyCode::Home => app.versions_move(-1000),
                KeyCode::End => app.versions_move(1000),
                _ => {}
            },
            Some(Overlay::Categories { selected }) => match code {
                KeyCode::Esc | KeyCode::Char('q') => close = true,
                KeyCode::Up | KeyCode::Char('k') => app.categories_move(-1),
                KeyCode::Down | KeyCode::Char('j') => app.categories_move(1),
                KeyCode::PageUp => app.categories_move(-8),
                KeyCode::PageDown => app.categories_move(8),
                KeyCode::Home => app.categories_move(-1000),
                KeyCode::End => app.categories_move(1000),
                KeyCode::Enter => app.categories_confirm(selected),
                _ => {}
            },
            Some(Overlay::Report { .. }) => match code {
                KeyCode::Esc | KeyCode::Char('q') | KeyCode::Char('r') => close = true,
                KeyCode::Up | KeyCode::Char('k') => {
                    if let Some(Overlay::Report { scroll, .. }) = app.overlay.as_mut() {
                        *scroll = scroll.saturating_sub(1);
                    }
                }
                KeyCode::Down | KeyCode::Char('j') => {
                    if let Some(Overlay::Report { scroll, .. }) = app.overlay.as_mut() {
                        *scroll += 1;
                    }
                }
                KeyCode::PageUp => {
                    if let Some(Overlay::Report { scroll, .. }) = app.overlay.as_mut() {
                        *scroll = scroll.saturating_sub(12);
                    }
                }
                KeyCode::PageDown => {
                    if let Some(Overlay::Report { scroll, .. }) = app.overlay.as_mut() {
                        *scroll += 12;
                    }
                }
                _ => {}
            },
            None => {}
        }
        if close {
            app.overlay = None;
        }
        return;
    }

    // 5. global keys
    if ctrl && matches!(code, KeyCode::Char('r') | KeyCode::Char('R')) {
        if app.tab == Tab::Nexus {
            app.refresh_nexus_request();
        }
        return;
    }
    match code {
        KeyCode::Char('q') => {
            app.quit = true;
            return;
        }
        KeyCode::Char('?') => {
            app.overlay = Some(Overlay::Help { scroll: 0 });
            return;
        }
        KeyCode::Char('1') => {
            app.enter_tab(Tab::Overview);
            return;
        }
        KeyCode::Char('2') => {
            app.enter_tab(Tab::Mods);
            return;
        }
        KeyCode::Char('3') => {
            app.enter_tab(Tab::Nexus);
            return;
        }
        KeyCode::Char('4') => {
            app.enter_tab(Tab::Perf);
            return;
        }
        KeyCode::Tab => {
            if app.tab == Tab::Hero {
                app.enter_tab(Tab::Overview);
            } else {
                let n = Tab::all().len();
                let i = (app.tab.index() + 1) % n;
                app.enter_tab(Tab::all()[i]);
            }
            return;
        }
        KeyCode::BackTab => {
            if app.tab == Tab::Hero {
                let last = Tab::all().len() - 1;
                app.enter_tab(Tab::all()[last]);
            } else {
                let n = Tab::all().len();
                let i = (app.tab.index() + n - 1) % n;
                app.enter_tab(Tab::all()[i]);
            }
            return;
        }
        KeyCode::Char('c') => {
            if app.job.is_some() {
                app.overlay = Some(Overlay::Console);
            } else {
                app.toast("no job has run yet", ToastKind::Info);
            }
            return;
        }
        KeyCode::Esc => {
            if app.tab == Tab::Hero {
                app.quit = true;
            } else if app.tab == Tab::Mods && !app.mods.query.is_empty() {
                app.mods.query.clear();
                app.mods.selected = 0;
            } else if app.tab == Tab::Nexus && !app.nexus.query.is_empty() {
                app.nexus.query.clear();
                app.nexus.selected = 0;
            } else if app.tab == Tab::Nexus
                && (app.nexus.tier_filter.is_some()
                    || app.nexus.category_filter.is_some()
                    || app.nexus.adult_filter != AdultFilter::All
                    || app.nexus.scope != NexusScope::All)
            {
                app.clear_nexus_filters();
            } else {
                app.tab = Tab::Hero;
            }
            return;
        }
        KeyCode::Backspace => {
            if app.tab != Tab::Hero {
                app.tab = Tab::Hero;
            }
            return;
        }
        _ => {}
    }

    match app.tab {
        Tab::Hero => match code {
            KeyCode::Left | KeyCode::Char('h') | KeyCode::Up | KeyCode::Char('k') => {
                app.hero_focus = (app.hero_focus + 3) % 4;
            }
            KeyCode::Right | KeyCode::Char('l') | KeyCode::Down | KeyCode::Char('j') => {
                app.hero_focus = (app.hero_focus + 1) % 4;
            }
            KeyCode::Enter => {
                app.enter_tab(Tab::all()[app.hero_focus.min(3)]);
            }
            KeyCode::Char('m') => app.begin_confirm(ConfirmAction::LaunchModded),
            KeyCode::Char('n') => app.begin_confirm(ConfirmAction::LaunchVanilla),
            KeyCode::Char('e') => app.launch.editing = true,
            _ => {}
        },
        Tab::Overview => match code {
            KeyCode::Char('m') => app.begin_confirm(ConfirmAction::LaunchModded),
            KeyCode::Char('n') => app.begin_confirm(ConfirmAction::LaunchVanilla),
            KeyCode::Char('p') => app.begin_confirm(ConfirmAction::Preflight),
            KeyCode::Char('v') => app.begin_confirm(ConfirmAction::Verify),
            KeyCode::Char('r') => {
                app.reload();
                app.refresh_state_status();
                app.toast("state reloaded from disk", ToastKind::Info);
            }
            _ => {}
        },
        Tab::Mods => match code {
            KeyCode::Up | KeyCode::Char('k') => app.mods_move(-1),
            KeyCode::Down | KeyCode::Char('j') => app.mods_move(1),
            KeyCode::PageUp => {
                app.mods.detail_scroll = app.mods.detail_scroll.saturating_sub(10);
            }
            KeyCode::PageDown => {
                app.mods.detail_scroll = app.mods.detail_scroll.saturating_add(10);
            }
            KeyCode::Char('[') => {
                app.mods.detail_scroll = app.mods.detail_scroll.saturating_sub(4);
            }
            KeyCode::Char(']') => {
                app.mods.detail_scroll = app.mods.detail_scroll.saturating_add(4);
            }
            KeyCode::Char('/') => {
                app.mods.editing_query = true;
                app.mods.query.clear();
            }
            KeyCode::Char('f') => app.cycle_status_filter(),
            KeyCode::Char('a') => app.admit_selected_mod(),
            KeyCode::Char('r') => app.remove_selected_mod(),
            KeyCode::Char('v') => app.open_selected_mod_versions(),
            KeyCode::Char('x') => app.open_selected_mod_on_nexus(),
            _ => {}
        },
        Tab::Nexus => match code {
            KeyCode::Up | KeyCode::Char('k') => app.nexus_move(-1),
            KeyCode::Down | KeyCode::Char('j') => app.nexus_move(1),
            KeyCode::Char('x') => app.jump_to_counterpart_mod(),
            KeyCode::PageUp => {
                app.nexus.detail_scroll = app.nexus.detail_scroll.saturating_sub(10);
            }
            KeyCode::PageDown => {
                app.nexus.detail_scroll = app.nexus.detail_scroll.saturating_add(10);
            }
            KeyCode::Char('[') => {
                app.nexus.detail_scroll = app.nexus.detail_scroll.saturating_sub(4);
            }
            KeyCode::Char(']') => {
                app.nexus.detail_scroll = app.nexus.detail_scroll.saturating_add(4);
            }
            KeyCode::Char('/') => {
                app.nexus.editing_query = true;
                app.nexus.query.clear();
            }
            KeyCode::Char('f') => app.cycle_tier_filter(),
            KeyCode::Char('s') => {
                app.nexus.sort = app.nexus.sort.next();
                app.nexus.selected = 0;
            }
            KeyCode::Char('r') => app.refresh_nexus_request(),
            KeyCode::Char('R') => app.reprobe_nexus_files(),
            KeyCode::Char('a') => app.cycle_adult_filter(),
            KeyCode::Char('g') => app.open_categories_overlay(),
            KeyCode::Char('m') => app.cycle_nexus_scope(),
            KeyCode::Enter => app.open_nexus_versions(),
            KeyCode::Char('o') => app.open_nexus_in_browser(),
            KeyCode::Char('v') => app.open_nexus_versions(),
            _ => {}
        },
        Tab::Perf => match code {
            KeyCode::Up | KeyCode::Char('k') => app.perf_move(-1),
            KeyCode::Down | KeyCode::Char('j') => app.perf_move(1),
            KeyCode::Char('a') => app.perf_apply_selected(),
            KeyCode::Char('b') => app.perf_rollback(),
            KeyCode::Char('r') => app.perf_rescan(),
            _ => {}
        },
    }
    let _ = JobKind::Other;
}

// --------------------------------------------------------------- mouse input

fn hit_to_key(action: HitAction) -> Option<KeyEvent> {
    let (code, mods) = match action {
        HitAction::Key(c) => (KeyCode::Char(c), KeyModifiers::NONE),
        HitAction::Ctrl(c) => (KeyCode::Char(c), KeyModifiers::CONTROL),
        HitAction::Enter => (KeyCode::Enter, KeyModifiers::NONE),
        HitAction::Esc => (KeyCode::Esc, KeyModifiers::NONE),
        HitAction::Up => (KeyCode::Up, KeyModifiers::NONE),
        HitAction::Down => (KeyCode::Down, KeyModifiers::NONE),
        HitAction::Left => (KeyCode::Left, KeyModifiers::NONE),
        HitAction::Right => (KeyCode::Right, KeyModifiers::NONE),
        HitAction::PageUp => (KeyCode::PageUp, KeyModifiers::NONE),
        HitAction::PageDown => (KeyCode::PageDown, KeyModifiers::NONE),
        HitAction::Home => (KeyCode::Home, KeyModifiers::NONE),
        HitAction::End => (KeyCode::End, KeyModifiers::NONE),
        HitAction::TabKey => (KeyCode::Tab, KeyModifiers::NONE),
        HitAction::BackTab => (KeyCode::BackTab, KeyModifiers::SHIFT),
        _ => return None,
    };
    Some(KeyEvent::new(code, mods))
}

fn dispatch_action(app: &mut App, action: HitAction) {
    match action {
        HitAction::Tab(t) => app.enter_tab(t),
        HitAction::LaunchModded => app.begin_confirm(ConfirmAction::LaunchModded),
        HitAction::LaunchVanilla => app.begin_confirm(ConfirmAction::LaunchVanilla),
        HitAction::EditArgs => app.launch.editing = !app.launch.editing,
        HitAction::SelectMod(i) => {
            app.mods.selected = i;
            app.mods.detail_scroll = 0;
        }
        HitAction::SelectNexus(i) => {
            app.nexus.selected = i;
            app.nexus.detail_scroll = 0;
        }
        HitAction::SelectPerf(i) => app.perf_selected = i,
        HitAction::StatusFilter(s) => {
            app.mods.status_filter = s;
            app.mods.selected = 0;
            app.mods.detail_scroll = 0;
        }
        HitAction::TierFilter(t) => {
            app.nexus.tier_filter = t;
            app.nexus.selected = 0;
            app.nexus.detail_scroll = 0;
        }
        HitAction::JumpMod(i) => app.jump_to_mod(i),
        HitAction::OpenReport => app.open_selected_report(),
        HitAction::VersionRow(i) => {
            if let Some(Overlay::Versions { selected, .. }) = app.overlay.as_mut() {
                *selected = i;
            }
        }
        HitAction::CategoryPick(i) => app.categories_confirm(i),
        other => {
            if let Some(key) = hit_to_key(other) {
                handle_key(app, key);
            }
        }
    }
}

fn dispatch_click(app: &mut App, x: u16, y: u16) {
    let Some(action) = app.hit_at(x, y) else { return };
    if app.confirm.is_some() || app.overlay.is_some() {
        dispatch_action(app, action);
        return;
    }
    app.mods.editing_query = false;
    app.nexus.editing_query = false;
    if action != HitAction::EditArgs {
        app.launch.editing = false;
    }
    dispatch_action(app, action);
}

/// Wheel routing: over the left list card → move the list selection (the
/// viewport follows it); over the detail pane (or elsewhere) → scroll the
/// detail. Hero keeps its focus-cycling behaviour.
fn scroll_pane(app: &mut App, x: u16, y: u16, delta: i32) {
    if app.overlay.is_some() || app.confirm.is_some() {
        return;
    }
    let over_list = |rect: &RefCell<Option<Rect>>| {
        rect.borrow()
            .map(|r| x >= r.x && x < r.x + r.width && y >= r.y && y < r.y + r.height)
            .unwrap_or(false)
    };
    match app.tab {
        Tab::Mods if over_list(&app.mods.list_rect) => {
            app.mods_move(delta.signum() as isize);
        }
        Tab::Nexus if over_list(&app.nexus.list_rect) => {
            app.nexus_move(delta.signum() as isize);
        }
        _ => scroll_detail(app, delta),
    }
}

fn scroll_detail(app: &mut App, delta: i32) {
    if app.overlay.is_some() || app.confirm.is_some() {
        return;
    }
    match app.tab {
        Tab::Mods => {
            app.mods.detail_scroll = (app.mods.detail_scroll as i32 + delta).max(0) as usize;
        }
        Tab::Nexus => {
            app.nexus.detail_scroll = (app.nexus.detail_scroll as i32 + delta).max(0) as usize;
        }
        Tab::Hero => {
            let n = 4i32;
            app.hero_focus = (app.hero_focus as i32 + delta.signum()).rem_euclid(n) as usize;
        }
        Tab::Overview | Tab::Perf => {}
    }
}

fn explain_catalog(app: &App) {
    let Some(cat) = &app.nexus.catalog else {
        eprintln!("no catalog cached — run: python3 tools/nexus_index.py --refresh --limit 500");
        return;
    };
    let counts = app.tier_counts();
    let census: Vec<String> = nexus::Tier::all()
        .iter()
        .map(|t| format!("{} {}", t.label(), counts[t.index()]))
        .collect();
    println!("census: {}", census.join(" · "));
    let mut mods: Vec<&nexus::NexusMod> = cat.mods.iter().collect();
    mods.sort_by(|a, b| b.endorsements.unwrap_or(0).cmp(&a.endorsements.unwrap_or(0)));
    for m in mods {
        let Some(c) = app.nexus.classifications.get(&m.mod_id) else {
            continue;
        };
        let reason = c.reasons.first().cloned().unwrap_or_default();
        let manifest = c
            .manifest_status
            .map(|s| format!(" [manifest:{}]", s.label()))
            .unwrap_or_default();
        println!(
            "{:<14} {:>6}  {}{}  :: {}",
            c.tier.label(),
            m.mod_id,
            util::fit(&m.name, 44),
            manifest,
            reason
        );
    }
}

// -------------------------------------------------------------------- dump

fn color_to_ansi(c: Color, bold: bool, bg: bool) -> String {
    let (r, g, bl) = theme::rgb(c);
    let bd = if bold { 1 } else { 0 };
    if bg {
        format!("\x1b[48;2;{r};{g};{bl}m")
    } else {
        format!("\x1b[{bd};38;2;{r};{g};{bl}m")
    }
}

fn dump_frame(app: &mut App, w: u16, h: u16, ansi: bool) {
    let backend = TestBackend::new(w, h);
    let mut terminal = Terminal::new(backend).expect("terminal");
    terminal
        .draw(|f| ui::draw(f, app))
        .expect("draw frame");
    let buffer = terminal.backend().buffer().clone();
    let mut out = String::new();
    for y in 0..h {
        let mut line = String::new();
        let mut last_fg: Option<(Color, bool)> = None;
        let mut last_bg: Option<Color> = None;
        for x in 0..w {
            let cell = &buffer[(x, y)];
            if ansi {
                let bold = cell.modifier.contains(Modifier::BOLD);
                if last_fg != Some((cell.fg, bold)) {
                    line.push_str(&color_to_ansi(cell.fg, bold, false));
                    last_fg = Some((cell.fg, bold));
                }
                if last_bg != Some(cell.bg) {
                    line.push_str(&color_to_ansi(cell.bg, false, true));
                    last_bg = Some(cell.bg);
                }
            }
            line.push_str(cell.symbol());
        }
        if ansi {
            line.push_str("\x1b[0m");
        } else {
            while line.ends_with(' ') {
                line.pop();
            }
        }
        out.push_str(&line);
        out.push('\n');
    }
    let mut stdout = io::stdout();
    let _ = stdout.write_all(out.as_bytes());
}

#[cfg(test)]
mod tests {
    use super::*;
    use app::HitAction;
    use ratatui::backend::TestBackend;
    use ratatui::Terminal;

    fn app_for_repo() -> App {
        let root = std::env::current_dir().unwrap().parent().unwrap().to_path_buf();
        App::new(root, None)
    }

    fn render(app: &App, w: u16, h: u16) {
        let mut terminal = Terminal::new(TestBackend::new(w, h)).unwrap();
        terminal.draw(|f| ui::draw(f, app)).unwrap();
    }

    fn render_text(app: &App, w: u16, h: u16) -> String {
        let backend = TestBackend::new(w, h);
        let mut terminal = Terminal::new(backend).unwrap();
        terminal.draw(|f| ui::draw(f, app)).unwrap();
        let buf = terminal.backend().buffer();
        (0..h)
            .map(|y| {
                (0..w)
                    .map(|x| buf[(x, y)].symbol())
                    .collect::<String>()
            })
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn hit_center(app: &App, pred: impl Fn(HitAction) -> bool) -> Option<(u16, u16)> {
        let hits = app.hits.borrow();
        hits.iter()
            .find(|h| pred(h.action))
            .map(|h| (h.rect.x + h.rect.width / 2, h.rect.y))
    }

    fn fixture_mod(id: u64, name: &str, version: &str) -> nexus::NexusMod {
        nexus::NexusMod {
            mod_id: id,
            name: name.into(),
            version: Some(version.into()),
            author: Some("tester".into()),
            description: Some("A mod.".into()),
            updated_at: Some("2026-12-18T10:00:00Z".into()),
            ..Default::default()
        }
    }

    fn manifest_entry(name: &str, version: &str, kind: model::StatusKind) -> model::ModEntry {
        model::ModEntry {
            id: name.to_lowercase().replace(' ', "_"),
            name: name.into(),
            version: version.into(),
            status: "installed".into(),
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

    fn fixture_files(mod_id: u64) -> nexus::ModFiles {
        nexus::ModFiles {
            mod_id,
            fetched_at: Some("2026-12-18T15:00:00Z".into()),
            files: vec![
                nexus::ModFile {
                    name: Some("Equipment-EX 1.3.3".into()),
                    version: Some("1.3.3".into()),
                    category: Some("MAIN".into()),
                    size_in_bytes: Some(2_621_440),
                    uploaded_time: Some("2026-11-25T20:14:07Z".into()),
                    ..Default::default()
                },
                nexus::ModFile {
                    name: Some("Equipment-EX 1.3.1".into()),
                    version: Some("1.3.1".into()),
                    category: Some("MAIN".into()),
                    size_in_bytes: Some(2_560_000),
                    uploaded_time: Some("2026-08-01T10:00:00Z".into()),
                    ..Default::default()
                },
                nexus::ModFile {
                    name: Some("Equipment-EX 1.2.9".into()),
                    version: Some("1.2.9".into()),
                    category: Some("OPTIONAL".into()),
                    size_in_bytes: Some(1_843_200),
                    uploaded_time: Some("2025-03-12T08:30:00Z".into()),
                    ..Default::default()
                },
            ],
        }
    }

    fn inject_nexus_fixture(
        app: &mut App,
        mods: Vec<nexus::NexusMod>,
        manifest: Vec<model::ModEntry>,
        files: Option<nexus::ModFiles>,
    ) {
        app.tab = Tab::Nexus;
        app.repo.mods = manifest;
        let mut cache = nexus::FilesCache::default();
        if let Some(f) = files {
            cache.by_mod.insert(f.mod_id, f);
        }
        app.nexus.files = cache;
        app.nexus.catalog = Some(nexus::Catalog {
            path: PathBuf::from("fixture"),
            source_name: "fixture".into(),
            mods,
            loaded_at: 0,
            state: None,
            parse_errors: 0,
        });
        app.nexus.classifications.clear();
        let cat = app.nexus.catalog.as_ref().unwrap();
        let mut map = std::collections::HashMap::new();
        for m in &cat.mods {
            let c = nexus::classify(m, &app.repo.frameworks, &app.repo.mods, &app.nexus.files);
            map.insert(m.mod_id, c);
        }
        app.nexus.classifications = map;
        app.nexus.query.clear();
        app.nexus.tier_filter = None;
        app.nexus.category_filter = None;
        app.nexus.adult_filter = AdultFilter::All;
        app.nexus.scope = NexusScope::All;
        app.nexus.selected = 0;
    }

    fn app_with_nexus_fixture(
        mods: Vec<nexus::NexusMod>,
        manifest: Vec<model::ModEntry>,
        files: Option<nexus::ModFiles>,
    ) -> App {
        let mut app = app_for_repo();
        inject_nexus_fixture(&mut app, mods, manifest, files);
        app
    }

    fn temp_root(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "macwall-test-{}-{}-{}",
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

    fn wait_job(app: &mut App) {
        for _ in 0..300 {
            app.poll_job();
            if !app.job_running() {
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        panic!("job did not finish in time");
    }

    fn key(code: KeyCode) -> KeyEvent {
        KeyEvent::new(code, KeyModifiers::NONE)
    }

    #[test]
    fn mods_x_cross_links_into_nexus_search() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(4210, "Always First Equip", "2.2.3")],
            vec![manifest_entry(
                "Always First Equip",
                "2.2.3",
                model::StatusKind::Installed,
            )],
            None,
        );
        app.tab = Tab::Mods;
        app.mods.selected = 0;
        handle_key(&mut app, key(KeyCode::Char('x')));
        assert_eq!(app.tab, Tab::Nexus);
        assert_eq!(app.nexus.query, "alwaysfirstequip");
        assert_eq!(app.nexus.tier_filter, None);
        assert_eq!(app.nexus_filtered(), vec![0usize]);

        // click path registers the same action
        app.tab = Tab::Mods;
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::Key('x')).expect("mods x hit");
        app.nexus.query.clear();
        dispatch_click(&mut app, x, y);
        assert_eq!(app.tab, Tab::Nexus);
        assert_eq!(app.nexus.query, "alwaysfirstequip");
    }

    #[test]
    fn nexus_x_opens_counterpart_in_mods() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(1234, "Dark Future", "2.0.0")],
            vec![
                manifest_entry("Other Mod", "1.0.0", model::StatusKind::Installed),
                manifest_entry("Dark Future", "1.7.0", model::StatusKind::Installed),
            ],
            None,
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        handle_key(&mut app, key(KeyCode::Char('x')));
        assert_eq!(app.tab, Tab::Mods);
        assert_eq!(
            app.selected_mod().map(|m| m.name.as_str()),
            Some("Dark Future")
        );
        assert!(app.mods.query.is_empty());
        assert_eq!(app.mods.status_filter, None);

        // click path: the counterpart [x] link / `[x] mods` action-bar token
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::Key('x')).expect("nexus x hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.tab, Tab::Mods);
        assert_eq!(
            app.selected_mod().map(|m| m.name.as_str()),
            Some("Dark Future")
        );
    }

    #[test]
    fn nexus_j_moves_down_even_with_a_counterpart() {
        let mut app = app_with_nexus_fixture(
            vec![
                fixture_mod(1, "Alpha Mod", "1.0.0"),
                fixture_mod(2, "Beta Mod", "1.0.0"),
            ],
            vec![],
            None,
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        handle_key(&mut app, key(KeyCode::Char('j')));
        assert_eq!(app.tab, Tab::Nexus);
        assert_eq!(app.nexus.selected, 1);
    }

    fn small_files(mod_id: u64) -> nexus::ModFiles {
        nexus::ModFiles {
            mod_id,
            fetched_at: Some("2026-12-18T15:00:00Z".into()),
            files: vec![
                nexus::ModFile {
                    name: Some("Equipment-EX 1.3.3".into()),
                    version: Some("1.3.3".into()),
                    category: Some("MAIN".into()),
                    size_in_bytes: Some(20),
                    uploaded_time: Some("2026-11-25T20:14:07Z".into()),
                    ..Default::default()
                },
                nexus::ModFile {
                    name: Some("Equipment-EX 1.3.1".into()),
                    version: Some("1.3.1".into()),
                    category: Some("MAIN".into()),
                    size_in_bytes: Some(12),
                    uploaded_time: Some("2026-08-01T10:00:00Z".into()),
                    ..Default::default()
                },
            ],
        }
    }

    #[test]
    fn mods_select_mod_uses_grouped_positions_and_jump_mod_uses_repo_index() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        let filtered = app.mods_filtered();
        assert!(filtered.len() >= 5);
        let want_repo = filtered[4];
        render(&app, 120, 40);
        let (x, y) =
            hit_center(&app, |a| a == HitAction::SelectMod(4)).expect("grouped row hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.mods.selected, 4);
        assert_eq!(app.selected_mod().unwrap().id, app.repo.mods[want_repo].id);

        let repo_idx = app
            .repo
            .mods
            .iter()
            .position(|m| m.kind == model::StatusKind::Deferred)
            .expect("a deferred mod");
        let grouped_pos = app
            .mods_filtered()
            .iter()
            .position(|i| *i == repo_idx)
            .expect("deferred mod present in grouped list");
        app.mods.status_filter = Some(model::StatusKind::Deferred);
        app.mods.query = "dark".into();
        app.jump_to_mod(repo_idx);
        assert_eq!(app.mods.selected, grouped_pos);
        assert_eq!(app.selected_mod().unwrap().id, app.repo.mods[repo_idx].id);
        assert_eq!(app.mods.status_filter, None);
        assert!(app.mods.query.is_empty());
    }

    /// A temp repo root with copies of the real manifest, the tools and the
    /// framework floor data: nothing here can touch the real files.
    /// Write one `cache/nexus/files/<modId>.json` the way nexus_files.py does,
    /// so `reload()` (which re-reads the cache) sees the same state.
    fn write_probe_stub(root: &PathBuf) {
        std::fs::create_dir_all(root.join("tools")).unwrap();
        std::fs::write(
            root.join("tools/nexus_files.py"),
            r#"import json, pathlib, sys
pathlib.Path("probe_args.txt").write_text(" ".join(sys.argv[1:]))
out = pathlib.Path("cache/nexus/files/6945.json")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({"modId": 6945, "fetchedAt": "2026-12-18T15:00:00Z", "files": [
  {"name": "Equipment-EX 1.3.3", "version": "1.3.3", "category": "MAIN", "sizeInBytes": "2621440"},
  {"name": "Equipment-EX 1.3.1", "version": "1.3.1", "category": "MAIN", "sizeInBytes": "2560000"}
]}))
print("stub probe wrote cache/nexus/files/6945.json")
"#,
        )
        .unwrap();
    }

    #[test]
    fn nexus_v_unprobed_spawns_stub_probe_and_opens_versions() {
        let root = temp_root("probe");
        write_probe_stub(&root);
        let mut app = App::new(root.clone(), None);
        inject_nexus_fixture(
            &mut app,
            vec![fixture_mod(6945, "Equipment-EX", "1.3.3")],
            vec![],
            None,
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        handle_key(&mut app, key(KeyCode::Char('v')));
        assert!(matches!(app.overlay, Some(Overlay::Console)));
        assert_eq!(
            app.job.as_ref().map(|j| j.kind),
            Some(JobKind::NexusFiles),
            "v on an uncached mod must spawn the NexusFiles probe"
        );
        wait_job(&mut app);
        assert!(
            matches!(
                app.overlay,
                Some(Overlay::Versions { .. })
            ),
            "probe success should open the versions overlay"
        );
        assert!(app.nexus.files.get(6945).is_some());
        let args = std::fs::read_to_string(root.join("probe_args.txt")).unwrap_or_default();
        assert_eq!(args, "--mod-id 6945", "uncached probe must not pass --refresh");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn nexus_reprobe_spawns_refresh_job_and_reopens_versions() {
        let root = temp_root("reprobe");
        write_probe_stub(&root);
        // seed the temp cache so the app starts in the probed state
        std::fs::create_dir_all(root.join("cache/nexus/files")).unwrap();
        std::fs::write(
            root.join("cache/nexus/files/6945.json"),
            r#"{"modId": 6945, "fetchedAt": "2026-12-17T00:00:00Z", "files": [
                {"name": "Equipment-EX 1.3.1", "version": "1.3.1", "category": "MAIN", "sizeInBytes": "1"}
            ]}"#,
        )
        .unwrap();
        let mut app = App::new(root.clone(), None);
        let seeded = nexus::ModFiles {
            mod_id: 6945,
            fetched_at: Some("2026-12-17T00:00:00Z".into()),
            files: vec![nexus::ModFile {
                name: Some("Equipment-EX 1.3.1".into()),
                version: Some("1.3.1".into()),
                category: Some("MAIN".into()),
                size_in_bytes: Some(1),
                ..Default::default()
            }],
        };
        inject_nexus_fixture(
            &mut app,
            vec![fixture_mod(6945, "Equipment-EX", "1.3.3")],
            vec![],
            Some(seeded),
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        assert_eq!(
            app.nexus.files.get(6945).map(|f| f.files.len()),
            Some(1),
            "probed state should have the seeded cache"
        );
        handle_key(&mut app, key(KeyCode::Char('R')));
        assert_eq!(
            app.job.as_ref().map(|j| j.kind),
            Some(JobKind::NexusFiles),
            "R should spawn a NexusFiles reprobe job"
        );
        assert!(matches!(app.overlay, Some(Overlay::Console)));
        wait_job(&mut app);
        let args = std::fs::read_to_string(root.join("probe_args.txt")).unwrap_or_default();
        assert_eq!(
            args, "--mod-id 6945 --refresh",
            "reprobe must pass --refresh to nexus_files.py"
        );
        assert!(
            matches!(app.overlay, Some(Overlay::Versions { .. })),
            "reprobe should reopen the versions overlay with refreshed versions"
        );
        assert_eq!(app.nexus.files.get(6945).map(|f| f.files.len()), Some(2));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn hero_clicks_open_tabs_launch_and_edit_args() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        render(&app, 120, 44);
        let (x, y) = hit_center(&app, |a| a == HitAction::Tab(Tab::Mods)).expect("mods card hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.tab, Tab::Mods);

        app.tab = Tab::Hero;
        render(&app, 120, 44);
        let (x, y) = hit_center(&app, |a| a == HitAction::LaunchModded).expect("modded hit");
        dispatch_click(&mut app, x, y);
        assert!(matches!(app.confirm, Some(ConfirmAction::LaunchModded)));
        app.confirm = None;

        render(&app, 120, 44);
        let (x, y) = hit_center(&app, |a| a == HitAction::EditArgs).expect("args hit");
        dispatch_click(&mut app, x, y);
        assert!(app.launch.editing);
        render(&app, 120, 44);
        let (x, y) = hit_center(&app, |a| a == HitAction::EditArgs).expect("args hit");
        dispatch_click(&mut app, x, y);
        assert!(!app.launch.editing);
    }

    #[test]
    fn hero_click_vanilla_opens_confirm() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        render(&app, 120, 44);
        let (x, y) = hit_center(&app, |a| a == HitAction::LaunchVanilla).expect("vanilla hit");
        dispatch_click(&mut app, x, y);
        assert!(matches!(app.confirm, Some(ConfirmAction::LaunchVanilla)));
    }

    #[test]
    fn tab_clicks_switch_sections() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::Tab(Tab::Nexus)).expect("nexus tab hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.tab, Tab::Nexus);
    }

    #[test]
    fn mods_row_click_selects_and_status_chip_filters() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::SelectMod(2)).expect("row hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.mods.selected, 2);
        render(&app, 120, 40);
        let (x, y) =
            hit_center(&app, |a| a == HitAction::StatusFilter(Some(model::StatusKind::Deferred)))
                .expect("deferred chip hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.mods.status_filter, Some(model::StatusKind::Deferred));
        assert_eq!(app.mods.selected, 0);
    }

    #[test]
    fn mods_f_cycles_status_filter_without_staged() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        for want in [
            Some(model::StatusKind::Installed),
            Some(model::StatusKind::Deferred),
            None,
        ] {
            handle_key(&mut app, key(KeyCode::Char('f')));
            assert_eq!(app.mods.status_filter, want);
        }
    }

    #[test]
    fn nexus_chip_and_row_clicks_work() {
        let mut app = app_for_repo();
        app.tab = Tab::Nexus;
        if app.nexus.catalog.is_none() {
            return; // cache is gitignored; nothing to browse on a clean checkout
        }
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::TierFilter(Some(nexus::Tier::NeedsPort)))
            .expect("tier chip hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.nexus.tier_filter, Some(nexus::Tier::NeedsPort));
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::TierFilter(None)).expect("all chip hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.nexus.tier_filter, None);
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::SelectNexus(1)).expect("row hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.nexus.selected, 1);
    }

    #[test]
    fn hero_link_click_jumps_directly_to_hero() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::Tab(Tab::Hero)).expect("hero link hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.tab, Tab::Hero);
    }

    #[test]
    fn overview_attention_row_jumps_to_mod() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| matches!(a, HitAction::JumpMod(_))).expect("attention row hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.tab, Tab::Mods);
    }

    #[test]
    fn footer_keycap_click_triggers_help() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::Key('?')).expect("help hint hit");
        dispatch_click(&mut app, x, y);
        assert!(matches!(app.overlay, Some(Overlay::Help { .. })));
    }

    #[test]
    fn mods_v_versions_jumps_to_the_catalog_candidate_and_opens_the_versions_overlay() {
        let root = temp_root("mods-v");
        write_probe_stub(&root);
        let mut app = App::new(root.clone(), None);
        inject_nexus_fixture(
            &mut app,
            vec![
                fixture_mod(6945, "Equipment-EX", "1.3.3"),
                fixture_mod(777, "Something Else", "1.0.0"),
            ],
            vec![manifest_entry(
                "Equipment-EX",
                "1.3.1",
                model::StatusKind::Installed,
            )],
            Some(small_files(6945)),
        );
        app.tab = Tab::Mods;
        let pos = app
            .mods_filtered()
            .iter()
            .position(|i| app.repo.mods[*i].name == "Equipment-EX")
            .expect("the manifest row");
        app.mods.selected = pos;
        handle_key(&mut app, key(KeyCode::Char('v')));
        assert_eq!(app.tab, Tab::Nexus, "v must jump to NEXUS");
        let (m, _) = app.nexus_selected().expect("a NEXUS row is focused");
        assert_eq!(m.mod_id, 6945, "the resolved catalog entry must be selected");
        assert!(
            matches!(app.overlay, Some(Overlay::Versions { mod_id: 6945, .. })),
            "cached versions open the versions overlay"
        );

        // with nothing cached the same jump probes once, then opens the versions overlay
        app.overlay = None;
        app.nexus.files.by_mod.clear();
        app.tab = Tab::Mods;
        handle_key(&mut app, key(KeyCode::Char('v')));
        assert_eq!(app.tab, Tab::Nexus);
        assert_eq!(
            app.job.as_ref().map(|j| j.kind),
            Some(JobKind::NexusFiles),
            "v on a cached-less mod probes on demand"
        );
        wait_job(&mut app);
        assert!(
            matches!(app.overlay, Some(Overlay::Versions { mod_id: 6945, .. })),
            "the probe opens the versions overlay on success"
        );
        let args = std::fs::read_to_string(root.join("probe_args.txt")).unwrap_or_default();
        assert_eq!(args, "--mod-id 6945");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn mods_v_versions_without_a_catalog_candidate_is_greyed() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(777, "Something Else", "1.0.0")],
            vec![manifest_entry(
                "Unrelated Manifest Mod",
                "1.0.0",
                model::StatusKind::Installed,
            )],
            None,
        );
        app.tab = Tab::Mods;
        let pos = app
            .mods_filtered()
            .iter()
            .position(|i| app.repo.mods[*i].name == "Unrelated Manifest Mod")
            .expect("row");
        app.mods.selected = pos;
        render(&app, 120, 40);
        assert!(
            !app.hits.borrow().iter().any(|h| h.action == HitAction::Key('v')),
            "no resolving candidate → [v] must register no hit"
        );
        handle_key(&mut app, key(KeyCode::Char('v')));
        assert_eq!(app.tab, Tab::Mods, "a greyed key must be ignored");
        assert!(app.overlay.is_none());
    }

    #[test]
    fn mods_r_remove_spawns_macwall_remove_console_job_and_reloads() {
        let root = temp_root("remove-job");
        std::fs::create_dir_all(root.join("tools")).unwrap();
        std::fs::write(
            root.join("tools/macwall_remove.py"),
            r#"import pathlib, sys
pathlib.Path("remove_args.txt").write_text(" ".join(sys.argv[1:]))
print("stub remove ok")
"#,
        )
        .unwrap();
        std::fs::write(
            model::manifest_path(&root),
            "version: 1\nmods:\n  - id: loaded_mod\n    name: \"Loaded Mod\"\n    version: \"1.0.0\"\n    status: installed\n",
        )
        .unwrap();
        let mut app = App::new(root.clone(), None);
        app.tab = Tab::Mods;
        app.mods.selected = 0;
        render(&app, 120, 40);
        assert!(app.hits.borrow().iter().any(|h| h.action == HitAction::Key('r')));
        handle_key(&mut app, key(KeyCode::Char('r')));
        assert_eq!(
            app.job.as_ref().map(|j| j.kind),
            Some(JobKind::Other),
            "remove runs as a JobKind::Other manifest write"
        );
        assert!(matches!(app.overlay, Some(Overlay::Console)));
        wait_job(&mut app);
        let args = std::fs::read_to_string(root.join("remove_args.txt")).unwrap_or_default();
        let want = format!(
            "--config {} --id loaded_mod --game {}",
            model::manifest_path(&root).to_string_lossy(),
            app.repo.game.to_string_lossy()
        );
        assert_eq!(args, want, "remove argv must name the manifest, id and game");
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(
            toast.contains("Loaded Mod removed"),
            "remove success toast missing: {toast:?}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn private_full_manifest_is_preferred_and_labelled_in_overview() {
        let root = temp_root("private-manifest");
        std::fs::create_dir_all(root.join("private")).unwrap();
        std::fs::write(
            root.join("mods.yaml"),
            "version: 1\nmods:\n  - id: public_mod\n    name: \"Public Mod\"\n    version: \"1.0.0\"\n    status: deferred\n",
        )
        .unwrap();
        std::fs::write(
            root.join("private/mods.full.yaml"),
            "version: 1\nmods:\n  - id: private_mod\n    name: \"Private Mod\"\n    version: \"2.0.0\"\n    status: installed\n",
        )
        .unwrap();
        let mut app = App::new(root.clone(), None);
        assert_eq!(app.repo.mods.len(), 1);
        assert_eq!(app.repo.mods[0].id, "private_mod");
        assert_eq!(app.repo.manifest_label(), "private (full)");
        assert_eq!(
            model::manifest_path(&root),
            root.join("private/mods.full.yaml")
        );
        app.tab = Tab::Overview;
        let text = render_text(&app, 120, 40);
        assert!(
            text.contains("manifest: private (full)"),
            "overview must name the private full manifest: {text}"
        );
        std::fs::remove_file(root.join("private/mods.full.yaml")).unwrap();
        app.reload();
        assert_eq!(app.repo.mods[0].id, "public_mod");
        assert_eq!(app.repo.manifest_label(), "public");
        let text = render_text(&app, 120, 40);
        assert!(
            text.contains("manifest: public"),
            "overview must name the public manifest: {text}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn nexus_refresh_job_reloads_and_reclassifies_the_catalog() {
        let root = temp_root("refresh");
        std::fs::create_dir_all(root.join("cache/nexus")).unwrap();
        let first = r#"{"modId": 1, "name": "First Mod", "version": "1.0.0"}"#;
        std::fs::write(root.join("cache/nexus/catalog.jsonl"), format!("{first}\n")).unwrap();
        let mut app = App::new(root.clone(), None);
        assert_eq!(
            app.nexus.catalog.as_ref().map(|c| c.mods.len()),
            Some(1),
            "fixture catalog should be loaded"
        );
        assert!(app.nexus.classifications.contains_key(&1));
        // the fetch appends to the on-disk cache; the job completion must show it
        let second = r#"{"modId": 2, "name": "Second Mod", "version": "2.0.0"}"#;
        std::fs::write(
            root.join("cache/nexus/catalog.jsonl"),
            format!("{first}\n{second}\n"),
        )
        .unwrap();
        let (tx, rx) = std::sync::mpsc::channel();
        tx.send(jobs::JobMsg::Done(0)).unwrap();
        app.job = Some(jobs::RunningJob {
            title: "nexus catalog refresh".into(),
            kind: JobKind::NexusRefresh,
            target: None,
            lines: vec![],
            done: false,
            code: None,
            scroll: 0,
            rx,
            show_console: false,
        });
        app.poll_job();
        assert_eq!(
            app.nexus.catalog.as_ref().map(|c| c.mods.len()),
            Some(2),
            "a finished fetch must reload the catalog"
        );
        assert!(
            app.nexus.classifications.contains_key(&2),
            "the reloaded catalog must be reclassified so tiers refresh visibly"
        );
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(toast.contains("catalog refreshed"), "refresh toast missing: {toast:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A job whose channel already delivered `Done(code)`: the next `poll_job`
    /// completes it without spawning a process.
    fn finished_job(kind: JobKind, code: i32) -> jobs::RunningJob {
        let (tx, rx) = std::sync::mpsc::channel();
        tx.send(jobs::JobMsg::Done(code)).unwrap();
        jobs::RunningJob {
            title: "fixture job".into(),
            kind,
            target: None,
            lines: vec![],
            done: false,
            code: None,
            scroll: 0,
            rx,
            show_console: false,
        }
    }

    #[test]
    fn admit_job_completion_reloads_the_manifest_immediately() {
        let root = temp_root("admit-reload");
        let config = model::manifest_path(&root);
        std::fs::write(
            &config,
            "version: 1\nmods:\n  - id: dark_future\n    name: \"Dark Future\"\n    version: \"1.7.0\"\n    status: deferred\n",
        )
        .unwrap();
        let mut app = App::new(root.clone(), None);
        assert_eq!(app.repo.mods[0].kind, model::StatusKind::Deferred);
        // the admit job on disk has just flipped the entry to staged
        std::fs::write(
            &config,
            "version: 1\nmods:\n  - id: dark_future\n    name: \"Dark Future\"\n    version: \"1.7.0\"\n    status: staged\n",
        )
        .unwrap();
        app.tab = Tab::Mods;
        app.job = Some(finished_job(JobKind::Admit, 0));
        app.poll_job();
        assert_eq!(
            app.repo.mods[0].status, "staged",
            "completed admit must reload the manifest without a restart"
        );
        assert_eq!(
            app.repo.mods[0].kind,
            model::StatusKind::Installed,
            "staged presents as loaded immediately"
        );
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(toast.contains("passed"), "admit success toast missing: {toast:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn remove_job_completion_reloads_the_manifest_immediately() {
        let root = temp_root("remove-reload");
        let config = model::manifest_path(&root);
        std::fs::write(
            &config,
            "version: 1\nmods:\n  - id: dark_future\n    name: \"Dark Future\"\n    version: \"1.7.0\"\n    status: installed\n",
        )
        .unwrap();
        let mut app = App::new(root.clone(), None);
        assert_eq!(app.repo.mods[0].kind, model::StatusKind::Installed);
        // the remove job on disk has just flipped the entry to deferred
        std::fs::write(
            &config,
            "version: 1\nmods:\n  - id: dark_future\n    name: \"Dark Future\"\n    version: \"1.7.0\"\n    status: deferred\n",
        )
        .unwrap();
        app.tab = Tab::Mods;
        app.manifest_op = Some(app::ManifestOp::Remove {
            name: "Dark Future".into(),
        });
        app.job = Some(finished_job(JobKind::Other, 0));
        app.poll_job();
        assert_eq!(
            app.repo.mods[0].status, "deferred",
            "completed remove must reload the manifest without a restart"
        );
        assert_eq!(app.repo.mods[0].kind, model::StatusKind::Deferred);
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(toast.contains("Dark Future removed"), "remove toast missing: {toast:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn macwall_remove_self_test_and_dry_run_on_temp_copies() {
        let real_root = app_for_repo().root;
        let real_before = std::fs::read(real_root.join("mods.yaml")).unwrap();
        let real_full = real_root.join("private/mods.full.yaml");
        let full_before = std::fs::read(&real_full).ok();

        // the tool's own refusal/apply checks run on temp dirs only
        let out = std::process::Command::new("python3")
            .arg(real_root.join("tools/macwall_remove.py"))
            .arg("--self-test")
            .output()
            .expect("run macwall_remove.py --self-test");
        assert!(
            out.status.success(),
            "self-test failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            String::from_utf8_lossy(&out.stdout).contains("checks passed"),
            "self-test summary missing"
        );

        // dry-run against a fixture admit report and a temp game tree
        let root = temp_root("remove-dry");
        std::fs::create_dir_all(root.join("tools")).unwrap();
        std::fs::copy(
            real_root.join("tools/macwall_remove.py"),
            root.join("tools/macwall_remove.py"),
        )
        .unwrap();
        std::fs::copy(
            real_root.join("tools/manifest_status.py"),
            root.join("tools/manifest_status.py"),
        )
        .unwrap();
        std::fs::copy(
            real_root.join("tools/macwall_rules.py"),
            root.join("tools/macwall_rules.py"),
        )
        .unwrap();
        let config = model::manifest_path(&root);
        std::fs::write(
            &config,
            "version: 1\nmods:\n  - id: fixture_mod\n    name: \"Fixture Mod\"\n    version: \"1.0.0\"\n    status: installed\n",
        )
        .unwrap();
        std::fs::create_dir_all(root.join("out/macwall")).unwrap();
        std::fs::write(
            root.join("out/macwall/admit-fixture_mod.report.md"),
            "# macwall admit: fixture_mod\n\n### Atomic staging\n\n```text\nstaged 2 file(s):\nr6/scripts/FixtureMod/a.reds\nr6/input/FixtureMod.xml\n```\n\n## Result\n\n- **PASS**\n",
        )
        .unwrap();
        let game = root.join("game");
        for rel in ["r6/scripts/FixtureMod/a.reds", "r6/input/FixtureMod.xml"] {
            let p = game.join(rel);
            std::fs::create_dir_all(p.parent().unwrap()).unwrap();
            std::fs::write(&p, "x").unwrap();
        }
        let before = std::fs::read(&config).unwrap();
        let run = |args: &[&str]| {
            std::process::Command::new("python3")
                .arg(root.join("tools/macwall_remove.py"))
                .args(args)
                .output()
                .expect("run macwall_remove.py")
        };
        let out = run(&[
            "--config",
            &config.to_string_lossy(),
            "--id",
            "fixture_mod",
            "--game",
            &game.to_string_lossy(),
            "--dry-run",
        ]);
        assert!(
            out.status.success(),
            "dry-run failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(stdout.contains("dry-run fixture_mod (PASS)"), "summary missing: {stdout}");
        assert!(stdout.contains("would remove 2"), "count missing: {stdout}");
        assert!(stdout.contains("r6/scripts/FixtureMod/a.reds"), "dest missing: {stdout}");
        assert!(stdout.contains("r6/input/FixtureMod.xml"), "dest missing: {stdout}");
        // dry-run touches nothing: files, manifest and no report
        assert!(game.join("r6/scripts/FixtureMod/a.reds").is_file());
        assert_eq!(std::fs::read(&config).unwrap(), before);
        assert!(!root.join("out/macwall/remove-fixture_mod.report.md").exists());
        // an unknown id is refused with exit 2 and changes nothing
        let refused = run(&["--config", &config.to_string_lossy(), "--id", "ghost", "--dry-run"]);
        assert_eq!(refused.status.code(), Some(2), "unknown id must be refused");
        assert_eq!(std::fs::read(&config).unwrap(), before);

        let real_after = std::fs::read(real_root.join("mods.yaml")).unwrap();
        assert_eq!(real_before, real_after, "real mods.yaml must never change in tests");
        let full_after = std::fs::read(&real_full).ok();
        assert_eq!(full_before, full_after, "real private/mods.full.yaml must never change in tests");
        let _ = std::fs::remove_dir_all(&root);
    }



    #[test]
    fn mods_report_line_opens_the_admit_report_overlay_on_click() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        let Some(pos) = app
            .mods_filtered()
            .iter()
            .position(|i| app.repo.has_report(&app.repo.mods[*i].id))
        else {
            return; // clean checkout: no admit reports on disk yet
        };
        app.mods.selected = pos;
        // the report line sits at the end of the detail: scroll until it shows
        let mut found = None;
        for scroll in 0..80usize {
            app.mods.detail_scroll = scroll;
            render(&app, 120, 40);
            found = hit_center(&app, |a| a == HitAction::OpenReport);
            if found.is_some() {
                break;
            }
        }
        let (x, y) = found.expect("the report line should register a hit once scrolled in");
        dispatch_click(&mut app, x, y);
        assert!(
            matches!(app.overlay, Some(Overlay::Report { .. })),
            "clicking the report line should open the admit report overlay"
        );
    }


    #[test]
    fn nexus_enter_opens_the_versions_overlay() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(6945, "Equipment-EX", "1.3.3")],
            vec![],
            Some(fixture_files(6945)),
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        handle_key(&mut app, key(KeyCode::Enter));
        assert!(
            matches!(app.overlay, Some(Overlay::Versions { mod_id: 6945, .. })),
            "enter opens the versions overlay for the focused mod"
        );
    }

    #[test]
    fn nexus_o_opens_the_mod_page_in_the_browser() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(6945, "Equipment-EX", "1.3.3")],
            vec![],
            Some(fixture_files(6945)),
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        handle_key(&mut app, key(KeyCode::Char('o')));
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(toast.contains("opened"), "o opens the mod page: {toast:?}");
        assert!(
            toast.contains("nexusmods.com"),
            "the browser url should be reported: {toast:?}"
        );
    }

    #[test]
    fn nexus_versions_keys_and_row_clicks_move_selection() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(6945, "Equipment-EX", "1.3.3")],
            vec![],
            Some(fixture_files(6945)),
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        handle_key(&mut app, key(KeyCode::Char('v')));
        assert!(
            matches!(app.overlay, Some(Overlay::Versions { selected: 0, .. })),
            "v opens the versions overlay when files are cached"
        );
        handle_key(&mut app, key(KeyCode::Down));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 1, .. })));
        handle_key(&mut app, key(KeyCode::Up));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 0, .. })));
        handle_key(&mut app, key(KeyCode::Down));
        handle_key(&mut app, key(KeyCode::Enter));
        assert!(app.overlay.is_none(), "enter closes the versions overlay");

        // clicking a row updates the highlighted version
        handle_key(&mut app, key(KeyCode::Char('v')));
        render(&app, 120, 40);
        let (x, y) = hit_center(&app, |a| a == HitAction::VersionRow(2)).expect("row 2 hit");
        dispatch_click(&mut app, x, y);
        assert!(
            matches!(app.overlay, Some(Overlay::Versions { selected: 2, .. })),
            "clicking a row highlights that version"
        );

        // outside click closes the modal
        render(&app, 120, 40);
        let esc_rect = app
            .hits
            .borrow()
            .iter()
            .find(|h| h.action == HitAction::Esc)
            .map(|h| (h.rect.x + h.rect.width / 2, h.rect.y))
            .expect("outside esc hit");
        dispatch_click(&mut app, esc_rect.0, esc_rect.1);
        assert!(app.overlay.is_none());
    }

    #[test]
    fn nexus_versions_move_keys_clamp_to_the_file_list() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(6945, "Equipment-EX", "1.3.3")],
            vec![],
            Some(fixture_files(6945)),
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        handle_key(&mut app, key(KeyCode::Enter));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 0, .. })));
        handle_key(&mut app, key(KeyCode::Char('j')));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 1, .. })));
        handle_key(&mut app, key(KeyCode::Char('k')));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 0, .. })));
        handle_key(&mut app, key(KeyCode::PageDown));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 2, .. })));
        handle_key(&mut app, key(KeyCode::PageUp));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 0, .. })));
        handle_key(&mut app, key(KeyCode::End));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 2, .. })));
        handle_key(&mut app, key(KeyCode::Home));
        assert!(matches!(app.overlay, Some(Overlay::Versions { selected: 0, .. })));
        handle_key(&mut app, key(KeyCode::Char('q')));
        assert!(app.overlay.is_none());
    }

    #[test]
    fn nexus_a_cycles_the_adult_filter() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(1, "Alpha", "1.0.0")],
            vec![],
            None,
        );
        app.tab = Tab::Nexus;
        assert!(app.nexus.adult_filter == AdultFilter::All);
        handle_key(&mut app, key(KeyCode::Char('a')));
        assert!(
            app.nexus.adult_filter != AdultFilter::All,
            "a moves off the default adult filter"
        );
        for _ in 0..8 {
            if app.nexus.adult_filter == AdultFilter::All {
                break;
            }
            handle_key(&mut app, key(KeyCode::Char('a')));
        }
        assert!(
            app.nexus.adult_filter == AdultFilter::All,
            "cycling returns to the default adult filter"
        );
    }

    #[test]
    fn nexus_g_opens_categories_and_enter_applies_the_filter() {
        let mut a = fixture_mod(1, "Gameplay Mod", "1.0.0");
        a.category = Some("Gameplay".into());
        let mut b = fixture_mod(2, "Visual Mod", "1.0.0");
        b.category = Some("Visuals".into());
        let mut app = app_with_nexus_fixture(vec![a, b], vec![], None);
        app.tab = Tab::Nexus;
        handle_key(&mut app, key(KeyCode::Char('g')));
        assert!(matches!(app.overlay, Some(Overlay::Categories { .. })));
        handle_key(&mut app, key(KeyCode::Down));
        handle_key(&mut app, key(KeyCode::Enter));
        assert!(
            app.overlay.is_none(),
            "enter applies the category and closes the overlay"
        );
        assert!(
            app.nexus.category_filter.is_some(),
            "applying a category sets the filter"
        );
    }

    #[test]
    fn nexus_esc_clears_query_then_filters_then_leaves_tab() {
        let mut app = app_with_nexus_fixture(
            vec![fixture_mod(1, "Alpha", "1.0.0"), fixture_mod(2, "Beta", "1.0.0")],
            vec![],
            None,
        );
        app.tab = Tab::Nexus;
        handle_key(&mut app, key(KeyCode::Char('f')));
        handle_key(&mut app, key(KeyCode::Char('a')));
        handle_key(&mut app, key(KeyCode::Char('m')));
        assert!(app.nexus.tier_filter.is_some());
        assert!(app.nexus.adult_filter != AdultFilter::All);
        assert!(app.nexus.scope != NexusScope::All);
        app.nexus.query = "alpha".into();
        app.nexus.selected = 1;

        handle_key(&mut app, key(KeyCode::Esc));
        assert_eq!(app.tab, Tab::Nexus, "esc clears the query before filters");
        assert!(app.nexus.query.is_empty());
        assert_eq!(app.nexus.selected, 0);
        assert!(app.nexus.tier_filter.is_some(), "filters survive the first esc");

        handle_key(&mut app, key(KeyCode::Esc));
        assert_eq!(app.tab, Tab::Nexus, "esc clears filters before leaving");
        assert!(app.nexus.tier_filter.is_none());
        assert!(app.nexus.category_filter.is_none());
        assert!(app.nexus.adult_filter == AdultFilter::All);
        assert!(app.nexus.scope == NexusScope::All);

        handle_key(&mut app, key(KeyCode::Esc));
        assert_eq!(app.tab, Tab::Hero);
    }

    #[test]
    fn stale_game_session_is_revalidated_before_launch_gating() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        app.game_pid = Some(424242);
        app.game_started = Some(std::time::Instant::now());
        app.game_mode = "MODDED".to_string();
        app.game_alive_stub = Some(true);
        app.game_pgrep_stub = Some(None);
        app.begin_confirm(ConfirmAction::LaunchModded);
        assert!(
            app.confirm.is_none(),
            "a live session blocks the launch confirm"
        );
        assert!(app.game_pid.is_some(), "live session stays tracked");

        // the game quits: the liveness probe says gone and pgrep finds nothing
        app.game_alive_stub = Some(false);
        app.begin_confirm(ConfirmAction::LaunchModded);
        assert!(
            app.game_pid.is_none(),
            "stale session cleared on the launch-click freshness check"
        );
        assert!(app.game_started.is_none());
        assert!(app.game_mode.is_empty());
        assert!(
            matches!(app.confirm, Some(ConfirmAction::LaunchModded)),
            "relaunch confirm opens without restarting the TUI"
        );
    }

    #[test]
    fn poll_game_clears_ended_session_and_its_modded_pulse() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        app.game_pid = Some(424242);
        app.game_started = Some(std::time::Instant::now());
        app.game_mode = "MODDED".to_string();
        app.game_alive_stub = Some(true);
        app.game_pgrep_stub = Some(None);
        app.last_game_check = std::time::Instant::now() - Duration::from_secs(5);
        app.poll_game();
        assert!(app.game_pid.is_some(), "alive session stays tracked");
        assert!(
            render_text(&app, 120, 40).contains("● MODDED "),
            "tracked session shows the hero readiness pulse"
        );

        app.game_alive_stub = Some(false);
        app.last_game_check = std::time::Instant::now() - Duration::from_secs(5);
        app.poll_game();
        assert!(app.game_pid.is_none(), "ended session clears on poll");
        assert!(app.game_started.is_none());
        assert!(app.game_mode.is_empty());
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(
            toast.contains("MODDED session ended after"),
            "end toast announced the session end: {toast:?}"
        );
        app.tab = Tab::Hero;
        assert!(
            !render_text(&app, 120, 40).contains("● MODDED "),
            "hero readiness drops the stale session pulse"
        );
        app.tab = Tab::Overview;
        assert!(
            !render_text(&app, 120, 40).contains("● MODDED "),
            "status microline drops the stale session pulse"
        );
    }

    #[test]
    fn pgrep_fallback_covers_external_and_replaced_game_processes() {
        // tracked pid is gone but a Cyberpunk2077 process is still alive: adopt it
        let mut app = app_for_repo();
        app.game_pid = Some(424242);
        app.game_started = Some(std::time::Instant::now());
        app.game_mode = "MODDED".to_string();
        app.game_alive_stub = Some(false);
        app.game_pgrep_stub = Some(Some(515151));
        app.last_game_check = std::time::Instant::now() - Duration::from_secs(5);
        app.poll_game();
        assert_eq!(
            app.game_pid,
            Some(515151),
            "pgrep fallback adopts the live Cyberpunk2077 pid"
        );
        assert_eq!(app.game_mode, "MODDED");

        // a launch made outside the TUI blocks a second launch
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        app.game_pgrep_stub = Some(Some(626262));
        app.begin_confirm(ConfirmAction::LaunchVanilla);
        assert!(
            app.confirm.is_none(),
            "external game session blocks the launch confirm"
        );
        assert_eq!(
            app.game_pid,
            Some(626262),
            "external session becomes the tracked game"
        );
    }

    // ----------------------------------------------------------- perf (lane R)

    fn perf_state_json() -> String {
        r#"{
            "schema": "macwall.perf.state.v1",
            "generated": "2026-12-20T13:46:13+01:00",
            "settings_found": true,
            "game_running": false,
            "current": [
                {"group": "/graphics/presets", "name": "ResolutionScaling", "value": "MetalFX"},
                {"group": "/graphics/presets", "name": "MetalFX", "value": "Dynamic"},
                {"group": "/graphics/presets", "name": "MetalFX_Sharpness", "value": 0.8500000238},
                {"group": "/graphics/advanced", "name": "ContactShadows", "value": true}
            ],
            "presets": [
                {"id": "stage0-balanced", "label": "Stage 0 · balanced",
                 "description": "MetalFX frame generation instead of FSR3, fixed MetalFX Performance, DRS off.",
                 "changes": [
                     {"group": "/graphics/presets", "name": "MetalFX", "from": "Dynamic", "to": "Performance"},
                     {"group": "/graphics/advanced", "name": "ContactShadows", "from": true, "to": false}
                 ],
                 "pending": 2, "valid": true, "invalid_reason": null},
                {"id": "stage1-broken", "label": "Stage 1 · broken",
                 "description": "Broken preset for the invalid-reason row.",
                 "changes": [], "pending": 0, "valid": false, "invalid_reason": "unknown setting Nope"}
            ],
            "active_preset": null,
            "backups": [],
            "runs": [
                {"id": "benchmark_2026-11-01_09-43-13", "time": "2026-11-01T09:43:13",
                 "game_version": "2.5", "output": "2268x1417", "upscaler": "MetalFX",
                 "upscaler_quality": "Auto", "frame_gen": "MetalFX", "drs": "off", "vsync": false,
                 "avg_fps": 55.325, "min_fps": 48.3, "max_fps": 68.1,
                 "real_frames": 1776, "displayed_frames": 3552,
                 "real_ms_p50": 36.49, "real_ms_p95": 41.3, "real_ms_p99": 42.9,
                 "real_fps": 27.663, "gpu_mb_max": 4400.2, "cpu_mb_max": 2298.8},
                {"id": "benchmark_2026-10-31_18-02-00", "time": "2026-10-31T18:02:00",
                 "game_version": "2.5", "output": "1920x1080", "upscaler": "Off",
                 "upscaler_quality": null, "frame_gen": "Off", "drs": "off", "vsync": true,
                 "avg_fps": 74.5, "min_fps": 61.0, "max_fps": 90.2,
                 "real_frames": 100, "displayed_frames": 100,
                 "real_ms_p50": 13.42, "real_ms_p95": 15.0, "real_ms_p99": 16.0,
                 "real_fps": 74.5, "gpu_mb_max": 3900.0, "cpu_mb_max": 2100.0}
            ],
            "fit": {"fixed_ms": 11.528, "ms_per_render_mpx": 7.323, "n": 8, "note": "least squares"}
        }"#
        .to_string()
    }

    fn perf_app(tag: &str) -> (PathBuf, App) {
        let root = temp_root(tag);
        std::fs::create_dir_all(root.join("out/perf")).unwrap();
        std::fs::write(root.join("out/perf/state.json"), perf_state_json()).unwrap();
        let mut app = App::new(root.clone(), None);
        app.tab = Tab::Perf;
        // the session's automatic first-visit scan already happened, so key
        // tests drive the page without a stray state job in flight
        app.perf_auto_ran = true;
        (root, app)
    }

    #[test]
    fn four_tabs_cycle_and_key_four_opens_perf() {
        let (root, mut app) = perf_app("tab-cycle");
        assert_eq!(Tab::all().len(), 4);
        assert_eq!(Tab::Perf.index(), 3);
        assert_eq!(Tab::Perf.label(), "PERF");
        app.tab = Tab::Hero;
        handle_key(&mut app, key(KeyCode::Char('4')));
        assert_eq!(app.tab, Tab::Perf);
        app.tab = Tab::Overview;
        for want in [Tab::Mods, Tab::Nexus, Tab::Perf, Tab::Overview] {
            handle_key(&mut app, key(KeyCode::Tab));
            assert_eq!(app.tab, want, "tab forwards through four sections");
        }
        for want in [Tab::Perf, Tab::Nexus, Tab::Mods, Tab::Overview] {
            handle_key(&mut app, key(KeyCode::BackTab));
            assert_eq!(app.tab, want, "backtab walks back through four sections");
        }
        app.tab = Tab::Hero;
        handle_key(&mut app, key(KeyCode::BackTab));
        assert_eq!(app.tab, Tab::Perf, "backtab from hero lands on the last tab");
        // hero focus cycles all four cards and enter opens the focused one
        app.tab = Tab::Hero;
        app.hero_focus = 0;
        for want in [1, 2, 3, 0] {
            handle_key(&mut app, key(KeyCode::Right));
            assert_eq!(app.hero_focus, want);
        }
        handle_key(&mut app, key(KeyCode::Left));
        assert_eq!(app.hero_focus, 3);
        handle_key(&mut app, key(KeyCode::Enter));
        assert_eq!(app.tab, Tab::Perf);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn tab_arg_maps_perf_and_rejects_unknown() {
        assert_eq!(tab_from_arg("perf"), Tab::Perf);
        assert_eq!(tab_from_arg("4"), Tab::Perf);
        assert_eq!(tab_from_arg("PERF"), Tab::Perf);
        assert_eq!(tab_from_arg("nexus"), Tab::Nexus);
        assert_eq!(tab_from_arg("3"), Tab::Nexus);
        assert_eq!(tab_from_arg("mods"), Tab::Mods);
        assert_eq!(tab_from_arg("2"), Tab::Mods);
        assert_eq!(tab_from_arg("overview"), Tab::Overview);
        assert_eq!(tab_from_arg("1"), Tab::Overview);
        assert_eq!(tab_from_arg("hero"), Tab::Hero);
        assert_eq!(tab_from_arg("nope"), Tab::Hero);
    }

    #[test]
    fn perf_page_renders_at_several_sizes() {
        let (root, app) = perf_app("perf-render");
        for (w, h) in [(120u16, 40u16), (101, 31), (84, 28), (72, 24)] {
            let text = render_text(&app, w, h);
            for needle in [
                "P E R F",
                "SETTINGS NOW",
                "PRESETS",
                "BENCHMARK RUNS",
                "Stage 0 · balanced",
                "2268x1417",
                "FIT",
                "fixed 11.53 ms",
                "7.32 ms/Mpx",
                "HOW TO MEASURE",
            ] {
                assert!(text.contains(needle), "{w}x{h}: perf page missing {needle:?}");
            }
        }
        let wide = render_text(&app, 120, 40);
        for needle in [
            "unknown setting Nope",
            "MetalFX_Sharpness",
            "→ Performance",
            "fixed 11.53 ms + 7.32 ms/Mpx  (n=8)",
        ] {
            assert!(wide.contains(needle), "120x40 perf page missing {needle:?}");
        }
        assert!(
            wide.contains("55.3") && wide.contains("74.5"),
            "run averages missing from the runs table"
        );
        // tiny sizes fall back to the standard tiny screen without panicking
        let _ = render_text(&app, 60, 18);

        let empty_root = temp_root("perf-render-empty");
        let mut empty = App::new(empty_root.clone(), None);
        empty.tab = Tab::Perf;
        let text = render_text(&empty, 120, 40);
        for needle in [
            "SETTINGS NOW",
            "PRESETS",
            "BENCHMARK RUNS",
            "press r to scan",
            "no perf state yet",
            "need 3+ fixed-scale runs",
            "HOW TO MEASURE",
        ] {
            assert!(text.contains(needle), "empty perf page missing {needle:?}");
        }
        let _ = std::fs::remove_dir_all(&root);
        let _ = std::fs::remove_dir_all(&empty_root);
    }

    #[test]
    fn perf_preset_selection_keys_and_mouse_click() {
        let (root, mut app) = perf_app("perf-select");
        assert_eq!(
            app.selected_perf_preset().map(|p| p.label.as_str()),
            Some("Stage 0 · balanced")
        );
        handle_key(&mut app, key(KeyCode::Down));
        assert_eq!(app.perf_selected, 1);
        handle_key(&mut app, key(KeyCode::Char('j')));
        assert_eq!(app.perf_selected, 1, "selection clamps at the end");
        handle_key(&mut app, key(KeyCode::Up));
        assert_eq!(app.perf_selected, 0);
        handle_key(&mut app, key(KeyCode::Char('k')));
        assert_eq!(app.perf_selected, 0, "selection clamps at the start");
        render(&app, 120, 40);
        let (x, y) =
            hit_center(&app, |a| a == HitAction::SelectPerf(1)).expect("preset row hit");
        dispatch_click(&mut app, x, y);
        assert_eq!(app.perf_selected, 1, "clicking a preset row selects it");
        assert_eq!(
            app.selected_perf_preset().map(|p| p.id.as_str()),
            Some("stage1-broken")
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn perf_settings_panel_keeps_preset_changes_visible_when_short() {
        // Many unchanged watched keys ahead of the one the preset changes:
        // a short panel must still show the change, not hide it in "+N more".
        let (root, mut app) = perf_app("perf-settings-priority");
        let tail = app.perf.current.pop().expect("fixture has ContactShadows last");
        assert_eq!(tail.name, "ContactShadows");
        for i in 0..30 {
            app.perf.current.push(crate::perf::CurrentSetting {
                group: "/graphics/advanced".to_string(),
                name: format!("Filler{i:02}"),
                value: serde_json::json!("Medium"),
            });
        }
        app.perf.current.push(tail);
        let text = render_text(&app, 120, 30);
        assert!(text.contains("ContactShadows"), "changed key hidden by truncation");
        assert!(text.contains("true → false"), "pending change arrow missing");
        assert!(text.contains("more"), "truncation marker missing");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn perf_apply_and_rollback_refuse_while_the_game_is_running() {
        let (root, mut app) = perf_app("perf-locked");
        app.game_pid = Some(424242);
        app.game_started = Some(std::time::Instant::now());
        app.game_mode = "MODDED".to_string();
        app.game_alive_stub = Some(true);
        app.game_pgrep_stub = Some(None);
        let text = render_text(&app, 120, 40);
        assert!(
            text.contains("game running — presets locked"),
            "locked banner missing from the PERF header"
        );
        handle_key(&mut app, key(KeyCode::Char('a')));
        assert!(
            app.confirm.is_none(),
            "apply must be refused while the tracked session is alive"
        );
        assert!(app.job.is_none(), "a refused apply must spawn no job");
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(toast.contains("presets locked"), "locked toast missing: {toast:?}");
        app.toast = None;
        handle_key(&mut app, key(KeyCode::Char('b')));
        assert!(
            app.confirm.is_none(),
            "rollback must be refused while the tracked session is alive"
        );
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert!(toast.contains("presets locked"), "rollback locked toast missing: {toast:?}");

        // an external pgrep session (launched outside the TUI) locks presets too
        let (root2, mut app2) = perf_app("perf-locked-pgrep");
        app2.game_pgrep_stub = Some(Some(626262));
        handle_key(&mut app2, key(KeyCode::Char('a')));
        assert!(app2.confirm.is_none(), "external game session blocks apply");
        assert_eq!(app2.game_pid, Some(626262), "external game adopted");

        // the state file's game_running is a scan-time snapshot: once the
        // game is gone (no session, pgrep finds nothing) it must not lock
        let (root3, mut app3) = perf_app("perf-stale-state");
        app3.perf.game_running = true;
        app3.game_pgrep_stub = Some(None);
        let text = render_text(&app3, 120, 40);
        assert!(
            !text.contains("presets locked"),
            "a stale game_running snapshot must not show the locked banner"
        );
        handle_key(&mut app3, key(KeyCode::Char('b')));
        assert!(
            matches!(app3.confirm, Some(ConfirmAction::PerfRollback)),
            "a stale game_running snapshot must not block rollback"
        );

        let _ = std::fs::remove_dir_all(&root);
        let _ = std::fs::remove_dir_all(&root2);
        let _ = std::fs::remove_dir_all(&root3);
    }

    fn write_perf_job_stub(root: &PathBuf) {
        std::fs::create_dir_all(root.join("tools")).unwrap();
        std::fs::write(
            root.join("tools/perf_bench.py"),
            r#"import json, pathlib, sys
pathlib.Path("perf_argv.txt").write_text("\n".join(sys.argv))
state = pathlib.Path("out/perf/state.json")
args = sys.argv[1:]
if args and args[0] == "apply" and state.is_file():
    data = json.loads(state.read_text())
    data["active_preset"] = args[1]
    state.write_text(json.dumps(data))
print("stub perf ok")
"#,
        )
        .unwrap();
    }

    #[test]
    fn perf_confirm_apply_and_rollback_spawn_the_tool_and_reload_state() {
        let root = temp_root("perf-job");
        write_perf_job_stub(&root);
        std::fs::create_dir_all(root.join("out/perf")).unwrap();
        std::fs::write(root.join("out/perf/state.json"), perf_state_json()).unwrap();
        let mut app = App::new(root.clone(), None);
        app.tab = Tab::Perf;
        app.perf_selected = 0;

        assert_eq!(
            ConfirmAction::PerfApply {
                id: "stage0-balanced".into(),
                label: "Stage 0 · balanced".into()
            }
            .title(),
            "APPLY PRESET Stage 0 · balanced"
        );
        assert_eq!(ConfirmAction::PerfRollback.title(), "ROLLBACK GAME SETTINGS");

        handle_key(&mut app, key(KeyCode::Char('a')));
        assert!(
            matches!(app.confirm, Some(ConfirmAction::PerfApply { .. })),
            "a opens the apply confirm for the selected preset"
        );
        let body = render_text(&app, 120, 40);
        assert!(body.contains("The game must be closed"), "apply copy missing closed note");
        assert!(
            body.contains("backs up") && body.contains("UserSettings.json"),
            "apply copy missing backup note"
        );
        handle_key(&mut app, key(KeyCode::Char('y')));
        assert_eq!(app.job.as_ref().map(|j| j.kind), Some(JobKind::Perf));
        assert!(app.overlay.is_none(), "perf jobs do not pop the console overlay");
        wait_job(&mut app);
        let argv = std::fs::read_to_string(root.join("perf_argv.txt")).unwrap_or_default();
        let argv: Vec<&str> = argv.lines().collect();
        assert_eq!(
            argv,
            vec!["tools/perf_bench.py", "apply", "stage0-balanced", "--yes"],
            "apply argv must be exactly tools/perf_bench.py apply <id> --yes"
        );
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert_eq!(toast, "✓ perf apply stage0-balanced");
        assert_eq!(
            app.perf.active_preset.as_deref(),
            Some("stage0-balanced"),
            "a successful apply reloads the state.json written by the tool"
        );

        handle_key(&mut app, key(KeyCode::Char('b')));
        assert!(matches!(app.confirm, Some(ConfirmAction::PerfRollback)));
        let body = render_text(&app, 120, 40);
        assert!(body.contains("The game must be closed"), "rollback copy missing closed note");
        assert!(
            body.contains("backup") && body.contains("UserSettings.json"),
            "rollback copy missing backup note"
        );
        handle_key(&mut app, key(KeyCode::Char('y')));
        assert_eq!(app.job.as_ref().map(|j| j.kind), Some(JobKind::Perf));
        wait_job(&mut app);
        let argv = std::fs::read_to_string(root.join("perf_argv.txt")).unwrap_or_default();
        let argv: Vec<&str> = argv.lines().collect();
        assert_eq!(argv, vec!["tools/perf_bench.py", "rollback"]);
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert_eq!(toast, "✓ perf rollback");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn perf_job_completion_reloads_and_reports_refusals() {
        let (root, mut app) = perf_app("perf-poll");
        let updated = perf_state_json()
            .replace("\"active_preset\": null", "\"active_preset\": \"stage0-balanced\"");
        std::fs::write(root.join("out/perf/state.json"), updated).unwrap();
        app.job = Some(finished_job(JobKind::Perf, 0));
        app.poll_job();
        assert_eq!(app.perf.active_preset.as_deref(), Some("stage0-balanced"));
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert_eq!(toast, "✓ fixture job");

        app.job = Some(finished_job(JobKind::Perf, 2));
        app.poll_job();
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert_eq!(toast, "refused: game running or preset invalid — see c");

        app.job = Some(finished_job(JobKind::Perf, 1));
        app.poll_job();
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert_eq!(toast, "✗ fixture job failed (exit 1)");
        let _ = std::fs::remove_dir_all(&root);
    }

    fn write_perf_state_stub(root: &PathBuf) {
        std::fs::create_dir_all(root.join("tools")).unwrap();
        std::fs::write(
            root.join("tools/perf_bench.py"),
            r#"import pathlib, sys
pathlib.Path("perf_argv.txt").write_text("\n".join(sys.argv))
out = pathlib.Path("out/perf/state.json")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text('{"schema":"macwall.perf.state.v1","current":[],"presets":[],"runs":[],"fit":null}')
print("stub state ok")
"#,
        )
        .unwrap();
    }

    #[test]
    fn perf_tab_auto_scans_on_first_visit_and_r_rescans() {
        let root = temp_root("perf-auto");
        write_perf_state_stub(&root);
        let mut app = App::new(root.clone(), None);
        assert!(!app.perf.loaded);
        assert_eq!(app.perf.mtime, None);
        handle_key(&mut app, key(KeyCode::Char('4')));
        assert_eq!(app.tab, Tab::Perf);
        assert_eq!(
            app.job.as_ref().map(|j| j.kind),
            Some(JobKind::Perf),
            "entering PERF with no state.json auto-runs the state job"
        );
        wait_job(&mut app);
        assert!(app.perf.loaded, "auto scan reloads the freshly written state");
        let argv = std::fs::read_to_string(root.join("perf_argv.txt")).unwrap_or_default();
        let argv: Vec<&str> = argv.lines().collect();
        assert_eq!(argv, vec!["tools/perf_bench.py", "state"]);
        let toast = app.toast.as_ref().map(|t| t.text.clone()).unwrap_or_default();
        assert_eq!(toast, "✓ perf state");

        // re-entering PERF never auto-scans a second time
        app.job = None;
        handle_key(&mut app, key(KeyCode::Char('1')));
        assert_eq!(app.tab, Tab::Overview);
        handle_key(&mut app, key(KeyCode::Char('4')));
        assert_eq!(app.tab, Tab::Perf);
        assert!(app.job.is_none(), "auto scan runs only once per session");

        // a state file left by an earlier session is rescanned on the first
        // visit too: the game rewrites settings and adds runs on its own
        let mut app_b = App::new(root.clone(), None);
        assert!(app_b.perf.loaded, "state written by the first scan");
        handle_key(&mut app_b, key(KeyCode::Char('4')));
        assert_eq!(
            app_b.job.as_ref().map(|j| j.kind),
            Some(JobKind::Perf),
            "first PERF visit rescans an existing state file"
        );
        wait_job(&mut app_b);

        // r rescans explicitly without a confirm
        handle_key(&mut app, key(KeyCode::Char('r')));
        assert_eq!(app.job.as_ref().map(|j| j.kind), Some(JobKind::Perf));
        assert!(app.confirm.is_none(), "rescan needs no confirmation");
        wait_job(&mut app);
        let _ = std::fs::remove_dir_all(&root);
    }

}
