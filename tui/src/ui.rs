use ratatui::layout::{Constraint, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span, Text};
use ratatui::widgets::{Block, Borders, Clear, Paragraph};
use ratatui::Frame;

use crate::app::{
    mod_is_loaded, AdultFilter, App, ConfirmAction, HitAction, NexusDisplayRow, NexusScope,
    NexusSection, Overlay, ScrollBarInfo, ScrollPane, Tab, ToastKind,
};
use crate::model::{ModEntry, StatusKind};
use crate::nexus::{
    manifest_match_entry, match_catalog_for_entry, ModFile, NexusMod, ReqStatus, Tier,
};
use crate::theme::*;
use crate::util::*;
use crate::perf::{
    date_full, date_short, fit_line, fmt_fps, fmt_ms, fmt_ms_compact, pending_change, run_codes,
    val_text, Preset, Run,
};

// ------------------------------------------------------------------ helpers

fn s(text: impl Into<String>, style: Style) -> Span<'static> {
    Span::styled(text.into(), style)
}

fn spans_width(spans: &[Span]) -> usize {
    spans.iter().map(|sp| sp.content.chars().count()).sum()
}

// ------------------------------------------------------------ centreing math

/// Horizontal centre of a `w`-cell item inside `inner_w` cells starting at `x0`.
/// Integer floor: the left margin equals the right margin, or is one column
/// smaller when the slack is odd — the single rule for every centred line.
fn center_x(x0: u16, inner_w: u16, w: u16) -> u16 {
    x0 + inner_w.saturating_sub(w) / 2
}

/// Total width of a row of items separated by `gap` cells.
fn row_width(widths: &[u16], gap: u16) -> u16 {
    let sum = widths.iter().fold(0u16, |acc, w| acc.saturating_add(*w));
    sum.saturating_add(gap.saturating_mul(widths.len().saturating_sub(1) as u16))
}

/// Left column of a centred row of items with `gap` cells between them.
fn centered_row_x(x0: u16, inner_w: u16, widths: &[u16], gap: u16) -> u16 {
    center_x(x0, inner_w, row_width(widths, gap))
}

/// Render one composed line centred in `[x0, x0 + inner_w)` by `center_x`.
fn draw_centered_line(f: &mut Frame, x0: u16, y: u16, inner_w: u16, spans: Vec<Span<'static>>) {
    if inner_w == 0 || spans.is_empty() {
        return;
    }
    let w = (spans_width(&spans) as u16).min(inner_w);
    let x = center_x(x0, inner_w, w);
    para(f, Rect::new(x, y, w, 1), vec![Line::from(spans)]);
}
/// Two-cell row: `left` flush left, `right` flush right, at least one space
/// between. When the row is too narrow the right cell is ellipsized to fit; if
/// even two columns do not remain it is dropped.
fn row_left_right(
    left: Vec<Span<'static>>,
    right: Vec<Span<'static>>,
    width: usize,
) -> Line<'static> {
    if right.is_empty() {
        return Line::from(left);
    }
    let lw = spans_width(&left);
    let rw = spans_width(&right);
    if lw + rw + 1 <= width {
        return row_split(left, right, width);
    }
    let budget = width.saturating_sub(lw + 1);
    if budget < 2 {
        return Line::from(left);
    }
    let style = right[0].style;
    let text: String = right.iter().map(|sp| sp.content.as_ref()).collect();
    let mut spans = left;
    spans.push(s(" ", Style::default()));
    spans.push(s(fit(&text, budget), style));
    Line::from(spans)
}

/// Split `area` into two columns separated by a 2-cell gap; `left_pct` is the
/// left column share (50/50 for MODS, 55/45 for NEXUS). Widths are computed so
/// the right column ends exactly on the page's right edge.
fn two_cols(area: Rect, left_pct: u16) -> (Rect, Rect) {
    let avail = area.width.saturating_sub(2);
    let lw = ((avail as u32 * left_pct as u32) / 100) as u16;
    let rw = avail.saturating_sub(lw);
    (
        Rect::new(area.x, area.y, lw, area.height),
        Rect::new(area.x + lw + 2, area.y, rw, area.height),
    )
}

/// Split `area` into `n` equal-width columns with 2-cell gaps, centred as a row.
fn equal_cols(area: Rect, n: u16) -> Vec<Rect> {
    if n == 0 || area.width == 0 {
        return Vec::new();
    }
    let gap = 2u16;
    let needed = gap.saturating_mul(n - 1);
    if area.width <= needed {
        return Vec::new();
    }
    let col_w = (area.width - needed) / n;
    if col_w == 0 {
        return Vec::new();
    }
    let widths = vec![col_w; n as usize];
    let total = row_width(&widths, gap);
    let x0 = center_x(area.x, area.width, total);
    (0..n)
        .map(|i| Rect::new(x0 + i * (col_w + gap), area.y, col_w, area.height))
        .collect()
}

fn row_split(left: Vec<Span<'static>>, right: Vec<Span<'static>>, width: usize) -> Line<'static> {
    let lw = spans_width(&left);
    let rw = spans_width(&right);
    let gap = width.saturating_sub(lw + rw).max(1);
    let mut spans = left;
    spans.push(s(" ".repeat(gap), Style::default()));
    spans.extend(right);
    Line::from(spans)
}

/// Bracketed key hint: dim brackets, yellow key.
fn key_spans(key: &str) -> Vec<Span<'static>> {
    vec![
        s("[", fg(FAINT)),
        s(key, fg(YELLOW)),
        s("]", fg(FAINT)),
    ]
}

/// Short coloured-foreground status tag (no background, no bold).
fn tag(text: impl Into<String>, color: Color) -> Span<'static> {
    Span::styled(text.into(), Style::default().fg(color))
}

fn status_color(kind: StatusKind) -> Color {
    match kind {
        StatusKind::Installed => GREEN,
        StatusKind::Deferred => VIOLET,
    }
}

fn status_glyph(kind: StatusKind) -> &'static str {
    match kind {
        StatusKind::Installed => "●",
        StatusKind::Deferred => "◇",
    }
}

fn tier_color(tier: Tier) -> Color {
    match tier {
        Tier::DropIn => GREEN,
        Tier::PortedStack => CYAN,
        Tier::NeedsDep => VIOLET,
        Tier::FitOld => AMBER,
        Tier::NeedsBump => AMBER,
        Tier::KnownIssue => RED,
        Tier::NeedsPort => MAGENTA,
        Tier::Unknown => DIM,
    }
}

/// One right-pane action-bar token: `enabled: false` renders the whole token
/// (key included) FAINT and registers no hit rect, so a greyed key is ignored.
struct BarItem {
    key: &'static str,
    enabled: bool,
    action: HitAction,
}

/// MODS action-bar labels, widest first: add · remove · versions · on nexus.
const MODS_BAR_LADDER: &[(&[&str], &str)] = &[
    (&[" add · next boot", " remove · next boot", " versions", " on nexus"], "   "),
    (&[" add · next boot", " remove · next boot", " versions", " on nexus"], " "),
    (&[" add · next boot", " remove · next boot", " ver", " nexus"], " "),
    (&[" add", " remove", " versions", " nexus"], " "),
    (&[" add", " remove", " ver", " nexus"], " "),
    (&[" add", " remove", "", " nexus"], " "),
    (&["", "", "", ""], " "),
];

/// NEXUS action-bar labels, widest first: open · versions · mods.
const NEXUS_BAR_LADDER: &[(&[&str], &str)] = &[
    (&[" open", " versions", " mods"], "   "),
    (&[" open", " versions", " mods"], " "),
    (&[" open", " ver", " mods"], " "),
    (&[" open", " ver", ""], " "),
    (&["", " ver", ""], " "),
    (&["", "", ""], " "),
];

/// Draw a right-pane action bar of `[key] label` tokens. `ladder` lists label
/// sets widest-first with their separator: the first that fits the card wins,
/// so labels compact gracefully instead of clipping.
fn draw_action_bar(
    f: &mut Frame,
    app: &App,
    inner: Rect,
    ay: u16,
    items: &[BarItem],
    ladder: &[(&[&str], &str)],
) {
    let inner_w = inner.width as usize;
    let token_w = |key: &str, label: &str| key.chars().count() + 2 + label.chars().count();
    let Some((labels, sep)) = ladder.iter().find(|(labels, sep)| {
        labels.len() == items.len()
            && labels
                .iter()
                .enumerate()
                .map(|(i, l)| token_w(items[i].key, l))
                .sum::<usize>()
                + sep.chars().count() * items.len().saturating_sub(1)
                <= inner_w
    }) else {
        return;
    };
    let sep_w = sep.chars().count() as u16;
    let mut x = inner.x;
    for (i, item) in items.iter().enumerate() {
        if i > 0 {
            x += sep_w;
        }
        let label = labels.get(i).copied().unwrap_or("");
        let tw = token_w(item.key, label) as u16;
        let rect = Rect::new(x, ay, tw, 1);
        let hover = item.enabled && app.hovered(rect);
        if item.enabled {
            app.add_hit(rect, item.action);
        }
        let (bracket, key_col, label_col) = if !item.enabled {
            (FAINT, FAINT, FAINT)
        } else if hover {
            (YELLOW, YELLOW, YELLOW)
        } else {
            (FAINT, YELLOW, DIM)
        };
        para(
            f,
            rect,
            vec![Line::from(vec![
                s("[", fg(bracket)),
                s(item.key, fg(key_col)),
                s("]", fg(bracket)),
                s(label, fg(label_col)),
            ])],
        );
        x += tw;
    }
}

/// Centred page container: max width 128, side margins scaled to the terminal.
fn page_rect(area: Rect) -> Rect {
    let max_w = 128u16;
    let margin_x: u16 = 0;
    let w = area.width.saturating_sub(margin_x * 2).min(max_w);
    let x = area.x + (area.width - w) / 2;
    let pad_y: u16 = if area.height >= 28 { 1 } else { 0 };
    let h = area.height.saturating_sub(pad_y * 2);
    Rect::new(x, area.y + pad_y, w, h)
}

/// Thin single-line bordered card on the terminal default background.
/// Horizontal padding of one column; content starts on the first inner row.
fn panel(f: &mut Frame, area: Rect, title: &str, active: bool) -> Rect {
    if area.width < 2 || area.height < 2 {
        return area;
    }
    let border = if active { BORDER_HI } else { BORDER };
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(border))
        .style(Style::default().fg(TEXT))
        .title(Line::from(Span::styled(
            format!(" {title} "),
            Style::default().fg(DIM),
        )));
    let inner = block.inner(area);
    f.render_widget(block, area);
    if inner.width > 2 {
        Rect::new(inner.x + 1, inner.y, inner.width - 2, inner.height)
    } else {
        inner
    }
}

fn para(f: &mut Frame, area: Rect, lines: Vec<Line<'static>>) {
    if area.width == 0 || area.height == 0 {
        return;
    }
    f.render_widget(
        Paragraph::new(Text::from(lines)).style(Style::default().fg(TEXT)),
        area,
    );
}

fn para_clipped(f: &mut Frame, area: Rect, mut lines: Vec<Line<'static>>) {
    lines.truncate(area.height as usize);
    para(f, area, lines);
}

fn section(label: &str) -> Line<'static> {
    Line::from(Span::styled(label.to_string(), Style::default().fg(DIM)))
}

fn panel_scroll(
    f: &mut Frame,
    app: &App,
    pane: ScrollPane,
    area: Rect,
    total: usize,
    start: usize,
    visible: usize,
) {
    if area.width == 0 || area.height == 0 || total <= visible {
        return;
    }
    let track_h = area.height as usize;
    let thumb_h = ((visible as f32 / total as f32) * track_h as f32).ceil().max(1.0) as usize;
    let thumb_h = thumb_h.min(track_h);
    let max_start = total.saturating_sub(visible);
    let pos = if max_start == 0 {
        0
    } else {
        ((start as f32 / max_start as f32) * (track_h - thumb_h) as f32).round() as usize
    };
    // register the grab zone (whole track) and glow the thumb under the
    // pointer or while this pane's bar is being dragged
    app.scrollbar_rects.borrow_mut().push(ScrollBarInfo {
        pane,
        track: area,
        total,
        visible,
    });
    let hot = app.scroll_drag.map(|d| d.info.pane) == Some(pane)
        || app
            .mouse
            .map(|(x, y)| {
                x >= area.x && x < area.x + area.width && y >= area.y && y < area.y + area.height
            })
            .unwrap_or(false);
    let thumb_col = if hot { YELLOW } else { BORDER_HI };
    let mut lines: Vec<Line<'static>> = Vec::with_capacity(track_h);
    for i in 0..track_h {
        if i >= pos && i < pos + thumb_h {
            lines.push(Line::from(s("█", fg(thumb_col))));
        } else {
            lines.push(Line::from(s("│", fg(BORDER))));
        }
    }
    para(f, area, lines);
}

fn visible_window(selected: usize, len: usize, height: usize) -> usize {
    if len <= height || height == 0 {
        return 0;
    }
    let half = height / 2;
    selected.saturating_sub(half).min(len - height)
}

fn hard_wrap(text: &str, width: usize) -> Vec<String> {
    let width = width.max(1);
    let chars: Vec<char> = text.chars().collect();
    if chars.is_empty() {
        return vec![String::new()];
    }
    chars
        .chunks(width)
        .map(|c| c.iter().collect::<String>())
        .collect()
}

/// feedback. Coordinates are absolute buffer cells.
struct Lb<'a> {
    app: &'a App,
    x: u16,
    y: u16,
    x0: u16,
    spans: Vec<Span<'static>>,
}

impl<'a> Lb<'a> {
    fn new(app: &'a App, x: u16, y: u16) -> Self {
        Self {
            app,
            x,
            y,
            x0: x,
            spans: Vec::new(),
        }
    }
    fn width(&self) -> u16 {
        self.x - self.x0
    }
    fn text(mut self, text: impl Into<String>, style: Style) -> Self {
        let t: String = text.into();
        self.x += t.chars().count() as u16;
        self.spans.push(Span::styled(t, style));
        self
    }
    fn span(mut self, span: Span<'static>) -> Self {
        self.x += span.content.chars().count() as u16;
        self.spans.push(span);
        self
    }
    /// Clickable token: `base` style normally, `hover` when the pointer is over
    /// the token. Registers the hit rect.
    fn hit(mut self, text: impl Into<String>, base: Style, hover: Style, action: HitAction) -> Self {
        let t: String = text.into();
        let w = t.chars().count() as u16;
        let rect = Rect::new(self.x, self.y, w, 1);
        let style = if self.app.hovered(rect) { hover } else { base };
        self.app.add_hit(rect, action);
        self.x += w;
        self.spans.push(Span::styled(t, style));
        self
    }
    fn line(self) -> Line<'static> {
        Line::from(self.spans)
    }
}


fn add_outside_hits(app: &App, area: Rect, outer: Rect, action: HitAction) {
    if outer.y > area.y {
        app.add_hit(Rect::new(area.x, area.y, area.width, outer.y - area.y), action);
    }
    let bottom = outer.y + outer.height;
    let area_bottom = area.y + area.height;
    if bottom < area_bottom {
        app.add_hit(Rect::new(area.x, bottom, area.width, area_bottom - bottom), action);
    }
    if outer.x > area.x {
        app.add_hit(Rect::new(area.x, outer.y, outer.x - area.x, outer.height), action);
    }
    let right = outer.x + outer.width;
    let area_right = area.x + area.width;
    if right < area_right {
        app.add_hit(Rect::new(right, outer.y, area_right - right, outer.height), action);
    }
}


// --------------------------------------------------------------------- hero

#[derive(Clone, Copy)]
struct Hint {
    key: &'static str,
    label: &'static str,
    action: Option<HitAction>,
}

fn hints_for(tab: Tab) -> Vec<Hint> {
    match tab {
        Tab::Hero => vec![
            Hint { key: "enter", label: "open", action: Some(HitAction::Enter) },
            Hint { key: "←→", label: "focus", action: None },
            Hint { key: "m", label: "launch modded", action: Some(HitAction::Key('m')) },
            Hint { key: "n", label: "launch vanilla", action: Some(HitAction::Key('n')) },
            Hint { key: "e", label: "args", action: Some(HitAction::EditArgs) },
            Hint { key: "?", label: "help", action: Some(HitAction::Key('?')) },
            Hint { key: "q", label: "quit", action: Some(HitAction::Key('q')) },
        ],
        Tab::Overview => vec![
            Hint { key: "m", label: "modded", action: Some(HitAction::Key('m')) },
            Hint { key: "n", label: "vanilla", action: Some(HitAction::Key('n')) },
            Hint { key: "p", label: "preflight", action: Some(HitAction::Key('p')) },
            Hint { key: "v", label: "verify", action: Some(HitAction::Key('v')) },
            Hint { key: "r", label: "reload", action: Some(HitAction::Key('r')) },
            Hint { key: "esc", label: "hero", action: Some(HitAction::Esc) },
            Hint { key: "?", label: "help", action: Some(HitAction::Key('?')) },
            Hint { key: "q", label: "quit", action: Some(HitAction::Key('q')) },
        ],
        // MODS and NEXUS carry their actions in the right-pane action bar, so
        // the footer keeps only the global keys (a running job swaps in the
        // spinner + `[c] console` row in draw_footer).
        Tab::Mods | Tab::Nexus => vec![
            Hint { key: "esc", label: "hero", action: Some(HitAction::Esc) },
            Hint { key: "?", label: "help", action: Some(HitAction::Key('?')) },
            Hint { key: "q", label: "quit", action: Some(HitAction::Key('q')) },
        ],
        Tab::Perf => vec![
            Hint { key: "↑↓", label: "preset", action: None },
            Hint { key: "a", label: "apply", action: Some(HitAction::Key('a')) },
            Hint { key: "b", label: "rollback", action: Some(HitAction::Key('b')) },
            Hint { key: "r", label: "rescan", action: Some(HitAction::Key('r')) },
            Hint { key: "esc", label: "hero", action: Some(HitAction::Esc) },
            Hint { key: "?", label: "help", action: Some(HitAction::Key('?')) },
            Hint { key: "q", label: "quit", action: Some(HitAction::Key('q')) },
        ],
    }
}

fn hint_width(h: &Hint) -> usize {
    h.key.chars().count() + 2 + 1 + h.label.chars().count()
}

fn hint_priority(key: &str) -> u8 {
    match key {
        "q" => 100,
        "?" => 95,
        "enter" => 90,
        "m" | "n" => 85,
        "p" | "r" => 70,
        "e" | "v" => 60,
        "esc" => 40,
        "tab" | "1-4" => 35,
        _ => 10,
    }
}

/// Centred footer dock: clickable keycap hints with priority-aware dropping.
/// The row is centred by `center_x`; the least important hint goes first when
/// the terminal is narrow.
fn draw_hints(f: &mut Frame, app: &App, area: Rect, hints: &[Hint]) {
    let width = area.width as usize;
    let mut chosen: Vec<Hint> = hints.to_vec();
    loop {
        let total: usize = chosen
            .iter()
            .enumerate()
            .map(|(i, h)| hint_width(h) + if i > 0 { 2 } else { 0 })
            .sum();
        if total + 2 <= width || chosen.len() <= 1 {
            break;
        }
        if let Some((idx, _)) = chosen
            .iter()
            .enumerate()
            .min_by_key(|(_, h)| hint_priority(h.key))
        {
            chosen.remove(idx);
        } else {
            break;
        }
    }
    let total: usize = chosen
        .iter()
        .enumerate()
        .map(|(i, h)| hint_width(h) + if i > 0 { 2 } else { 0 })
        .sum();
    if total + 2 > width || chosen.is_empty() {
        return;
    }
    let x0 = center_x(area.x, area.width, total as u16);
    let mut x = x0;
    let mut spans: Vec<Span<'static>> = Vec::new();
    for (i, h) in chosen.iter().enumerate() {
        if i > 0 {
            spans.push(s("  ", Style::default()));
            x += 2;
        }
        let w = hint_width(h) as u16;
        let rect = Rect::new(x, area.y, w, 1);
        if let Some(a) = h.action {
            app.add_hit(rect, a);
        }
        let hover = h.action.is_some() && app.hovered(rect);
        let bracket = if hover { YELLOW } else { FAINT };
        spans.push(s("[", fg(bracket)));
        spans.push(s(h.key, fg(YELLOW)));
        spans.push(s("]", fg(bracket)));
        spans.push(s(
            format!(" {}", h.label),
            if hover { fg(TEXT) } else { fg(DIM) },
        ));
        x += w;
    }
    para(f, Rect::new(x0, area.y, total as u16, 1), vec![Line::from(spans)]);
}

fn launch_elapsed(app: &App) -> Option<u64> {
    app.game_pid.map(|_| {
        app.game_started
            .map(|t| t.elapsed().as_secs())
            .unwrap_or(0)
    })
}

/// Hero: centred wordmark, destination cards, launch buttons, then optional
/// args / command preview / readiness / recent-runs rows while there is room.
fn draw_hero_screen(f: &mut Frame, app: &App, area: Rect) {
    let page = page_rect(area);
    if page.width < 40 || page.height < 12 {
        draw_tiny(f, app, area);
        return;
    }
    let footer_y = page.y + page.height - 1;
    let content_top = page.y;
    let avail_h = footer_y.saturating_sub(content_top) as usize;

    // --- destination cards (3) ---
    let tabs = Tab::all();
    let spacing: u16 = 2;
    let count = tabs.len() as u16;
    let avail_w = page.width.saturating_sub(2);
    let card_w = ((avail_w.saturating_sub(spacing * (count.saturating_sub(1)))) / count)
        .clamp(16, 28);
    let cards_x = centered_row_x(page.x, page.width, &[card_w; 4], spacing);
    let glyphs = ["◉", "▤", "◈", "▲"];
    let descs = [
        "system dossier",
        "manifest + admission",
        "expandability",
        "presets + runs",
    ];

    // --- launch strip content ---
    let args_text = if app.launch.args.is_empty() {
        "(none)".to_string()
    } else {
        app.launch.args.clone()
    };
    let readiness = readiness_checks(app);
    let launch_secs = launch_elapsed(app);
    let cmd_preview = format!(
        "modded  {}   vanilla  {}",
        app.launch_command_preview(0),
        app.launch_command_preview(1)
    );
    let recent = &app.repo.verdicts;

    // --- vertical plan: fixed core, then optional rows while there is room ---
    // core = wordmark 3 + gap 1 + cards 4 + gap 1 + launch buttons 1
    const CORE_H: usize = 10;
    let mut planned: Vec<(HeroRowKind, usize)> = Vec::new();
    let mut used = CORE_H;
    for kind in [HeroRowKind::Args, HeroRowKind::Cmd, HeroRowKind::Readiness] {
        if used + 2 <= avail_h {
            used += 2; // gap + one row
            planned.push((kind, 1));
        }
    }
    if !recent.is_empty() {
        let left = avail_h.saturating_sub(used + 1); // after the gap before the block
        if left >= 3 {
            let runs = (left - 2).min(recent.len()).min(4);
            if runs >= 1 {
                let rows = 2 + runs; // header + rule + up to 4 run rows
                used += 1 + rows;
                planned.push((HeroRowKind::Recent, rows));
            }
        }
    }
    let top = content_top + (avail_h.saturating_sub(used) / 2) as u16;

    // --- wordmark block (3 rows, computed centres) ---
    let rule_w = header_rule_width(page.width);
    draw_centered_line(
        f,
        page.x,
        top,
        page.width,
        vec![s("M A C W A L L", bold(YELLOW))],
    );
    draw_centered_line(
        f,
        page.x,
        top + 1,
        page.width,
        vec![s("─".repeat(rule_w as usize), fg(BORDER))],
    );
    draw_centered_line(
        f,
        page.x,
        top + 2,
        page.width,
        vec![s("epic 2.5 — macos toolkit", fg(FAINT))],
    );

    // --- destination cards (fixed 4 rows; hover/focus is colour-only) ---
    let cards_y = top + 4;
    for (i, tab) in tabs.iter().enumerate() {
        let rect = Rect::new(cards_x + i as u16 * (card_w + spacing), cards_y, card_w, 4);
        let focused = app.hero_focus == i;
        let hovered = app.hovered(rect);
        let active = focused || hovered;
        let block = Block::default()
            .borders(Borders::ALL)
            .border_style(Style::default().fg(if active { YELLOW } else { BORDER }));
        let inner = block.inner(rect);
        f.render_widget(block, rect);
        app.add_hit(rect, HitAction::Tab(*tab));
        if inner.width == 0 || inner.height < 2 {
            continue;
        }
        let name_line = vec![
            s(
                if active { "▸ " } else { "  " },
                if active { fg(YELLOW) } else { Style::default() },
            ),
            s(
                format!("{} ", glyphs[i]),
                if active { fg(TEXT) } else { fg(DIM) },
            ),
            s(
                tab.label(),
                if active {
                    Style::default().fg(TEXT).add_modifier(Modifier::BOLD)
                } else {
                    fg(DIM)
                },
            ),
        ];
        draw_centered_line(f, inner.x, inner.y, inner.width, name_line);
        draw_centered_line(
            f,
            inner.x,
            inner.y + 1,
            inner.width,
            vec![s(
                fit(descs[i], inner.width as usize),
                if active { fg(DIM) } else { fg(FAINT) },
            )],
        );
    }

    // --- launch buttons row (computed centre) ---
    let btn_y = top + 9;
    let b1 = "[ ▶ launch modded ]";
    let b2 = "[ ▶ launch vanilla ]";
    let b1w = b1.chars().count() as u16;
    let b2w = b2.chars().count() as u16;
    let btn_gap = 2u16;
    let total_btn = row_width(&[b1w, b2w], btn_gap);
    if total_btn <= page.width {
        let bx = center_x(page.x, page.width, total_btn);
        let r1 = Rect::new(bx, btn_y, b1w, 1);
        let r2 = Rect::new(bx + b1w + btn_gap, btn_y, b2w, 1);
        app.add_hit(r1, HitAction::LaunchModded);
        app.add_hit(r2, HitAction::LaunchVanilla);
        let h1 = app.hovered(r1);
        let h2 = app.hovered(r2);
        let spans = vec![
            s("[", fg(if h1 { YELLOW } else { BORDER_HI })),
            s(
                " ▶ launch modded ",
                Style::default().fg(YELLOW).add_modifier(Modifier::BOLD),
            ),
            s("]", fg(if h1 { YELLOW } else { BORDER_HI })),
            s("  ", Style::default()),
            s("[", fg(if h2 { YELLOW } else { BORDER_HI })),
            s(
                " ▶ launch vanilla ",
                if h2 {
                    Style::default().fg(YELLOW).add_modifier(Modifier::BOLD)
                } else {
                    Style::default().fg(TEXT).add_modifier(Modifier::BOLD)
                },
            ),
            s("]", fg(if h2 { YELLOW } else { BORDER_HI })),
        ];
        para(f, Rect::new(bx, btn_y, total_btn, 1), vec![Line::from(spans)]);
    }

    // --- optional rows ---
    let mut y = top + CORE_H as u16;
    for (kind, rows) in planned {
        let y0 = y + 1; // one blank row between sections
        match kind {
            HeroRowKind::Args => {
                let editing = app.launch.editing;
                let edit_txt = if editing { "[ enter ] save" } else { "[ e ] edit" };
                let edit_w = edit_txt.chars().count() as u16;
                let caret_w = if editing { 1u16 } else { 0 };
                let fixed = 4 + 2 + 2 + edit_w + caret_w; // args + gaps + caret
                let shown = fit(&args_text, page.width.saturating_sub(fixed + 1) as usize);
                let total = fixed + shown.chars().count() as u16;
                let start = center_x(page.x, page.width, total);
                let rect = Rect::new(start, y0, total, 1);
                let hover = app.hovered(rect);
                let mut spans: Vec<Span<'static>> = vec![
                    s("args", fg(DIM)),
                    s("  ", Style::default()),
                    s(shown, Style::default().fg(TEXT)),
                ];
                if editing {
                    spans.push(s("█", fg(YELLOW)));
                }
                spans.push(s("  ", Style::default()));
                spans.push(s(edit_txt, fg(if hover { YELLOW } else { DIM })));
                app.add_hit(rect, HitAction::EditArgs);
                para(f, rect, vec![Line::from(spans)]);
            }
            HeroRowKind::Cmd => {
                let txt = fit(&cmd_preview, page.width.saturating_sub(2) as usize);
                draw_centered_line(f, page.x, y0, page.width, vec![s(txt, fg(FAINT))]);
            }
            HeroRowKind::Readiness => {
                let mut items: Vec<(bool, Vec<Span<'static>>)> = readiness
                    .iter()
                    .map(|(ok, text)| {
                        let col = if *ok { GREEN } else { AMBER };
                        (
                            false,
                            vec![
                                s(if *ok { "✓ " } else { "! " }, fg(col)),
                                s(text.clone(), fg(if *ok { DIM } else { AMBER })),
                            ],
                        )
                    })
                    .collect();
                if let Some(secs) = launch_secs {
                    items.push((true, vec![s(format!("● MODDED {secs}s"), fg(YELLOW))]));
                }
                let row_w = |items: &[(bool, Vec<Span<'static>>)]| -> u16 {
                    let widths: Vec<u16> =
                        items.iter().map(|(_, sp)| spans_width(sp) as u16).collect();
                    row_width(&widths, 2)
                };
                while items.len() > 1 && row_w(&items) > page.width {
                    match items.iter().rposition(|(keep, _)| !*keep) {
                        Some(pos) => {
                            items.remove(pos);
                        }
                        None => break,
                    }
                }
                let mut spans: Vec<Span<'static>> = Vec::new();
                for (i, (_, item)) in items.into_iter().enumerate() {
                    if i > 0 {
                        spans.push(s("  ", Style::default()));
                    }
                    spans.extend(item);
                }
                draw_centered_line(f, page.x, y0, page.width, spans);
            }
            HeroRowKind::Recent => render_recent_runs(f, app, page.x, y0, page.width, rows - 2),
        }
        y += 1 + rows as u16;
    }

    // --- centred footer dock + floating toast (same body row as the pages) ---
    draw_footer(f, app, Rect::new(page.x, footer_y, page.width, 1));
    draw_toast(
        f,
        app,
        Rect::new(page.x, page.y, page.width, page.height.saturating_sub(2)),
    );
}

#[derive(Clone, Copy)]
enum HeroRowKind {
    Args,
    Cmd,
    Readiness,
    Recent,
}

fn readiness_checks(app: &App) -> Vec<(bool, String)> {
    let loaded = app.repo.plugins_present();
    let expected = app.repo.plugins_expected();
    let ok = loaded == expected;
    let stale = app.repo.cache.input_stale;
    vec![
        (app.repo.game_present, "game".to_string()),
        (ok, format!("frameworks {loaded}/{expected}")),
        (app.repo.cache.modded_blob, "scripts".to_string()),
        (
            !stale,
            format!("inputs {}", app.repo.cache.input_fragments),
        ),
    ]
}

/// Recent-runs mini-table (§5): status glyph, tag (left, padded to the widest),
/// duration (right), plugins, relative time (right). Every column is computed —
/// no hand padding — and the whole block is centred by `center_x`.
fn render_recent_runs(f: &mut Frame, app: &App, x0: u16, y: u16, width: u16, max_rows: usize) {
    if max_rows == 0 {
        return;
    }
    let shown: Vec<&crate::model::Verdict> = app.repo.verdicts.iter().take(max_rows).collect();
    if shown.is_empty() {
        return;
    }
    // header `recent runs` with a short thin rule under it, centred
    let hdr = "recent runs";
    let hdr_w = hdr.chars().count() as u16;
    draw_centered_line(f, x0, y, width, vec![s(hdr, fg(DIM))]);
    draw_centered_line(
        f,
        x0,
        y + 1,
        width,
        vec![s("─".repeat(hdr_w as usize), fg(BORDER))],
    );

    // (glyph, glyph colour, tag, duration, plugins, relative time)
    let rows: Vec<(&'static str, Color, String, String, String, String)> = shown
        .iter()
        .map(|v| {
            let (col, glyph) = if v.pass() {
                if v.warnings.is_empty() {
                    (GREEN, "✓")
                } else {
                    (AMBER, "!")
                }
            } else {
                (RED, "✗")
            };
            let dur = v
                .menu_s()
                .or(v.run_s)
                .map(|secs| format!("{secs:.1}s"))
                .unwrap_or_else(|| "—".to_string());
            let plugins = match v.plugins_loaded {
                Some(p) => format!("{p} frameworks"),
                None => "—".to_string(),
            };
            (glyph, col, v.tag_or(), dur, plugins, ago(v.file_mtime))
        })
        .collect();

    let tag_max = rows.iter().map(|r| r.2.chars().count()).max().unwrap_or(0);
    let dur_w = rows.iter().map(|r| r.3.chars().count()).max().unwrap_or(0) as u16;
    let plug_w = rows.iter().map(|r| r.4.chars().count()).max().unwrap_or(0) as u16;
    let time_w = rows.iter().map(|r| r.5.chars().count()).max().unwrap_or(0) as u16;
    let gap = 2u16;
    // glyph + duration + plugins + time + 4 gaps are fixed; the tag column takes
    // whatever is left of the page (fitted with `…` beyond that)
    let fixed = 1 + dur_w + plug_w + time_w + gap * 4;
    let tag_room = width.saturating_sub(2).saturating_sub(fixed).max(4) as usize;
    let tag_w = tag_max.min(tag_room).max(1);
    let block_w = fixed + tag_w as u16;
    let bx = center_x(x0, width, block_w);
    for (i, (glyph, col, tag, dur, plugins, when)) in rows.iter().enumerate() {
        let spans = vec![
            s(*glyph, fg(*col)),
            s("  ", Style::default()),
            s(
                format!("{:<width$}", fit(tag, tag_w), width = tag_w),
                fg(TEXT),
            ),
            s("  ", Style::default()),
            s(format!("{:>width$}", dur, width = dur_w as usize), fg(DIM)),
            s("  ", Style::default()),
            s(
                format!("{:<width$}", plugins, width = plug_w as usize),
                fg(DIM),
            ),
            s("  ", Style::default()),
            s(format!("{:>width$}", when, width = time_w as usize), fg(DIM)),
        ];
        para(
            f,
            Rect::new(bx, y + 2 + i as u16, block_w, 1),
            vec![Line::from(spans)],
        );
    }
}

// ------------------------------------------------------------------- header

/// Letterspaced caps for page titles, matching the hero wordmark spacing
/// (`O V E R V I E W` — one space between letters).
fn letterspaced(title: &str) -> String {
    title
        .chars()
        .map(|c| c.to_string())
        .collect::<Vec<_>>()
        .join(" ")
}

/// Width of the thin rule under the hero wordmark / page title.
fn header_rule_width(page_w: u16) -> u16 {
    page_w.saturating_sub(16).clamp(5, 44)
}

/// Centred DIM subtitle for a page header (live counts, replacing the old
/// `▌ TITLE …` header row content).
fn page_subtitle(app: &App, tab: Tab) -> String {
    match tab {
        Tab::Hero => String::new(),
        Tab::Overview => "system dossier".to_string(),
        Tab::Mods => "manifest · admission gateway".to_string(),
        Tab::Nexus => {
            if app.nexus.catalog.is_none() && app.nexus_loading() {
                "explorer index · loading…".to_string()
            } else {
                let cached = app.nexus.catalog.as_ref().map(|c| c.mods.len()).unwrap_or(0);
                format!(
                    "expandability · {cached} cached · fetched {}",
                    app.nexus_cache_age()
                )
            }
        }
        Tab::Perf => format!(
            "settings presets · {} runs · preset {}",
            app.perf.runs.len(),
            app.perf
                .active_preset
                .clone()
                .unwrap_or_else(|| "custom".to_string())
        ),
    }
}

/// Right-edge status microline: plugin readiness, verified anchors, clock and —
/// when a game session is tracked — the MODDED timer (glyph + elapsed in yellow,
/// rest faint). Truncates from the left so the MODDED indicator and clock
/// survive longest; returns `None` when nothing fits `max_w`.
fn status_microline(app: &App, max_w: u16) -> Option<Vec<Span<'static>>> {
    if max_w == 0 {
        return None;
    }
    let loaded = app.repo.plugins_present();
    let expected = app.repo.plugins_expected();
    let ok = loaded == expected && expected > 0;
    let mut segs: Vec<Vec<Span<'static>>> = vec![
        vec![s(
            format!(
                "{} {loaded}/{expected} frameworks",
                if ok { "●" } else { "✕" }
            ),
            fg(FAINT),
        )],
        vec![s(format!("{} anchors", app.repo.db.verified), fg(FAINT))],
        vec![s(fmt_clock(now_secs(), app.tz), fg(FAINT))],
    ];
    if let Some(secs) = launch_elapsed(app) {
        segs.push(vec![
            s("●", fg(YELLOW)),
            s(" MODDED ", fg(FAINT)),
            s(format!("{secs}s"), fg(YELLOW)),
        ]);
    }
    let seg_sep = 3u16; // " · "
    let total = |segs: &[Vec<Span<'static>>]| -> u16 {
        let widths: Vec<u16> = segs.iter().map(|sp| spans_width(sp) as u16).collect();
        row_width(&widths, seg_sep)
    };
    while !segs.is_empty() && total(&segs) > max_w {
        segs.remove(0);
    }
    if segs.is_empty() {
        return None;
    }
    let mut out: Vec<Span<'static>> = Vec::new();
    for (i, seg) in segs.into_iter().enumerate() {
        if i > 0 {
            out.push(s(" · ", fg(FAINT)));
        }
        out.extend(seg);
    }
    Some(out)
}

/// Slim row under the nav for page-specific live controls that do not belong in
/// the subtitle (MODS status chips). Drawn inside `draw_page_header`.
fn page_slim_row_h(tab: Tab) -> u16 {
    match tab {
        Tab::Mods | Tab::Perf => 1,
        _ => 0,
    }
}

/// Centred slim row of clickable MODS status chips — aligned glyph + count
/// groups (`● 42 · ◇ 3`), the live counts that used to sit in the old
/// `▌ MODS …` header row.
fn draw_mods_status_chips(f: &mut Frame, app: &App, area: Rect) {
    let (inst, deferred) = app.repo.status_counts();
    let chips = [
        (StatusKind::Installed, format!("● {inst}"), GREEN),
        (StatusKind::Deferred, format!("◇ {deferred}"), VIOLET),
    ];
    let widths: Vec<u16> = chips
        .iter()
        .map(|(_, t, _)| t.chars().count() as u16)
        .collect();
    let gap = 3u16; // " · "
    let total = row_width(&widths, gap);
    if total > area.width {
        return;
    }
    let x0 = center_x(area.x, area.width, total);
    let mut x = x0;
    let mut spans: Vec<Span<'static>> = Vec::new();
    for (i, ((kind, txt, col), w)) in chips.iter().zip(widths.iter().copied()).enumerate() {
        if i > 0 {
            spans.push(s(" · ", fg(FAINT)));
            x += gap;
        }
        let rect = Rect::new(x, area.y, w, 1);
        app.add_hit(rect, HitAction::StatusFilter(Some(*kind)));
        let active = app.mods.status_filter == Some(*kind);
        let hover = app.hovered(rect);
        spans.push(s(
            txt.clone(),
            if active {
                bold(YELLOW)
            } else if hover {
                fg(YELLOW)
            } else {
                fg(*col)
            },
        ));
        x += w;
    }
    para(f, Rect::new(x0, area.y, total, 1), vec![Line::from(spans)]);
}

/// Reusable header block for pages 1–4 (replaces the old top tab bar):
/// letterspaced title, thin centred rule, centred subtitle, then the nav row
/// (`‹ hero` at the left edge, numbered section labels centred, status microline
/// at the right edge) with the active label's underline marker row directly
/// beneath it. Pages with extra live controls (MODS status chips) get a slim
/// centred row under the underline. Pages shorter than 26 rows compress
/// title + rule + subtitle onto one row. Returns the body rect left below the
/// header (excluding the footer gap row and the footer row).
fn draw_page_header(f: &mut Frame, app: &App, area: Rect, tab: Tab) -> Rect {
    let compact = area.height < 26;
    let slim_h = page_slim_row_h(tab);
    let header_h: u16 = if compact { 3 + slim_h } else { 5 + slim_h };
    let body = Rect::new(
        area.x,
        area.y + header_h,
        area.width,
        area.height.saturating_sub(header_h + 2),
    );
    if area.width < 24 || area.height < header_h {
        return body;
    }

    let title = letterspaced(tab.label());
    let subtitle = page_subtitle(app, tab);

    let (nav_y, underline_y) = if compact {
        // small title + short rule + subtitle share one centred row
        let rule_w = (area.width / 6).clamp(3, 8);
        let fixed = title.chars().count() as u16 + 2 + rule_w + 2;
        let sub = fit(&subtitle, area.width.saturating_sub(fixed) as usize);
        draw_centered_line(
            f,
            area.x,
            area.y,
            area.width,
            vec![
                s(title, bold(TEXT)),
                s("  ", Style::default()),
                s("─".repeat(rule_w as usize), fg(BORDER)),
                s("  ", Style::default()),
                s(sub, fg(DIM)),
            ],
        );
        (area.y + 1, area.y + 2)
    } else {
        draw_centered_line(f, area.x, area.y, area.width, vec![s(title, bold(TEXT))]);
        let rule_w = header_rule_width(area.width);
        draw_centered_line(
            f,
            area.x,
            area.y + 1,
            area.width,
            vec![s("─".repeat(rule_w as usize), fg(BORDER))],
        );
        // no subtitle directly under the rule: keep that row as breathing
        // space between the separator and the nav (user preference)
        (area.y + 3, area.y + 4)
    };

    // centred section labels with their keys; the active one is yellow + bold
    // and underlined for its exact width
    let labels: Vec<(Tab, String)> = Tab::all()
        .iter()
        .map(|t| (*t, format!("{} {}", t.index() + 1, t.label())))
        .collect();
    let widths: Vec<u16> = labels
        .iter()
        .map(|(_, l)| l.chars().count() as u16)
        .collect();
    let nav_gap = 3u16;
    let nav_w = row_width(&widths, nav_gap);
    let nav_x = center_x(area.x, area.width, nav_w);
    let mut nav_spans: Vec<Span<'static>> = Vec::new();
    let mut nx = nav_x;
    for (i, ((t, label), w)) in labels.iter().zip(widths.iter().copied()).enumerate() {
        let active = *t == tab;
        let rect = Rect::new(nx, nav_y, w, 2); // label row + underline marker row
        app.add_hit(rect, HitAction::Tab(*t));
        let hover = app.hovered(rect);
        if i > 0 {
            nav_spans.push(s("   ", Style::default()));
        }
        nav_spans.push(s(
            label.clone(),
            if active {
                bold(YELLOW)
            } else if hover {
                bold(TEXT).add_modifier(Modifier::UNDERLINED)
            } else {
                fg(DIM)
            },
        ));
        if active {
            para(
                f,
                Rect::new(nx, underline_y, w, 1),
                vec![Line::from(s("─".repeat(w as usize), fg(YELLOW)))],
            );
        }
        nx += w + nav_gap;
    }
    para(
        f,
        Rect::new(nav_x, nav_y, nav_w, 1),
        vec![Line::from(nav_spans)],
    );

    // left edge of the nav row: back to the hero (drop `esc`, then the link)
    let left_room = nav_x.saturating_sub(area.x).saturating_sub(1);
    let link = if left_room >= 10 {
        Some("esc ‹ hero")
    } else if left_room >= 6 {
        Some("‹ hero")
    } else {
        None
    };
    if let Some(link) = link {
        let lw = link.chars().count() as u16;
        let rect = Rect::new(area.x, nav_y, lw, 1);
        // a visible `‹ hero` link jumps straight to the hero screen (the `esc`
        // KEY keeps its own semantics: clear an active query first, then hero)
        app.add_hit(rect, HitAction::Tab(Tab::Hero));
        let hover = app.hovered(rect);
        para(
            f,
            rect,
            vec![Line::from(s(
                link,
                if hover {
                    fg(TEXT).add_modifier(Modifier::UNDERLINED)
                } else {
                    fg(FAINT)
                },
            ))],
        );
    }

    // right edge of the nav row: status microline, dropped first when narrow
    let nav_end = nav_x + nav_w;
    let right_edge = area.x + area.width;
    let right_room = right_edge.saturating_sub(nav_end + 2);
    if let Some(spans) = status_microline(app, right_room) {
        let w = spans_width(&spans) as u16;
        let rx = right_edge.saturating_sub(w);
        if rx >= nav_end + 2 {
            para(f, Rect::new(rx, nav_y, w, 1), vec![Line::from(spans)]);
        }
    }

    if slim_h > 0 {
        let row = Rect::new(area.x, underline_y + 1, area.width, 1);
        match tab {
            Tab::Mods => draw_mods_status_chips(f, app, row),
            Tab::Perf => draw_perf_status(f, app, row),
            _ => {}
        }
    }

    body
}

// --------------------------------------------------------------------- draw

pub fn draw(f: &mut Frame, app: &App) {
    let area = f.area();
    f.render_widget(Block::default().style(Style::default().fg(TEXT)), area);
    app.hits.borrow_mut().clear();
    app.scrollbar_rects.borrow_mut().clear();
    if area.width < 70 || area.height < 24 {
        draw_tiny(f, app, area);
        return;
    }
    if app.tab == Tab::Hero {
        draw_hero_screen(f, app, area);
    } else {
        let page = page_rect(area);
        if page.width < 30 || page.height < 8 {
            draw_tiny(f, app, area);
            return;
        }
        let body = draw_page_header(f, app, page, app.tab);
        match app.tab {
            Tab::Overview => draw_overview(f, app, body),
            Tab::Mods => draw_mods(f, app, body),
            Tab::Nexus => draw_nexus(f, app, body),
            Tab::Perf => draw_perf(f, app, body),
            Tab::Hero => {}
        }
        let footer = Rect::new(page.x, page.y + page.height - 1, page.width, 1);
        draw_footer(f, app, footer);
        draw_toast(f, app, body);
    }

    if app.overlay.is_some() {
        // overlays own the pointer: drop clicks registered by the page beneath
        app.hits.borrow_mut().clear();
        if let Some(overlay) = &app.overlay {
            match overlay {
                Overlay::Help { scroll } => draw_help(f, app, area, *scroll),
                Overlay::Console => draw_console(f, app, area),
                Overlay::Report { title, lines, scroll } => {
                    draw_report(f, app, area, title, lines, *scroll)
                }
                Overlay::Versions {
                    mod_id,
                    mod_name,
                    selected,
                } => draw_versions(f, app, area, *mod_id, mod_name, *selected),
                Overlay::Categories { selected } => {
                    draw_categories(f, app, area, *selected)
                }
            }
        }
    }
    if app.confirm.is_some() {
        app.hits.borrow_mut().clear();
        if let Some(action) = &app.confirm {
            draw_confirm(f, app, area, action);
        }
    }
}

fn draw_toast(f: &mut Frame, app: &App, body: Rect) {
    let Some(toast) = &app.toast else { return };
    if !toast.alive() || body.width < 12 || body.height < 2 {
        return;
    }
    let (col, icon) = match toast.kind {
        ToastKind::Info => (CYAN, "◆"),
        ToastKind::Good => (GREEN, "✓"),
        ToastKind::Warn => (AMBER, "!"),
        ToastKind::Bad => (RED, "✗"),
    };
    let text = format!(" {icon} {} ", fit(&toast.text, body.width.saturating_sub(8) as usize));
    let w = text.chars().count() as u16 + 2;
    if w > body.width {
        return;
    }
    let rect = Rect::new(body.x + body.width - w, body.y + body.height - 1, w, 1);
    f.render_widget(Clear, rect);
    let spans = vec![
        s("▌", fg(col)),
        s(text, Style::default().fg(col).add_modifier(Modifier::BOLD)),
        s("▐", fg(col)),
    ];
    f.render_widget(
        Paragraph::new(Line::from(spans)).style(Style::default().fg(TEXT)),
        rect,
    );
}

fn draw_footer(f: &mut Frame, app: &App, area: Rect) {
    let width = area.width as usize;
    if width == 0 {
        return;
    }
    if let Some(job) = &app.job {
        if job.running() {
            const CONSOLE_W: usize = 11; // "[c] console"
            let frames = ["◐", "◓", "◑", "◒"];
            let spin = frames[(app.tick / 2) as usize % frames.len()];
            // spinner + " " + title [ + "  " + last line ] + "  " + console
            let title = fit(&job.title, width.saturating_sub(1 + 1 + 4 + CONSOLE_W));
            let head_w = 1 + 1 + title.chars().count();
            let last_budget = width.saturating_sub(head_w + 2 + 2 + CONSOLE_W);
            let mut spans: Vec<Span<'static>> = vec![
                s(spin, fg(TEXT)),
                s(format!(" {title}"), fg(TEXT)),
            ];
            let mut total = head_w;
            let last = job.last_line();
            if !last.is_empty() && last_budget >= 4 {
                let cut = fit(&last, last_budget);
                let lw = cut.chars().count();
                spans.push(s(format!("  {cut}"), fg(DIM)));
                total += 2 + lw;
            }
            spans.push(s("  ", Style::default()));
            total += 2 + CONSOLE_W;
            let x = center_x(area.x, area.width, total.min(width) as u16);
            let key_x = x + (total - CONSOLE_W) as u16;
            let rect = Rect::new(key_x, area.y, CONSOLE_W as u16, 1);
            app.add_hit(rect, HitAction::Key('c'));
            let hover = app.hovered(rect);
            spans.push(s("[", fg(if hover { YELLOW } else { FAINT })));
            spans.push(s("c", fg(YELLOW)));
            spans.push(s("]", fg(if hover { YELLOW } else { FAINT })));
            spans.push(s(" console", fg(if hover { TEXT } else { DIM })));
            para(
                f,
                Rect::new(x, area.y, total.min(width) as u16, 1),
                vec![Line::from(spans)],
            );
            return;
        }
    }
    let hints = hints_for(app.tab);
    draw_hints(f, app, area, &hints);
}

// ----------------------------------------------------------------- overview

/// OVERVIEW body: a redesigned system dossier card (brand + identity, hairline, and
/// flowing status chips — stack health, mod set, boots/reports) followed by the
/// mod-set / frameworks / recent-boots panels.
fn draw_overview(f: &mut Frame, app: &App, area: Rect) {
    let w = area.width as usize;
    let h = area.height as usize;
    if w == 0 || h < 6 {
        return;
    }
    let inner_w = area.width.saturating_sub(2) as usize;
    let want = dossier_lines(app, inner_w.max(1)).len() as u16 + 2;
    let dossier_h = want.min((h as u16).saturating_sub(4)).max(3);
    let rows = Layout::vertical([
        Constraint::Length(dossier_h), // system dossier card
        Constraint::Length(1),         // gap
        Constraint::Min(3),            // mod set / frameworks / recent boots
    ])
    .split(area);

    draw_hero(f, app, rows[0]);
    draw_overview_panels(f, app, rows[2]);
}

fn draw_hero(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "system dossier", false);
    if inner.width == 0 || inner.height == 0 {
        return;
    }
    let lines = dossier_lines(app, inner.width as usize);
    para_clipped(f, inner, lines);
}

fn fit_path(s: &str, width: usize) -> String {
    fit(s, width)
}

/// One status chip: a coloured glyph, a dim label and a value.
fn chip(glyph: &str, gcol: Color, label: &str, value: &str, vcol: Color) -> Vec<Span<'static>> {
    vec![
        s(format!("{glyph} "), fg(gcol)),
        s(format!("{label} "), fg(DIM)),
        s(value.to_string(), fg(vcol)),
    ]
}

/// Greedy flow layout: chips separated by three cells, wrapping to new lines.
fn flow_chips(chips: Vec<Vec<Span<'static>>>, width: usize) -> Vec<Line<'static>> {
    const GAP: usize = 3;
    let mut lines: Vec<Line<'static>> = Vec::new();
    let mut cur: Vec<Span<'static>> = Vec::new();
    let mut cur_w = 0usize;
    for chip in chips {
        let cw = spans_width(&chip);
        if !cur.is_empty() && cur_w + GAP + cw > width {
            lines.push(Line::from(cur));
            cur = Vec::new();
            cur_w = 0;
        }
        if !cur.is_empty() {
            cur.push(s(" ".repeat(GAP), Style::default()));
            cur_w += GAP;
        }
        cur.extend(chip);
        cur_w += cw;
    }
    if !cur.is_empty() {
        lines.push(Line::from(cur));
    }
    lines
}

/// The system dossier: brand + game identity, install path, a hairline rule, then
/// three flowing chip groups — stack health, mod set, and boot/report activity.
/// Everything wraps by width, so the same design serves wide and narrow terminals.
fn dossier_lines(app: &App, width: usize) -> Vec<Line<'static>> {
    let w = width.max(1);
    let mut lines: Vec<Line<'static>> = Vec::new();

    let brand = vec![
        Span::styled("MACWALL-TUI", bold(YELLOW)),
        s("   epic 2.5 — macos toolkit", fg(FAINT)),
    ];
    let identity = vec![
        s("CYBERPUNK 2077", fg(TEXT)),
        if w >= 96 {
            s(
                format!("  ·  EPIC {}  ·  macOS arm64", app.repo.db.game_version),
                fg(DIM),
            )
        } else {
            s(format!("  ·  EPIC {}", app.repo.db.game_version), fg(DIM))
        },
    ];
    lines.push(row_left_right(brand, identity, w));
    lines.push(Line::from(Span::styled(
        fit_path(&shorten_home(&app.repo.game.to_string_lossy()), w),
        fg(FAINT),
    )));
    lines.push(Line::from(s("─".repeat(w), fg(FAINT))));

    // 1. stack health
    let mut health: Vec<Vec<Span<'static>>> = Vec::new();
    let loaded = app.repo.plugins_present();
    let expected = app.repo.plugins_expected();
    let fw_ok = loaded == expected && expected > 0;
    health.push(chip(
        if fw_ok { "●" } else { "✕" },
        if fw_ok { GREEN } else { RED },
        "frameworks",
        &format!("{loaded}/{expected}"),
        if fw_ok { TEXT } else { RED },
    ));
    health.push(if app.repo.cache.modded_blob {
        chip("●", GREEN, "scripts", "compiled", TEXT)
    } else {
        chip("!", AMBER, "scripts", "missing", AMBER)
    });
    health.push(if app.repo.cache.input_stale {
        chip("!", AMBER, "inputs", &format!("{} stale", app.repo.cache.input_fragments), AMBER)
    } else {
        chip(
            "●",
            GREEN,
            "inputs",
            &format!("{} merged", app.repo.cache.input_fragments),
            TEXT,
        )
    });
    health.push(chip(
        "●",
        CYAN,
        "anchors",
        &format!("{} of {}", app.repo.db.verified, app.repo.db.total),
        TEXT,
    ));
    health.push(match app.repo.cache.game_db_synced {
        Some(true) => chip("●", GREEN, "game DB", "synced", TEXT),
        Some(false) => chip("!", AMBER, "game DB", "differs", AMBER),
        None => chip("—", FAINT, "game DB", "missing", FAINT),
    });
    lines.extend(flow_chips(health, w));

    // 2. mod set
    let (inst, deferred) = app.repo.status_counts();
    let mut set: Vec<Vec<Span<'static>>> = Vec::new();
    set.push(vec![
        s(format!("{}", app.repo.mod_count()), fg(TEXT)),
        s(" mods", fg(DIM)),
    ]);
    set.push(chip("●", GREEN, "installed", &format!("{inst}"), TEXT));
    if deferred > 0 {
        set.push(chip("◇", VIOLET, "deferred", &format!("{deferred}"), TEXT));
    }
    set.push(chip("·", FAINT, "manifest:", app.repo.manifest_label(), DIM));
    lines.extend(flow_chips(set, w));

    // 3. boots, reports, live session
    let mut activity: Vec<Vec<Span<'static>>> = Vec::new();
    if let Some(v) = app.repo.latest_verdict() {
        let ok = v.pass();
        let dur = v
            .menu_s()
            .or(v.run_s)
            .map(|secs| format!("  {secs:.1}s"))
            .unwrap_or_default();
        let mode = v.mode.as_deref().unwrap_or("modded");
        activity.push(chip(
            if ok { "✓" } else { "✗" },
            if ok { GREEN } else { RED },
            "last boot",
            &format!("{}{} · {mode}", v.verdict, dur),
            if ok { TEXT } else { RED },
        ));
        let passed = app.repo.verdicts.iter().filter(|v| v.pass()).count();
        activity.push(chip(
            "●",
            if passed == app.repo.verdicts.len() { GREEN } else { AMBER },
            "boots",
            &format!("{passed}/{} passed", app.repo.verdicts.len()),
            TEXT,
        ));
    } else {
        activity.push(chip("—", FAINT, "last boot", "no verdicts yet", FAINT));
    }
    if let Some(secs) = launch_elapsed(app) {
        activity.push(chip("●", YELLOW, "running", &format!("{secs}s"), YELLOW));
    }
    activity.push(chip(
        "●",
        CYAN,
        "reports",
        &format!("{}", app.repo.admit_reports.len()),
        TEXT,
    ));
    lines.extend(flow_chips(activity, w));
    lines.push(game_state_line(app, w));

    if let Some(err) = &app.repo.manifest_error {
        lines.push(Line::from(tag(fit(&format!("! manifest: {err}"), w), RED)));
    }
    lines
}

/// Compact GAME STATE line for the dossier: game-state history head, snapshot
/// count and worktree cleanliness, or the not-initialised / unknown hint.
fn game_state_line(app: &App, width: usize) -> Line<'static> {
    let (text, col) = match &app.repo.state {
        None => ("state unknown".to_string(), FAINT),
        Some(s) if !s.initialised => (
            "state not initialised (python3 tools/macwall_state.py init)".to_string(),
            AMBER,
        ),
        Some(s) if s.clean && s.changes == 0 => (
            format!(
                "state clean · {} · {} snapshots · {}",
                s.head,
                s.commits,
                ago(s.time)
            ),
            GREEN,
        ),
        Some(s) => {
            let mut t = format!("state {} changes ({} unexpected)", s.changes, s.unexpected);
            if s.root_unexpected > 0 {
                t.push_str(&format!(" · {} stray root entries", s.root_unexpected));
            }
            let col = if s.unexpected > 0 || s.root_unexpected > 0 {
                RED
            } else {
                AMBER
            };
            (t, col)
        }
    };
    let label = s("GAME STATE  ", fg(DIM));
    let value = s(fit(&text, width.saturating_sub(12)), fg(col));
    Line::from(vec![label, value])
}

fn draw_overview_panels(f: &mut Frame, app: &App, area: Rect) {
    let w = area.width as usize;
    let cols = equal_cols(area, if w >= 92 { 3 } else { 2 });
    if cols.is_empty() {
        return;
    }
    draw_mod_set_panel(f, app, cols[0]);
    draw_frameworks_panel(f, app, cols[1]);
    if cols.len() > 2 {
        draw_boots_panel(f, app, cols[2]);
    }
}

fn draw_mod_set_panel(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "MOD SET", false);
    let w = inner.width as usize;
    if w == 0 || inner.height == 0 {
        return;
    }
    let (inst, deferred) = app.repo.status_counts();
    let mut lines: Vec<Line<'static>> = Vec::new();
    let rows = [
        (StatusKind::Installed, inst),
        (StatusKind::Deferred, deferred),
    ];
    for (kind, n) in rows {
        let col = status_color(kind);
        lines.push(row_left_right(
            vec![
                tag(format!("{} ", status_glyph(kind)), col),
                s(kind.label().to_string(), fg(DIM)),
            ],
            vec![s(format!("{n}"), fg(TEXT))],
            w,
        ));
    }

    let need: Vec<(usize, &ModEntry)> = app
        .repo
        .mods
        .iter()
        .enumerate()
        .filter(|(_, m)| m.effective_kind() != StatusKind::Installed)
        .collect();
    let room = inner.height as usize;

    // ATTENTION: only when the heading plus at least one row fits; reserve a
    // little room for the runtime-cache block when both can be shown
    if room >= lines.len() + 3 {
        if need.is_empty() {
            lines.push(Line::from(""));
            lines.push(section("ATTENTION"));
            lines.push(Line::from(s("nothing deferred", fg(FAINT))));
        } else {
            // RUNTIME CACHE needs 5 rows (blank + heading + 3 cache rows); only
            // hold them back when the panel can show the whole block
            let reserve_cache = if room >= lines.len() + 2 + 1 + 5 { 5 } else { 0 };
            let budget = (room - lines.len() - 2 - reserve_cache).max(1);
            lines.push(Line::from(""));
            lines.push(section("ATTENTION"));
            let show_rows = if need.len() > budget && budget >= 2 {
                budget - 1
            } else {
                budget.min(need.len())
            };
            for (idx, m) in need.iter().take(show_rows) {
                let row_y = inner.y + lines.len() as u16;
                let rect = Rect::new(inner.x, row_y, inner.width, 1);
                app.add_hit(rect, HitAction::JumpMod(*idx));
                let hover = app.hovered(rect);
                let col = status_color(m.effective_kind());
                let ver = format!("v{}", m.version);
                let name_budget = w.saturating_sub(2 + ver.chars().count() + 1);
                lines.push(row_left_right(
                    vec![
                        tag(format!("{} ", status_glyph(m.effective_kind())), col),
                        s(
                            fit(&m.name, name_budget),
                            if hover { fg(YELLOW) } else { fg(TEXT) },
                        ),
                    ],
                    vec![s(ver, fg(FAINT))],
                    w,
                ));
            }
            if need.len() > show_rows {
                lines.push(Line::from(s(
                    format!("  +{} more", need.len() - show_rows),
                    fg(FAINT),
                )));
            }
        }
    }

    // RUNTIME CACHE: only when the heading plus at least one row fits
    let cache_room = room.saturating_sub(lines.len());
    if cache_room >= 3 {
        lines.push(Line::from(""));
        lines.push(section("RUNTIME CACHE"));
        const LABEL_W: usize = 15;
        let mut cache_rows: Vec<Line<'static>> = Vec::new();
        let blob = app.repo.cache.modded_blob;
        {
            let left = vec![
                tag(
                    if blob { "● " } else { "✕ " },
                    if blob { GREEN } else { RED },
                ),
                s(
                    format!("{:<width$}", fit("script cache", LABEL_W), width = LABEL_W),
                    fg(DIM),
                ),
                s(" ", Style::default()),
                s(
                    if blob { "compiled" } else { "missing" },
                    Style::default().fg(if blob { TEXT } else { RED }),
                ),
            ];
            let right = app
                .repo
                .cache
                .modded_blob_mtime
                .map(|t| vec![s(ago(t), fg(FAINT))])
                .unwrap_or_default();
            cache_rows.push(row_left_right(left, right, w));
        }
        {
            let frags = app.repo.cache.input_fragments;
            let stale = app.repo.cache.input_stale;
            let left = vec![
                tag(
                    if stale { "! " } else { "● " },
                    if stale { AMBER } else { GREEN },
                ),
                s(
                    format!("{:<width$}", fit("input fragments", LABEL_W), width = LABEL_W),
                    fg(DIM),
                ),
                s(" ", Style::default()),
                s(format!("{frags} merged"), fg(TEXT)),
            ];
            let right = if stale {
                vec![tag("STALE", AMBER)]
            } else {
                Vec::new()
            };
            cache_rows.push(row_left_right(left, right, w));
        }
        if let Some(sync) = app.repo.cache.game_db_synced {
            let left = vec![
                tag(
                    if sync { "● " } else { "! " },
                    if sync { GREEN } else { AMBER },
                ),
                s(
                    format!("{:<width$}", fit("address DB", LABEL_W), width = LABEL_W),
                    fg(DIM),
                ),
                s(" ", Style::default()),
                s(
                    fit(
                        if sync { "in sync" } else { "differs from repo" },
                        w.saturating_sub(LABEL_W + 3),
                    ),
                    Style::default().fg(if sync { TEXT } else { AMBER }),
                ),
            ];
            cache_rows.push(Line::from(left));
        }
        for cl in cache_rows.into_iter() {
            if lines.len() >= room {
                break;
            }
            lines.push(cl);
        }
    }
    lines.truncate(room);
    para(f, inner, lines);
}

fn draw_frameworks_panel(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "FRAMEWORKS", false);
    let w = inner.width as usize;
    if w == 0 || inner.height == 0 {
        return;
    }
    let mut lines: Vec<Line<'static>> = Vec::new();
    for fw in app.repo.frameworks.all_frameworks() {
        let col = if fw.present { GREEN } else { RED };
        let (right_txt, right_col) = if fw.present {
            (fw.version.clone(), DIM)
        } else {
            ("MISSING".to_string(), RED)
        };
        let label_budget = w.saturating_sub(right_txt.chars().count() + 3);
        let left = vec![
            tag(if fw.present { "● " } else { "✕ " }, col),
            s(fit(&fw.label, label_budget), fg(TEXT)),
        ];
        lines.push(row_left_right(left, vec![s(right_txt, fg(right_col))], w));
    }
    lines.push(Line::from(""));
    lines.push(section("REPO HEALTH"));
    const LABEL_W: usize = 13;
    if let Some(pf) = &app.repo.preflight {
        let left = vec![
            s(format!("{:<width$}", "preflight", width = LABEL_W), fg(DIM)),
            s(" ", Style::default()),
            tag(format!("{}✓", pf.pass), GREEN),
            s(" ", Style::default()),
            tag(
                format!("{}✗", pf.fail),
                if pf.fail > 0 { RED } else { DIM },
            ),
            s(" ", Style::default()),
            tag(format!("{}·", pf.skip), AMBER),
        ];
        let right = pf
            .mtime
            .map(|t| vec![s(ago(t), fg(FAINT))])
            .unwrap_or_default();
        lines.push(row_left_right(left, right, w));
    } else {
        lines.push(Line::from(vec![
            s(format!("{:<width$}", "preflight", width = LABEL_W), fg(DIM)),
            s(" ", Style::default()),
            s("never run", fg(FAINT)),
        ]));
    }
    lines.push(row_left_right(
        vec![
            s(format!("{:<width$}", "compat rules", width = LABEL_W), fg(DIM)),
            s(" ", Style::default()),
            tag(format!("{} open", app.repo.rules.open), GREEN),
        ],
        vec![s(format!("{} declined", app.repo.rules.declined), fg(DIM))],
        w,
    ));
    lines.push(row_left_right(
        vec![
            s(format!("{:<width$}", "admit reports", width = LABEL_W), fg(DIM)),
            s(" ", Style::default()),
            s(format!("{}", app.repo.admit_reports.len()), fg(TEXT)),
        ],
        Vec::new(),
        w,
    ));
    if let Some(err) = &app.repo.manifest_error {
        lines.push(Line::from(tag(fit(&format!("! {err}"), w), RED)));
    }
    lines.truncate(inner.height as usize);
    para(f, inner, lines);
}

fn draw_boots_panel(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "RECENT BOOTS", false);
    let w = inner.width as usize;
    if w == 0 || inner.height == 0 {
        return;
    }
    let mut lines: Vec<Line<'static>> = Vec::new();
    if app.repo.verdicts.is_empty() {
        lines.push(Line::from(s("no boot verdicts yet", fg(FAINT))));
        lines.push(Line::from(s("launch modded or vanilla from the hero", fg(FAINT))));
    }
    let pipe = app.repo.admit_reports.len();
    let max_rows = (inner.height as usize).saturating_sub(if pipe > 0 && w > 20 { 4 } else { 0 });
    let shown: Vec<&crate::model::Verdict> = app.repo.verdicts.iter().take(max_rows).collect();
    // one layout decision for the whole panel: show the verdict word only when
    // the longest tag still fits beside the right-aligned duration + age
    let right_max = shown
        .iter()
        .map(|v| {
            let dur = v.menu_s().or(v.run_s).map(|s| format!("{s:.1}s")).map(|s| s.chars().count() + 1).unwrap_or(0);
            dur + ago(v.file_mtime).chars().count()
        })
        .max()
        .unwrap_or(0);
    let tag_max = shown
        .iter()
        .map(|v| v.tag_or().chars().count())
        .max()
        .unwrap_or(0);
    let show_verdict_word = tag_max <= w.saturating_sub(2 + 5 + right_max + 1);
    for v in shown {
        let (col, glyph) = if v.pass() { (GREEN, "✓") } else { (RED, "✗") };
        let dur_txt = v.menu_s().or(v.run_s).map(|s| format!("{s:.1}s")).unwrap_or_default();
        let when = ago(v.file_mtime);
        let right = if dur_txt.is_empty() {
            vec![s(when, fg(FAINT))]
        } else {
            vec![
                s(dur_txt, fg(DIM)),
                s(" ", Style::default()),
                s(when, fg(FAINT)),
            ]
        };
        let right_w = spans_width(&right);
        let tag_txt = v.tag_or();
        let mut left = vec![tag(format!("{glyph} "), col)];
        if show_verdict_word {
            left.push(tag(format!("{:<4} ", v.verdict), col));
        }
        let budget = w.saturating_sub(spans_width(&left) + right_w + 1);
        left.push(s(fit(&tag_txt, budget), fg(TEXT)));
        lines.push(row_left_right(left, right, w));
    }
    if pipe > 0 && lines.len() + 4 <= inner.height as usize {
        lines.push(Line::from(""));
        lines.push(section("LATEST REPORTS"));
        for rep in app.repo.admit_reports.iter().rev().take(2) {
            let name = rep
                .trim_start_matches("admit-")
                .trim_end_matches(".report.md");
            lines.push(Line::from(vec![
                s("  ", Style::default()),
                s(fit(name, w.saturating_sub(2)), fg(DIM)),
            ]));
        }
    }
    lines.truncate(inner.height as usize);
    para(f, inner, lines);
}

// --------------------------------------------------------------------- perf

/// Slim live status row above the PERF body: the locked banner while the game
/// is running or the app tracks a session, otherwise the state freshness.
fn draw_perf_status(f: &mut Frame, app: &App, area: Rect) {
    if area.width == 0 || area.height == 0 {
        return;
    }
    // Live session only: the state file's game_running is a scan-time snapshot.
    let locked = app.game_pid.is_some();
    let spans = if locked {
        vec![
            s("● ", fg(AMBER)),
            s("game running — presets locked", bold(AMBER)),
        ]
    } else if !app.perf.loaded {
        vec![s(
            fit("no state file — press r to scan", area.width as usize),
            fg(FAINT),
        )]
    } else {
        let when = app
            .perf
            .mtime
            .map(ago)
            .unwrap_or_else(|| "missing".to_string());
        vec![s(
            fit(
                &format!("presets unlocked · state {when}"),
                area.width as usize,
            ),
            fg(FAINT),
        )]
    };
    draw_centered_line(f, area.x, area.y, area.width, spans);
}

fn draw_perf(f: &mut Frame, app: &App, area: Rect) {
    let w = area.width as usize;
    let h = area.height as usize;
    if w == 0 || h < 4 {
        return;
    }
    let (left, right) = two_cols(area, 50);
    if left.width < 2 || right.width < 2 {
        return;
    }
    // Left column: watched values on top, preset list + description below.
    let cur_len = app.perf.current.len().max(1);
    let max_settings = (h as u16 * 55 / 100).max(4);
    let want = (cur_len as u16 + 2).min(max_settings).max(4);
    let settings_h = want
        .min(left.height.saturating_sub(4))
        .max(3.min(left.height))
        .min(left.height);
    let settings_rect = Rect::new(left.x, left.y, left.width, settings_h);
    let presets_y = left.y.saturating_add(settings_h).saturating_add(1);
    let presets_h = left.height.saturating_sub(settings_h + 1);
    draw_perf_settings(f, app, settings_rect);
    if presets_h > 0 {
        draw_perf_presets(f, app, Rect::new(left.x, presets_y, left.width, presets_h));
    }
    draw_perf_runs(f, app, right);
}

fn draw_perf_settings(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "SETTINGS NOW", false);
    let w = inner.width as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let selected = app.selected_perf_preset();
    let mut lines: Vec<Line<'static>> = Vec::new();
    if !app.perf.loaded {
        lines.push(Line::from(s("no perf state yet", fg(FAINT))));
        lines.push(Line::from(s("press r to scan", fg(DIM))));
    } else if app.perf.current.is_empty() {
        lines.push(Line::from(s("no watched settings in state", fg(FAINT))));
    } else {
        let name_w = app
            .perf
            .current
            .iter()
            .map(|c| c.name.chars().count())
            .max()
            .unwrap_or(0)
            .min(24)
            // leave room for "→ Performance" (the longest target) on narrow
            // panels: a slightly cut name reads better than a cut target
            .min(w.saturating_sub(14));
        let rows = app.perf.current.len();
        let show = if rows > h { h.saturating_sub(1) } else { rows };
        // When the panel is too short, keep the settings the selected preset
        // would change (the point of the page), then fill with the rest; the
        // kept rows stay in watched order.
        let changed: Vec<bool> = app
            .perf
            .current
            .iter()
            .map(|c| selected.and_then(|p| pending_change(p, c)).is_some())
            .collect();
        let mut keep = vec![false; rows];
        let mut budget = show;
        for want_changed in [true, false] {
            for (i, is_changed) in changed.iter().enumerate() {
                if budget == 0 {
                    break;
                }
                if *is_changed == want_changed && !keep[i] {
                    keep[i] = true;
                    budget -= 1;
                }
            }
        }
        for (i, cur) in app.perf.current.iter().enumerate() {
            if !keep[i] {
                continue;
            }
            let change = selected.and_then(|p| pending_change(p, cur));
            let left = vec![s(
                format!("{:<width$}", fit(&cur.name, name_w), width = name_w),
                fg(DIM),
            )];
            let value_txt = val_text(&cur.value);
            let right = match change {
                Some(ch) => {
                    let full = vec![
                        s(fit(&value_txt, 16), bold(YELLOW)),
                        s(" → ", fg(YELLOW)),
                        s(fit(&ch.target_text(), 16), bold(YELLOW)),
                    ];
                    // Narrow panel: the target is what matters, so drop the
                    // current value before any part of the target is cut.
                    if spans_width(&left) + 1 + spans_width(&full) <= w {
                        full
                    } else {
                        let budget = w.saturating_sub(spans_width(&left) + 1 + 2);
                        vec![
                            s("→ ", fg(YELLOW)),
                            s(fit(&ch.target_text(), budget), bold(YELLOW)),
                        ]
                    }
                }
                None => vec![s(value_txt, fg(TEXT))],
            };
            lines.push(row_left_right(left, right, w));
        }
        if rows > show {
            lines.push(Line::from(s(format!("+{} more", rows - show), fg(FAINT))));
        }
    }
    lines.truncate(h);
    para(f, inner, lines);
}

#[derive(Clone, Copy)]
enum PresetLine {
    Row(usize),
    Reason(usize),
}

fn preset_right_spans(p: &Preset, active: bool) -> Vec<Span<'static>> {
    if active {
        return vec![tag("● active", GREEN)];
    }
    let style = if !p.valid {
        fg(RED)
    } else if p.pending > 0 {
        fg(AMBER)
    } else {
        fg(DIM)
    };
    vec![s(format!("{} pending", p.pending), style)]
}

fn draw_perf_presets(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "PRESETS", false);
    let w = inner.width as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let presets = &app.perf.presets;
    if presets.is_empty() {
        let mut lines: Vec<Line<'static>> = Vec::new();
        if !app.perf.loaded {
            lines.push(Line::from(s("press r to scan", fg(DIM))));
        } else {
            lines.push(Line::from(s("no presets in state", fg(FAINT))));
        }
        lines.truncate(h);
        para(f, inner, lines);
        return;
    }
    let sel = app.perf_selected.min(presets.len() - 1);
    let mut entries: Vec<PresetLine> = Vec::new();
    for (i, p) in presets.iter().enumerate() {
        entries.push(PresetLine::Row(i));
        if !p.valid {
            entries.push(PresetLine::Reason(i));
        }
    }
    let sel_entry = entries
        .iter()
        .position(|e| matches!(e, PresetLine::Row(i) if *i == sel))
        .unwrap_or(0);
    let desc_lines: Vec<String> = presets
        .get(sel)
        .map(|p| {
            if p.description.trim().is_empty() {
                Vec::new()
            } else {
                wrap(&p.description, w)
            }
        })
        .unwrap_or_default();
    let desc_h = if desc_lines.is_empty() {
        0
    } else {
        (desc_lines.len() + 1)
            .min(h.saturating_sub(entries.len().min(3)))
            .max(1)
    };
    let list_h = h.saturating_sub(desc_h);
    let total = entries.len();
    let start = if total <= list_h || list_h == 0 {
        0
    } else {
        sel_entry
            .saturating_sub(list_h.saturating_sub(1) / 2)
            .min(total - list_h)
    };
    let end = (start + list_h).min(total);
    for (row_i, entry) in entries[start..end].iter().enumerate() {
        let y = inner.y + row_i as u16;
        let rect = Rect::new(inner.x, y, inner.width, 1);
        match entry {
            PresetLine::Row(i) => {
                let p = &presets[*i];
                app.add_hit(rect, HitAction::SelectPerf(*i));
                let hover = app.hovered(rect) && !app.on_scrollbar();
                let is_sel = *i == sel;
                let left = vec![
                    s(
                        if is_sel {
                            "▌ "
                        } else if hover {
                            "› "
                        } else {
                            "  "
                        },
                        fg(YELLOW),
                    ),
                    s(
                        fit(&p.label, w.saturating_sub(3).max(4)),
                        if is_sel {
                            bold(YELLOW)
                        } else if hover {
                            fg(YELLOW)
                        } else {
                            fg(TEXT)
                        },
                    ),
                ];
                let right =
                    preset_right_spans(p, app.perf.active_preset.as_deref() == Some(p.id.as_str()));
                para(f, rect, vec![row_left_right(left, right, w)]);
            }
            PresetLine::Reason(i) => {
                let p = &presets[*i];
                app.add_hit(rect, HitAction::SelectPerf(*i));
                let reason = p
                    .invalid_reason
                    .clone()
                    .unwrap_or_else(|| "invalid preset".to_string());
                para(
                    f,
                    rect,
                    vec![Line::from(s(
                        fit(&format!("  ! {reason}"), w),
                        fg(RED),
                    ))],
                );
            }
        }
    }
    let shown_rows = end.saturating_sub(start);
    if desc_h > 0 && !desc_lines.is_empty() && shown_rows < h {
        let desc_y = inner.y + shown_rows as u16 + 1;
        let dh = (h as u16).saturating_sub(shown_rows as u16 + 1);
        if desc_y < inner.y + h as u16 && dh > 0 {
            let mut dl: Vec<Line<'static>> = Vec::new();
            let take_n = desc_h.saturating_sub(1);
            for line in desc_lines.into_iter().take(take_n) {
                dl.push(Line::from(s(fit(&line, w), fg(DIM))));
            }
            para(f, Rect::new(inner.x, desc_y, inner.width, dh), dl);
        }
    }
}

struct RunTable {
    gap: usize,
    widths: Vec<usize>,
    headers: Vec<&'static str>,
    rows: Vec<Vec<String>>,
}

/// Pick the widest run-table layout that fits `w`: full date, then short date,
/// then compact numbers. `None` means even the compact table is too wide and
/// the caller falls back to two-line entries.
fn perf_run_table(runs: &[Run], w: usize) -> Option<RunTable> {
    let headers_all = ["DATE", "OUTPUT", "UP/FG", "AVG", "P50", "REAL"];
    for (full_date, compact_nums, gap) in [(true, false, 2usize), (false, false, 1), (false, true, 1)]
    {
        let mut rows: Vec<Vec<String>> = Vec::with_capacity(runs.len());
        for r in runs {
            rows.push(vec![
                if full_date {
                    date_full(&r.time)
                } else {
                    date_short(&r.time)
                },
                if r.output.trim().is_empty() {
                    "—".to_string()
                } else {
                    r.output.trim().to_string()
                },
                run_codes(r),
                fmt_fps(r.avg_fps),
                if compact_nums {
                    fmt_ms_compact(r.real_ms_p50)
                } else {
                    fmt_ms(r.real_ms_p50)
                },
                if compact_nums {
                    r.real_fps
                        .map(|v| format!("{v:.0}"))
                        .unwrap_or_else(|| "—".to_string())
                } else {
                    fmt_fps(r.real_fps)
                },
            ]);
        }
        let mut widths = vec![0usize; headers_all.len()];
        for (i, hd) in headers_all.iter().enumerate() {
            widths[i] = hd.chars().count();
        }
        for row in &rows {
            for (i, cell) in row.iter().enumerate() {
                widths[i] = widths[i].max(cell.chars().count());
            }
        }
        let total: usize = widths.iter().sum::<usize>() + gap * (widths.len() - 1);
        if total <= w {
            return Some(RunTable {
                gap,
                widths,
                headers: headers_all.to_vec(),
                rows,
            });
        }
    }
    None
}

fn perf_run_header(table: &RunTable) -> Line<'static> {
    let mut spans: Vec<Span<'static>> = Vec::new();
    for (i, hd) in table.headers.iter().enumerate() {
        if i > 0 {
            spans.push(s(" ".repeat(table.gap), Style::default()));
        }
        let cw = table.widths[i];
        let text = if i >= 3 {
            format!("{:>width$}", hd, width = cw)
        } else {
            format!("{:<width$}", hd, width = cw)
        };
        spans.push(s(text, fg(FAINT)));
    }
    Line::from(spans)
}

fn perf_run_line(table: &RunTable, row: &[String], avg_is_best: bool) -> Line<'static> {
    let mut spans: Vec<Span<'static>> = Vec::new();
    for (i, cell) in row.iter().enumerate() {
        if i > 0 {
            spans.push(s(" ".repeat(table.gap), Style::default()));
        }
        let cw = table.widths[i];
        let (text, style) = if i >= 3 {
            (
                format!("{:>width$}", cell, width = cw),
                if i == 3 && avg_is_best {
                    bold(GREEN)
                } else {
                    fg(TEXT)
                },
            )
        } else {
            let style = match i {
                0 => fg(DIM),
                1 => fg(TEXT),
                _ => fg(DIM),
            };
            (format!("{:<width$}", cell, width = cw), style)
        };
        spans.push(s(text, style));
    }
    Line::from(spans)
}

fn perf_run_two_line(run: &Run, w: usize, avg_is_best: bool) -> Vec<Line<'static>> {
    let output = if run.output.trim().is_empty() {
        "—".to_string()
    } else {
        run.output.trim().to_string()
    };
    let first_plain = format!("{}  {}  {}", date_short(&run.time), output, run_codes(run));
    let first = if first_plain.chars().count() <= w {
        Line::from(vec![
            s(date_short(&run.time), fg(DIM)),
            s("  ", Style::default()),
            s(output, fg(TEXT)),
            s("  ", Style::default()),
            s(run_codes(run), fg(DIM)),
        ])
    } else {
        Line::from(s(fit(&first_plain, w), fg(DIM)))
    };
    let avg = fmt_fps(run.avg_fps);
    let p50 = fmt_ms(run.real_ms_p50);
    let real = fmt_fps(run.real_fps);
    let rest_plain = format!("avg {avg} · p50 {p50} · real {real}");
    let second = if rest_plain.chars().count() <= w {
        Line::from(vec![
            s(
                format!("avg {avg}"),
                if avg_is_best { bold(GREEN) } else { fg(TEXT) },
            ),
            s(format!(" · p50 {p50} · real {real}"), fg(DIM)),
        ])
    } else {
        Line::from(s(fit(&rest_plain, w), fg(DIM)))
    };
    vec![first, second]
}

fn draw_perf_runs(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "BENCHMARK RUNS", false);
    let w = inner.width as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let mut tail: Vec<Line<'static>> = Vec::new();
    tail.push(Line::from(""));
    let fit_txt = fit_line(&app.perf.fit);
    let fit_plain = format!("FIT  {fit_txt}");
    if fit_plain.chars().count() <= w {
        tail.push(Line::from(vec![
            s("FIT", fg(DIM)),
            s("  ", Style::default()),
            s(fit_txt, fg(TEXT)),
        ]));
    } else if let Some(f) = &app.perf.fit {
        tail.push(Line::from(vec![
            s("FIT", fg(DIM)),
            s("  ", Style::default()),
            s(fit(&format!("fixed {:.2} ms", f.fixed_ms), w.saturating_sub(5)), fg(TEXT)),
        ]));
        tail.push(Line::from(s(
            fit(
                &format!("     + {:.2} ms/Mpx  (n={})", f.ms_per_render_mpx, f.n),
                w,
            ),
            fg(TEXT),
        )));
    } else {
        tail.push(Line::from(s(fit(&fit_plain, w), fg(TEXT))));
    }
    tail.push(Line::from(""));
    tail.push(section("HOW TO MEASURE"));
    for chunk in [
        "Main menu → Settings → Benchmark (bottom-left)",
        "run 2-3x per preset",
        "press r to rescan",
    ] {
        for part in wrap(chunk, w) {
            tail.push(Line::from(s(part, fg(DIM))));
        }
    }
    let mut lines: Vec<Line<'static>> = Vec::new();
    if !app.perf.loaded {
        lines.push(Line::from(s("no perf state yet", fg(FAINT))));
        lines.push(Line::from(s("press r to scan", fg(DIM))));
    } else if app.perf.runs.is_empty() {
        lines.push(Line::from(s("no benchmark runs yet", fg(FAINT))));
    } else {
        let runs = &app.perf.runs;
        let best = runs
            .iter()
            .filter_map(|r| r.avg_fps)
            .fold(None::<f64>, |acc, v| Some(acc.map_or(v, |a| a.max(v))));
        match perf_run_table(runs, w) {
            Some(table) => {
                let avail = h.saturating_sub(tail.len() + 2); // header + rule
                if avail >= 2 {
                    lines.push(perf_run_header(&table));
                    lines.push(Line::from(s("─".repeat(w), fg(BORDER))));
                    let total = runs.len();
                    let (show_n, more) = if total <= avail {
                        (total, 0)
                    } else {
                        (avail - 1, total - (avail - 1))
                    };
                    for (i, r) in runs.iter().take(show_n).enumerate() {
                        let is_best = best.is_some() && r.avg_fps == best;
                        lines.push(perf_run_line(&table, &table.rows[i], is_best));
                    }
                    if more > 0 {
                        lines.push(Line::from(s(format!("+{more} more runs"), fg(FAINT))));
                    }
                } else {
                    let show_n = h.saturating_sub(tail.len()).min(runs.len());
                    for (i, r) in runs.iter().take(show_n).enumerate() {
                        let is_best = best.is_some() && r.avg_fps == best;
                        lines.push(perf_run_line(&table, &table.rows[i], is_best));
                    }
                }
            }
            None => {
                let avail = h.saturating_sub(tail.len());
                let total = runs.len();
                let show_n = if total * 2 <= avail {
                    total
                } else if avail >= 3 {
                    (avail - 1) / 2
                } else {
                    avail / 2
                };
                for r in runs.iter().take(show_n) {
                    let is_best = best.is_some() && r.avg_fps == best;
                    lines.extend(perf_run_two_line(r, w, is_best));
                }
                let more = total - show_n;
                if more > 0 && lines.len() < avail {
                    lines.push(Line::from(s(format!("+{more} more runs"), fg(FAINT))));
                }
            }
        }
    }
    lines.extend(tail);
    lines.truncate(h);
    para(f, inner, lines);
}

// --------------------------------------------------------------------- mods

/// MODS body: toolbar (search + status filter chip) over a 50/50 list/detail
/// split. The page header carries the live status chips; the list uses fixed
/// computed columns and the detail's action bar stays pinned to the bottom.
fn draw_mods(f: &mut Frame, app: &App, area: Rect) {
    let h = area.height as usize;
    let w = area.width as usize;
    if w == 0 || h < 5 {
        return;
    }
    let filtered = app.mods_filtered();

    // toolbar row: search input aligned with card interiors (left) + status
    // filter chip aligned with the card's right content edge
    let tool_y = area.y;
    let left_x = area.x + 2;
    let row_room = area.width.saturating_sub(4);
    let editing = app.mods.editing_query;
    let query_txt = if editing {
        format!("{}█", app.mods.query)
    } else if app.mods.query.is_empty() {
        "filter mods…".to_string()
    } else {
        app.mods.query.clone()
    };
    // filter chip copy + measured drawn width
    let filter_txt = match app.mods.status_filter {
        Some(k) => format!("status: {}", k.label().to_lowercase()),
        None => "status: all".to_string(),
    };
    let chip = format!("[f] {filter_txt}");
    let cw = chip.chars().count() as u16;
    let draw_chip = cw + 8 <= row_room;
    let search_room = if draw_chip {
        row_room.saturating_sub(cw + 2)
    } else {
        row_room
    };
    // search zone: `[/] ` + fitted query (+ the editing note only when it fits);
    // the hit rect is sized from what is drawn, never a blind 64 columns, and
    // never extends into the `[f]` chip
    let base_w = 4u16; // "[/] "
    let query_budget = search_room.saturating_sub(base_w) as usize;
    let shown_query = fit(&query_txt, query_budget);
    let note = "   (enter to finish)";
    let show_note = editing
        && base_w
            + shown_query.chars().count() as u16
            + note.chars().count() as u16
            <= search_room;
    let text_w = base_w
        + shown_query.chars().count() as u16
        + if show_note {
            note.chars().count() as u16
        } else {
            0
        };
    let search_w = text_w.min(search_room).max(1);
    let search_rect = Rect::new(left_x, tool_y, search_w, 1);
    let search_hover = app.hovered(search_rect);
    app.add_hit(search_rect, HitAction::Key('/'));
    let mut tb = Lb::new(app, left_x, tool_y);
    tb = tb.text("[", fg(if search_hover { YELLOW } else { FAINT }));
    tb = tb.text("/", fg(YELLOW));
    tb = tb.text("] ", fg(if search_hover { YELLOW } else { FAINT }));
    tb = tb.text(
        shown_query,
        if editing {
            Style::default().fg(TEXT).add_modifier(Modifier::BOLD)
        } else if app.mods.query.is_empty() {
            fg(FAINT)
        } else {
            fg(TEXT)
        },
    );
    if show_note {
        tb = tb.text(note, fg(FAINT));
    }
    if draw_chip {
        let cx = area.x + area.width.saturating_sub(2 + cw);
        let rect = Rect::new(cx, tool_y, cw, 1);
        app.add_hit(rect, HitAction::Key('f'));
        let hover = app.hovered(rect);
        let filter_spans = vec![
            s("[", fg(if hover { YELLOW } else { FAINT })),
            s("f", fg(YELLOW)),
            s("]", fg(if hover { YELLOW } else { FAINT })),
            s(
                format!(" {filter_txt}"),
                if hover { fg(TEXT) } else { fg(DIM) },
            ),
        ];
        para(f, rect, vec![Line::from(filter_spans)]);
    }
    para(
        f,
        Rect::new(
            left_x,
            tool_y,
            search_w.min(area.width.saturating_sub(2)),
            1,
        ),
        vec![tb.line()],
    );

    // cards
    let cards_y = area.y + 2;
    let cards_h = area.height.saturating_sub(2);
    if cards_h < 3 {
        return;
    }
    let (left, right) = two_cols(Rect::new(area.x, cards_y, area.width, cards_h), 50);
    draw_mods_list(f, app, left, &filtered);
    draw_mod_detail(f, app, right);
}

enum ModsRow {
    Header { kind: StatusKind, count: usize },
    Mod { global: usize, repo: usize },
}

/// Display rows for the MODS list: fixed status groups
/// (installed → deferred), alphabetical inside,
/// each non-empty group preceded by a faint section header. `global` is the
/// position in `mods_filtered()` (the stable SelectMod key / selected index).
fn mods_display_rows(filtered: &[usize], mods: &[ModEntry]) -> Vec<ModsRow> {
    let mut rows = Vec::new();
    for kind in StatusKind::all() {
        let mut members: Vec<(usize, usize)> = filtered
            .iter()
            .enumerate()
            .filter(|(_, idx)| {
                mods.get(**idx)
                    .map(|m| m.effective_kind() == kind)
                    .unwrap_or(false)
            })
            .map(|(pos, idx)| (pos, *idx))
            .collect();
        if members.is_empty() {
            continue;
        }
        // alphabetical inside the group: mods_filtered() orders by manifest
        // kind, but a held-upgrade mod (installed_version) presents as
        // installed and would otherwise land at its old segment position
        members.sort_by(|a, b| {
            let (na, nb) = (
                mods[a.1].name.to_lowercase(),
                mods[b.1].name.to_lowercase(),
            );
            na.cmp(&nb)
        });
        rows.push(ModsRow::Header {
            kind,
            count: members.len(),
        });
        for (pos, idx) in members {
            rows.push(ModsRow::Mod {
                global: pos,
                repo: idx,
            });
        }
    }
    rows
}

fn mods_group_header(kind: StatusKind, count: usize, w: usize) -> Line<'static> {
    let label = format!("── {} · {} ", kind.word(), count);
    let used = label.chars().count();
    let mut text = label;
    if used < w {
        text.push_str(&"─".repeat(w - used));
    } else {
        // guarantee the documented `── installed · N ──` shape on tiny cards
        text = format!("── {} · {} ──", kind.word(), count);
    }
    Line::from(s(fit(&text, w), fg(FAINT)))
}

fn draw_mods_list(f: &mut Frame, app: &App, area: Rect, filtered: &[usize]) {
    // remember the list card rect so the mouse wheel can route over the list
    // vs the detail pane (set every frame; ui takes &App, hence RefCell)
    *app.mods.list_rect.borrow_mut() = Some(area);
    let title = format!("MOD MANIFEST · {}/{}", filtered.len(), app.repo.mod_count());
    let inner = panel(f, area, &title, true);
    let w = inner.width as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let mut lines: Vec<Line<'static>> = Vec::new();

    // computed columns: marker | glyph+status | MOD | VER (right) | B (right);
    // narrow cards keep the status glyph only so the name stays readable
    // reserve the last column for the scrollbar and leave one blank column of
    // breathing room before it
    let list_w = w.saturating_sub(2);
    let show_status_text = list_w >= 38;
    let status_w: usize = if show_status_text { 12 } else { 1 };
    let name_w = list_w
        .saturating_sub(if show_status_text { 28 } else { 15 })
        .max(8);
    let mut header: Vec<Span<'static>> = vec![s("  ", Style::default())];
    if show_status_text {
        header.push(s("  ", Style::default()));
        header.push(s(
            format!("{:<width$}", "STATUS", width = status_w),
            fg(FAINT),
        ));
    } else {
        header.push(s("S", fg(FAINT)));
    }
    header.push(s(" ", Style::default()));
    header.push(s(
        format!("{:<width$}", "MOD", width = name_w),
        fg(FAINT),
    ));
    header.push(s(format!(" {:>width$}", "VER", width = 7), fg(FAINT)));
    header.push(s(format!(" {:>width$}", "B", width = 2), fg(FAINT)));
    lines.push(Line::from(header));
    lines.push(Line::from(s("─".repeat(w), fg(BORDER))));

    let display = mods_display_rows(filtered, &app.repo.mods);
    let sel_display = display
        .iter()
        .position(|r| matches!(r, ModsRow::Mod { global, .. } if *global == app.mods.selected))
        .unwrap_or(0);
    let rows_h = h.saturating_sub(lines.len());
    let start = visible_window(sel_display, display.len(), rows_h);
    let end = (start + rows_h).min(display.len());
    for row in &display[start..end] {
        match row {
            ModsRow::Header { kind, count } => {
                lines.push(mods_group_header(*kind, *count, list_w));
            }
            ModsRow::Mod { global, repo } => {
                let m = &app.repo.mods[*repo];
                let selected = *global == app.mods.selected;
                let col = status_color(m.effective_kind());
                let row_y = inner.y + lines.len() as u16;
                let rect = Rect::new(inner.x, row_y, inner.width, 1);
                app.add_hit(rect, HitAction::SelectMod(*global));
let hovered = app.hovered(rect) && !app.on_scrollbar();
                let mut spans: Vec<Span<'static>> = Vec::new();
                spans.push(s(
                    if selected {
                        "▌"
                    } else if hovered {
                        "›"
                    } else {
                        " "
                    },
                    fg(YELLOW),
                ));
                spans.push(s(" ", Style::default()));
                spans.push(tag(status_glyph(m.effective_kind()), col));
                spans.push(s(" ", Style::default()));
                if show_status_text {
                    spans.push(tag(
                        format!(
                            "{:<width$}",
                            fit(&m.effective_kind().word().to_uppercase(), status_w),
                            width = status_w
                        ),
                        col,
                    ));
                    spans.push(s(" ", Style::default()));
                }
                spans.push(s(
                    format!("{:<width$}", fit(&m.name, name_w), width = name_w),
                    Style::default()
                        .fg(if selected || hovered { YELLOW } else { TEXT })
                        .add_modifier(if selected { Modifier::BOLD } else { Modifier::empty() }),
                ));
                // A held upgrade shows the version actually on disk, with an
                // amber ▲ marker; the detail card names the candidate.
                let (ver, ver_col) = if m.installed_at_older() {
                    (
                        fit(
                            &m.installed_version.clone().unwrap_or_default(),
                            6,
                        ),
                        AMBER,
                    )
                } else {
                    (fit(&m.version, 7), DIM)
                };
                let prefix = if m.installed_at_older() { "▲" } else { " " };
                spans.push(s(
                    format!(" {}{:>width$}", prefix, ver, width = 6),
                    fg(ver_col),
                ));
                let batch = match m.batch.as_str() {
                    "framework" => "FW".to_string(),
                    "separate" => "SP".to_string(),
                    other => fit(other, 2),
                };
                spans.push(s(format!(" {:>width$}", batch, width = 2), fg(DIM)));
                lines.push(Line::from(spans));
            }
        }
    }
    if filtered.is_empty() {
        let msg = "no mods match this filter";
        let pad = inner
            .width
            .saturating_sub(msg.chars().count() as u16)
            / 2;
        lines.push(Line::from(vec![
            s(" ".repeat(pad as usize), Style::default()),
            s(msg, fg(FAINT)),
        ]));
    }
    lines.truncate(h);
    para(f, inner, lines);
    if inner.width > 1 {
        let sc = Rect::new(
            inner.x + inner.width - 1,
            inner.y + 2,
            1,
            inner.height.saturating_sub(2),
        );
        panel_scroll(f, app, ScrollPane::ModsList, sc, display.len(), start, rows_h);
    }
}


/// Framework floor rows for a manifest mod's `requires`: each key + floor
/// compared against the installed stack (`data/frameworks.json`), right-aligned
/// and wrapped on narrow cards. Shared by the MODS detail card and the NEXUS
/// INSTALLED COUNTERPART block.
fn framework_floor_lines(app: &App, m: &ModEntry, w: usize) -> Vec<Line<'static>> {
    let mut req_lines: Vec<Line<'static>> = Vec::new();
    let key_w = m
        .requires
        .iter()
        .map(|(k, _)| k.chars().count())
        .max()
        .unwrap_or(0)
        .min(12);
    for (k, v) in &m.requires {
        let installed = app.repo.frameworks.find(k).map(|f| f.version.clone());
        let (req_txt, state_txt, c, glyph) = match (v, &installed) {
            (Some(req), Some(inst)) if crate::nexus::version_gt(req, inst) => (
                format!("≥ {req}"),
                format!("installed {inst} · bump needed"),
                AMBER,
                "!",
            ),
            (Some(req), Some(inst)) => (
                format!("≥ {req}"),
                format!("installed {inst}"),
                GREEN,
                "✓",
            ),
            (Some(req), None) => (
                format!("≥ {req}"),
                "not tracked".to_string(),
                DIM,
                "·",
            ),
            (None, Some(inst)) => (
                "required".to_string(),
                format!("installed {inst}"),
                DIM,
                "·",
            ),
            (None, None) => (
                "required (no minimum)".to_string(),
                String::new(),
                DIM,
                "·",
            ),
        };
        let left = vec![
            tag(format!("  {glyph} "), c),
            s(format!("{:<width$}", fit(k, key_w), width = key_w), fg(TEXT)),
            s("  ", Style::default()),
            s(req_txt, fg(DIM)),
        ];
        let lw = spans_width(&left);
        let right_budget = w.saturating_sub(lw + 1);
        let state_col = if c == AMBER { AMBER } else { DIM };
        if state_txt.is_empty() {
            req_lines.push(Line::from(left));
        } else if state_txt.chars().count() <= right_budget {
            req_lines.push(row_left_right(
                left,
                vec![s(state_txt, fg(state_col))],
                w,
            ));
        } else {
            // narrow card: keep the floor readable and wrap the state below it
            req_lines.push(Line::from(left));
            req_lines.push(Line::from(vec![
                s("    ", Style::default()),
                s(
                    fit(&state_txt, w.saturating_sub(4)),
                    fg(state_col),
                ),
            ]));
        }
    }
    if req_lines.is_empty() {
        req_lines.push(Line::from(s("  none declared", fg(FAINT))));
    }
    req_lines
}

fn draw_mod_detail(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "MOD DETAIL", false);
    let w = inner.width.saturating_sub(2) as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let Some(m) = app.selected_mod() else {
        para(
            f,
            inner,
            vec![
                Line::from(s("no mod selected", fg(FAINT))),
                Line::from(s("adjust the filter on the left", fg(FAINT))),
            ],
        );
        return;
    };

    // fixed action bar at the bottom of the card
    let action_h: usize = if h >= 4 { 2 } else { 0 };
    let content_h = h.saturating_sub(action_h);
    if action_h > 0 {
        let rule_y = inner.y + (h - 2) as u16;
        para(
            f,
            Rect::new(inner.x, rule_y, inner.width, 1),
            vec![Line::from(s("─".repeat(inner.width as usize), fg(BORDER)))],
        );
        let ay = inner.y + (h - 1) as u16;
        // `[a] add` loads for the next boot (the admit pipeline), `[r] remove`
        // unloads it; both grey out on the wrong load state. `[v] versions`
        // greys out when no catalog candidate resolves for this mod.
        let loaded = mod_is_loaded(m);
        let versions_active = app
            .nexus
            .catalog
            .as_ref()
            .map(|cat| match_catalog_for_entry(m, cat).is_some())
            .unwrap_or(false);
        let items = [
            BarItem { key: "a", enabled: !loaded, action: HitAction::Key('a') },
            BarItem { key: "r", enabled: loaded, action: HitAction::Key('r') },
            BarItem { key: "v", enabled: versions_active, action: HitAction::Key('v') },
            BarItem { key: "x", enabled: true, action: HitAction::Key('x') },
        ];
        draw_action_bar(f, app, inner, ay, &items, MODS_BAR_LADDER);
    }

    let kind = m.effective_kind();
    let col = status_color(kind);
    let mut lines: Vec<Line<'static>> = Vec::new();

    // title + status tag
    let left = vec![s(fit(&m.name, w.saturating_sub(16)), fg(TEXT))];
    let right = vec![tag(
        format!("{} {}", status_glyph(kind), kind.label()),
        col,
    )];
    lines.push(row_split(left, right, w));

    // meta line: id/batch/tags left, version right-aligned; when the card is
    // too narrow for one row, the batch/tags wrap onto their own second row
    // instead of being ellipsized
    let ver = format!("v{}", m.version);
    let vw = ver.chars().count();
    let mut tail: Vec<Span<'static>> = Vec::new();
    if !m.batch.is_empty() {
        tail.push(s(format!("· batch {}", m.batch), fg(DIM)));
    }
    if m.scc {
        if !tail.is_empty() {
            tail.push(s("  ", Style::default()));
        }
        tail.push(tag("scc", CYAN));
    }
    if m.inputs {
        if !tail.is_empty() {
            tail.push(s("  ", Style::default()));
        }
        tail.push(tag("inputs", CYAN));
    }
    let tail_w = spans_width(&tail);
    let full_lw = m.id.chars().count() + if tail_w > 0 { 2 + tail_w } else { 0 };
    if full_lw + vw + 1 <= w {
        let mut meta: Vec<Span<'static>> = vec![s(m.id.clone(), fg(DIM))];
        if tail_w > 0 {
            meta.push(s("  ", Style::default()));
            meta.extend(tail);
        }
        lines.push(row_left_right(meta, vec![s(ver, fg(DIM))], w));
    } else {
        let id_budget = w.saturating_sub(vw + 1);
        let id_row = if id_budget >= 4 {
            vec![
                s(fit(&m.id, id_budget), fg(DIM)),
                s(" ", Style::default()),
                s(ver, fg(DIM)),
            ]
        } else {
            vec![s(fit(&format!("{} {ver}", m.id), w), fg(DIM))]
        };
        lines.push(Line::from(id_row));
        if tail_w > 0 {
            let tail_line = if tail_w <= w {
                Line::from(tail)
            } else {
                let txt: String = tail.iter().map(|sp| sp.content.as_ref()).collect();
                Line::from(s(fit(&txt, w), fg(DIM)))
            };
            lines.push(tail_line);
        }
    }

    // optional installed_version: installed vs tracked candidate + held upgrade
    if let Some(iv) = &m.installed_version {
        let line = format!("installed {iv} · tracked candidate {}", m.version);
        for chunk in wrap(&line, w) {
            lines.push(Line::from(s(chunk, fg(TEXT))));
        }
        let mut held: Vec<(String, String, String)> = Vec::new();
        for (k, v) in &m.requires {
            if let (Some(req), Some(fw)) = (v, app.repo.frameworks.find(k)) {
                if crate::nexus::version_gt(req, &fw.version) {
                    held.push((k.clone(), req.clone(), fw.version.clone()));
                }
            }
        }
        if !held.is_empty() {
            lines.push(Line::from(""));
            lines.push(section("HELD UPGRADE"));
            for (k, req, have) in &held {
                let text = format!("{k} needs ≥ {req} · have {have}");
                for (i, chunk) in wrap(&text, w.saturating_sub(4)).into_iter().enumerate() {
                    lines.push(Line::from(vec![
                        tag(if i == 0 { "  ! " } else { "    " }, AMBER),
                        s(chunk, fg(AMBER)),
                    ]));
                }
            }
        }
        lines.push(Line::from(""));
    }

    // cross-link: jump to NEXUS with the search prefilled from this mod's name
    let mut xl: Vec<Span<'static>> = vec![
        s("  ", Style::default()),
        s("[", fg(FAINT)),
        s("x", fg(YELLOW)),
        s("]", fg(FAINT)),
        s(" on nexus", fg(DIM)),
    ];
    if w >= 30 {
        xl.push(s("  → search NEXUS", fg(FAINT)));
    }
    let nexus_link_idx = lines.len();
    lines.push(Line::from(xl));
    lines.push(Line::from(""));

    lines.push(section("FRAMEWORK FLOOR"));
    lines.extend(framework_floor_lines(app, m, w));

    if !m.exclude.is_empty() {
        lines.push(Line::from(""));
        lines.push(section("EXCLUDED AT ADMIT"));
        for ex in &m.exclude {
            for (i, chunk) in wrap(ex, w.saturating_sub(4)).into_iter().enumerate() {
                lines.push(Line::from(vec![
                    tag(if i == 0 { "  ⊘ " } else { "    " }, AMBER),
                    s(chunk, fg(DIM)),
                ]));
            }
        }
    }

    if !m.gates.is_empty() {
        lines.push(Line::from(""));
        lines.push(section("IN-GAME GATE"));
        for gate in &m.gates {
            for (i, chunk) in wrap(gate, w.saturating_sub(4)).into_iter().enumerate() {
                lines.push(Line::from(vec![
                    s(if i == 0 { "  " } else { "    " }, Style::default()),
                    s(chunk, fg(DIM)),
                ]));
            }
        }
    }

    lines.push(Line::from(""));
    lines.push(section("NOTES"));
    if m.notes.trim().is_empty() {
        lines.push(Line::from(s("  (no notes)", fg(FAINT))));
    } else {
        for chunk in wrap(m.notes.trim(), w.saturating_sub(2)) {
            lines.push(Line::from(s(chunk, fg(DIM))));
        }
    }
    if let Some(zip) = &m.zip {
        lines.push(Line::from(""));
        lines.push(section("SOURCE ARCHIVE"));
        for (i, chunk) in wrap(&shorten_home(zip), w.saturating_sub(4))
            .into_iter()
            .enumerate()
        {
            lines.push(Line::from(vec![
                s(if i == 0 { "  " } else { "    " }, Style::default()),
                s(chunk, fg(FAINT)),
            ]));
        }
    }
    let mut report_idx: Option<usize> = None;
    if app.repo.has_report(&m.id) {
        lines.push(Line::from(""));
        report_idx = Some(lines.len());
        lines.push(Line::from(vec![
            tag("  ✓ ", GREEN),
            s("admit report available", fg(DIM)),
            s("  · click to read", fg(FAINT)),
        ]));
    }

    let total = lines.len();
    let start = app.mods.detail_scroll.min(total.saturating_sub(1));
    if nexus_link_idx >= start && nexus_link_idx < start + content_h {
        let y = inner.y + (nexus_link_idx - start) as u16;
        app.add_hit(Rect::new(inner.x, y, w as u16, 1), HitAction::Key('x'));
    }
    if let Some(idx) = report_idx {
        if idx >= start && idx < start + content_h {
            let y = inner.y + (idx - start) as u16;
            app.add_hit(Rect::new(inner.x, y, w as u16, 1), HitAction::OpenReport);
        }
    }
    let visible: Vec<Line<'static>> = lines.into_iter().skip(start).take(content_h).collect();
    para(f, Rect::new(inner.x, inner.y, w as u16, content_h as u16), visible);
    if total > content_h && w > 1 {
        let sc = Rect::new(inner.x + inner.width - 1, inner.y, 1, content_h as u16);
        panel_scroll(f, app, ScrollPane::ModsDetail, sc, total, start, content_h);
    }
}

// -------------------------------------------------------------------- nexus

/// NEXUS body: a thin-ruled tiers strip (centred clickable tier chips, wrapped
/// onto extra centred rows when narrow, then a thin rule and the cache/quota
/// line) above the 55/45 catalog/detail split. The page header carries the live
/// `expandability · N cached · fetched Xh ago` subtitle.
fn draw_nexus(f: &mut Frame, app: &App, area: Rect) {
    if app.nexus.catalog.is_none() {
        if app.nexus_loading() {
            draw_nexus_loading(f, app, area);
        } else {
            draw_nexus_empty(f, app, area);
        }
        return;
    }
    let h = area.height as usize;
    let w = area.width as usize;
    if w == 0 || h < 8 {
        return;
    }
    let cat = app.nexus.catalog.as_ref();
    let cached_mods = cat.map(|c| c.mods.len()).unwrap_or(0);

    // --- tiers strip: centred clickable chips, wrapped into centred rows ---
    let counts = app.tier_counts();
    let n_mods = counts.iter().sum::<usize>();
    let tiers = Tier::all();
    let short = [
        "drop-in", "stack", "dep", "older", "bump", "issue", "port", "unknown",
    ];
    let mut chips: Vec<(String, Color, bool, HitAction)> = vec![(
        format!("[all {}]", n_mods),
        DIM,
        app.nexus.tier_filter.is_none(),
        HitAction::TierFilter(None),
    )];
    for (i, t) in tiers.iter().enumerate() {
        chips.push((
            format!("{}{} {}", t.glyph(), counts[i], short[i]),
            tier_color(*t),
            app.nexus.tier_filter == Some(*t),
            HitAction::TierFilter(Some(*t)),
        ));
    }
    let gap = 2u16;
    let mut y = area.y;
    let mut i = 0usize;
    while i < chips.len() {
        let mut end = i;
        let mut row_w = 0u16;
        while end < chips.len() {
            let cw = chips[end].0.chars().count() as u16;
            let add = if end > i { gap + cw } else { cw };
            if end > i && row_w + add > area.width {
                break;
            }
            row_w += add;
            end += 1;
        }
        if end == i {
            break;
        }
        let x0 = center_x(area.x, area.width, row_w);
        let mut x = x0;
        let mut spans: Vec<Span<'static>> = Vec::new();
        for (k, (text, col, active, action)) in chips[i..end].iter().enumerate() {
            if k > 0 {
                spans.push(s("  ", Style::default()));
                x += gap;
            }
            let cw = text.chars().count() as u16;
            let rect = Rect::new(x, y, cw, 1);
            app.add_hit(rect, *action);
            let hover = app.hovered(rect);
            spans.push(s(
                text.clone(),
                if *active {
                    bold(YELLOW)
                } else if hover {
                    fg(YELLOW)
                } else {
                    fg(*col)
                },
            ));
            x += cw;
        }
        para(f, Rect::new(x0, y, row_w, 1), vec![Line::from(spans)]);
        y += 1;
        i = end;
    }

    // thin rule + cache/quota line (right-aligned when it fits, stacked when not)
    para(
        f,
        Rect::new(area.x, y, area.width, 1),
        vec![Line::from(s("─".repeat(area.width as usize), fg(BORDER)))],
    );
    y += 1;
    {
        let detailed = cat
            .and_then(|c| c.state.as_ref())
            .and_then(|s| s.detailed)
            .unwrap_or(0) as usize;
        let fresh = app.nexus_fresh_count();
        let mut left: Vec<Span<'static>> = vec![s(format!("{fresh} fresh"), fg(DIM))];
        if detailed > 0 {
            let shown = detailed.min(cached_mods);
            if shown < cached_mods {
                left.push(s(format!("  ·  {shown}/{cached_mods} detailed"), fg(DIM)));
            } else {
                left.push(s("  ·  detailed", fg(FAINT)));
            }
        }
        if let Some(src) = cat.map(|c| c.source_name.clone()) {
            if !src.is_empty() {
                left.push(s(format!("  ·  {src}"), fg(DIM)));
            }
        }
        left.push(s(format!(
            "  ·  fetched {}",
            app.nexus_cache_age()
        ), fg(FAINT)));
        if cat.map(|c| c.parse_errors).unwrap_or(0) > 0 {
            left.push(tag(
                format!(
                    "  ·  {} unparsed lines",
                    cat.map(|c| c.parse_errors).unwrap_or(0)
                ),
                AMBER,
            ));
        }
        let mut right: Vec<Span<'static>> = Vec::new();
        if let Some(state) = cat.and_then(|c| c.state.as_ref()) {
            if let Some(q) = &state.quota {
                if let Some(h) = q.hourly_remaining {
                    right.push(s(format!("hourly {h} left"), fg(DIM)));
                }
                if let Some(d) = q.daily_remaining {
                    if !right.is_empty() {
                        right.push(s("  ·  ", fg(FAINT)));
                    }
                    right.push(tag(format!("daily {d} left"), AMBER));
                }
            }
            if right.is_empty() {
                if let Some(total) = state.total {
                    right.push(s(format!("catalog {total}"), fg(DIM)));
                }
            }
        }
        let lw = spans_width(&left);
        let rw = spans_width(&right);
        if rw == 0 || lw + rw + 2 <= w {
            para(
                f,
                Rect::new(area.x, y, area.width, 1),
                vec![row_left_right(left, right, w)],
            );
            y += 1;
        } else {
            // narrow: keep both cells complete on their own right-aligned rows
            para(
                f,
                Rect::new(area.x, y, area.width, 1),
                vec![Line::from(left)],
            );
            let rx = area.x + area.width.saturating_sub(rw as u16);
            para(
                f,
                Rect::new(rx, y + 1, rw as u16, 1),
                vec![Line::from(right)],
            );
            y += 2;
        }
    }

    // --- catalog / detail cards ---
    let cards_y = y + 1; // one blank row after the tiers strip
    if area.y + area.height < cards_y + 4 {
        return;
    }
    let cards_h = (area.y + area.height).saturating_sub(cards_y);
    let (left, right) = two_cols(Rect::new(area.x, cards_y, area.width, cards_h), 55);
    draw_nexus_list(f, app, left);
    draw_nexus_detail(f, app, right);
}

fn draw_nexus_loading(f: &mut Frame, app: &App, area: Rect) {
    if area.width == 0 || area.height < 6 {
        return;
    }
    let inner = panel(f, area, "explorer index", false);
    let w = inner.width as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let frames = ["◐", "◓", "◑", "◒"];
    let spin = frames[(app.tick / 2) as usize % frames.len()];
    let lines: Vec<(String, Style)> = vec![
        (format!("{spin} LOADING NEXUS INDEX"), bold(TEXT)),
        (String::new(), Style::default()),
        (
            "reading index.jsonl · classifying mods in the background".into(),
            fg(TEXT),
        ),
        (
            "the rest of MACWALL-TUI is ready — this page fills in shortly".into(),
            fg(DIM),
        ),
        (String::new(), Style::default()),
        ("press esc to return to the hero".into(), fg(FAINT)),
    ];
    let y0 = inner.y + inner.height.saturating_sub(lines.len() as u16) / 2;
    for (i, (text, style)) in lines.into_iter().enumerate() {
        if text.is_empty() {
            continue;
        }
        draw_centered_line(
            f,
            inner.x,
            y0 + i as u16,
            inner.width,
            vec![s(fit(&text, w), style)],
        );
    }
}

fn draw_nexus_empty(f: &mut Frame, app: &App, area: Rect) {
    let h = area.height as usize;
    if h < 6 {
        return;
    }
    let inner = panel(f, area, "expandability", false);
    let w = inner.width as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let key_ok = crate::nexus::api_key_present(&app.root);
    let limit = std::env::var("MACWALL_NEXUS_LIMIT")
        .or_else(|_| std::env::var("NIGHTKIT_NEXUS_LIMIT"))
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(500);

    // fixed bottom action bar (rule + centred fetch button) so the button stays
    // visible while the legend truncates on short terminals
    let action_h: usize = if h >= 4 { 2 } else { 0 };
    let content_h = h.saturating_sub(action_h);
    if action_h > 0 {
        let rule_y = inner.y + (h - 2) as u16;
        para(
            f,
            Rect::new(inner.x, rule_y, inner.width, 1),
            vec![Line::from(s("─".repeat(inner.width as usize), fg(BORDER)))],
        );
        let by = inner.y + (h - 1) as u16;
        let btn_label = "[ r ] build explorer index";
        let btn_w = btn_label.chars().count() as u16;
        let bx = center_x(inner.x, inner.width, btn_w);
        let rect = Rect::new(bx, by, btn_w, 1);
        app.add_hit(rect, HitAction::Key('r'));
        let hover = app.hovered(rect);
        let bracket = if hover { YELLOW } else { FAINT };
        let spans = vec![
            s("[", fg(bracket)),
            s(" ", Style::default()),
            s("r", fg(YELLOW)),
            s(" ", Style::default()),
            s("]", fg(bracket)),
            s(
                " build explorer index",
                if hover { fg(YELLOW) } else { fg(TEXT) },
            ),
        ];
        para(f, rect, vec![Line::from(spans)]);
    }

    let mut rows: Vec<(bool, Vec<Span<'static>>)> = vec![
        (true, vec![s("NO CATALOG YET", bold(TEXT))]),
        (false, Vec::new()),
        (
            true,
            vec![s(
                "no Nexus index is cached — build the explorer index to browse mods",
                fg(TEXT),
            )],
        ),
        (
            true,
            vec![s(
                "compact index · 3-year freshness · resumable · paced 1.1 s · quota-aware",
                fg(DIM),
            )],
        ),
        (
            true,
            vec![s(
                "stops on 429/5xx backoff, auth refusal, or low quota",
                fg(DIM),
            )],
        ),
        (false, Vec::new()),
        (false, vec![s("READINESS", fg(DIM))]),
        (
            false,
            vec![
                tag(
                    if key_ok { "  ✓ " } else { "  ! " },
                    if key_ok { GREEN } else { AMBER },
                ),
                s(
                    if key_ok {
                        "API key found (.nexus.env or $NEXUS_API_KEY)"
                    } else {
                        "API key missing — write NEXUS_API_KEY to .nexus.env"
                    },
                    if key_ok { fg(DIM) } else { fg(AMBER) },
                ),
            ],
        ),
        (
            false,
            vec![
                tag("  ✓ ", GREEN),
                s(
                    fit(
                        &format!(
                            "cache {} (created on first fetch)",
                            shorten_home(&app.cache_path().to_string_lossy())
                        ),
                        w.saturating_sub(4),
                    ),
                    fg(DIM),
                ),
            ],
        ),
        (
            false,
            vec![
                tag("  ✓ ", GREEN),
                s(
                    fit(
                        &format!(
                            "refresh budget: {limit} mods this run · metadata + batched detail upgrades"
                        ),
                        w.saturating_sub(4),
                    ),
                    fg(DIM),
                ),
            ],
        ),
        (false, Vec::new()),
        (
            false,
            vec![
                tag("  ✓ ", GREEN),
                s(
                    fit(
                        "freshness: updated within 3 years · manifest-matched mods kept",
                        w.saturating_sub(4),
                    ),
                    fg(DIM),
                ),
            ],
        ),
        (false, Vec::new()),
        (false, vec![s("HOW IT CLASSIFIES (METADATA ONLY)", fg(DIM))]),
    ];
    let tiers: &[(Tier, &str)] = &[
        (Tier::DropIn, "no unmet requirement, no native or known-issue signal"),
        (
            Tier::PortedStack,
            "framework already ported at a pinned version — Nexus is a Windows build",
        ),
        (Tier::NeedsDep, "requires an uninstalled mod (often itself a drop-in)"),
        (
            Tier::FitOld,
            "latest needs a newer stack — an older cached version may fit (unverified until plan)",
        ),
        (Tier::NeedsBump, "states a framework minimum above the installed stack"),
        (Tier::KnownIssue, "map retexture, conflict warning, or stale 1.x claim"),
        (Tier::NeedsPort, "ships a native Windows plugin, .exe or REDmod dependency"),
        (Tier::Unknown, "no requirements and no file-type signal — verify the zip"),
    ];
    for (t, desc) in tiers {
        let c = tier_color(*t);
        rows.push((
            false,
            vec![
                tag(format!("  {} ", t.glyph()), c),
                tag(format!("{:<15}", t.label()), c),
                s(fit(desc, w.saturating_sub(22)), fg(DIM)),
            ],
        ));
    }
    for (i, (centre, spans)) in rows.into_iter().take(content_h).enumerate() {
        let y = inner.y + i as u16;
        if centre {
            let text: String = spans.iter().map(|sp| sp.content.as_ref()).collect();
            if text.chars().count() > w {
                let style = spans.first().map(|sp| sp.style).unwrap_or_default();
                draw_centered_line(f, inner.x, y, inner.width, vec![s(fit(&text, w), style)]);
            } else {
                draw_centered_line(f, inner.x, y, inner.width, spans);
            }
        } else if !spans.is_empty() {
            para(
                f,
                Rect::new(inner.x, y, inner.width, 1),
                vec![Line::from(spans)],
            );
        }
    }
}

#[derive(Clone, Copy)]
struct NexusListCols {
    name_w: usize,
    state_w: usize,
    show_state: bool,
    state_words: bool,
    endorse_w: usize,
    dl_w: usize,
}

/// Responsive NEXUS list columns: focus gutter 2, tier glyph 2, flexible
/// MOD name, STATE, ENDORSE, DOWNLOADS. Narrow cards drop the state words
/// first, then numbers, while keeping the name column readable.
fn nexus_list_cols(list_w: usize) -> NexusListCols {
    if list_w >= 48 {
        NexusListCols {
            name_w: list_w - 36,
            state_w: 13,
            show_state: true,
            state_words: true,
            endorse_w: 7,
            dl_w: 9,
        }
    } else if list_w >= 43 {
        NexusListCols {
            name_w: list_w - 31,
            state_w: 13,
            show_state: true,
            state_words: true,
            endorse_w: 5,
            dl_w: 6,
        }
    } else if list_w >= 32 {
        NexusListCols {
            name_w: list_w - 19,
            state_w: 1,
            show_state: true,
            state_words: false,
            endorse_w: 5,
            dl_w: 6,
        }
    } else if list_w >= 25 {
        NexusListCols {
            name_w: list_w - 13,
            state_w: 1,
            show_state: true,
            state_words: false,
            endorse_w: 0,
            dl_w: 6,
        }
    } else if list_w >= 18 {
        NexusListCols {
            name_w: list_w - 6,
            state_w: 1,
            show_state: true,
            state_words: false,
            endorse_w: 0,
            dl_w: 0,
        }
    } else {
        NexusListCols {
            name_w: list_w.saturating_sub(4).max(1),
            state_w: 0,
            show_state: false,
            state_words: false,
            endorse_w: 0,
            dl_w: 0,
        }
    }
}

fn nexus_list_header(cols: &NexusListCols) -> Line<'static> {
    let mut spans: Vec<Span<'static>> = vec![s("    ", Style::default())];
    spans.push(s(
        format!("{:<width$}", "MOD", width = cols.name_w),
        fg(FAINT),
    ));
    if cols.show_state {
        spans.push(s(" ", Style::default()));
        let hdr = if cols.state_words { "STATE" } else { "S" };
        spans.push(s(
            format!("{:<width$}", fit(hdr, cols.state_w), width = cols.state_w),
            fg(FAINT),
        ));
    }
    if cols.endorse_w > 0 {
        spans.push(s(" ", Style::default()));
        let hdr = if cols.endorse_w >= 7 {
            "ENDORSE"
        } else {
            "END"
        };
        spans.push(s(
            format!(
                "{:>width$}",
                fit(hdr, cols.endorse_w),
                width = cols.endorse_w
            ),
            fg(FAINT),
        ));
    }
    if cols.dl_w > 0 {
        spans.push(s(" ", Style::default()));
        let hdr = if cols.dl_w >= 9 { "DOWNLOADS" } else { "DOWN" };
        spans.push(s(
            format!("{:>width$}", fit(hdr, cols.dl_w), width = cols.dl_w),
            fg(FAINT),
        ));
    }
    Line::from(spans)
}

fn nexus_group_header(section: &NexusSection, count: usize, w: usize) -> Line<'static> {
    let label = format!("── {} · {} ", section.label(), count);
    let used = label.chars().count();
    let mut text = label;
    if used < w {
        text.push_str(&"─".repeat(w - used));
    } else {
        text = format!("── {} · {} ──", section.label(), count);
    }
    Line::from(s(fit(&text, w), fg(FAINT)))
}

/// Full STATE word + compact glyph + colour for a catalog row.
fn nexus_state_parts(m: &NexusMod, tier: Tier, app: &App) -> (String, String, Color) {
    if tier == Tier::PortedStack {
        return ("◆ framework".into(), "◆".into(), CYAN);
    }
    if let Some(entry) = manifest_match_entry(m, &app.repo.mods) {
        let kind = entry.effective_kind();
        let glyph = status_glyph(kind);
        return (
            format!("{glyph} {}", kind.word()),
            glyph.to_string(),
            status_color(kind),
        );
    }
    ("—".into(), "—".into(), FAINT)
}

/// Clickable filter chips under the search/sort row. Full captions compact to
/// `[g] cat: … · [a] short · [m] scope` and wrap only when a card is narrower
/// than the compact row.
fn draw_nexus_filter_bar(
    f: &mut Frame,
    app: &App,
    x: u16,
    y: u16,
    width: u16,
) -> u16 {
    if width == 0 {
        return 0;
    }
    let cat = app.category_filter_label();
    let adult_full = app.nexus.adult_filter.label();
    let adult_short = app.nexus.adult_filter.short_label();
    let scope = app.nexus.scope.label();
    let levels: [[String; 3]; 3] = [
        [
            format!("category: {cat}"),
            format!("content: {adult_full}"),
            format!("scope: {scope}"),
        ],
        [
            format!("cat: {cat}"),
            adult_short.to_string(),
            scope.to_string(),
        ],
        [cat.clone(), adult_short.to_string(), scope.to_string()],
    ];
    let keys = ['g', 'a', 'm'];
    let actions = [
        HitAction::Key('g'),
        HitAction::Key('a'),
        HitAction::Key('m'),
    ];
    let token_w = |label: &str| -> usize { 4 + label.chars().count() };
    let total = |labels: &[String; 3], gap: usize| -> usize {
        labels.iter().map(|l| token_w(l)).sum::<usize>() + gap * 2
    };
    let mut chosen = 2usize;
    let mut gap = 1usize;
    if total(&levels[0], 1) <= width as usize {
        chosen = 0;
        gap = 1;
    } else if total(&levels[0], 2) <= width as usize {
        chosen = 0;
        gap = 2;
    } else if total(&levels[1], 1) <= width as usize {
        chosen = 1;
        gap = 1;
    } else if total(&levels[1], 2) <= width as usize {
        chosen = 1;
        gap = 2;
    } else if total(&levels[2], 1) <= width as usize {
        chosen = 2;
        gap = 1;
    }
    let mut row = 0u16;
    let mut cx = 0usize;
    let mut rows = 1u16;
    for i in 0..3 {
        let mut label = levels[chosen][i].clone();
        let mut tw = token_w(&label);
        if cx == 0 && tw > width as usize {
            label = fit(&label, width.saturating_sub(4) as usize);
            tw = token_w(&label).min(width as usize);
        }
        if cx > 0 && cx + gap + tw > width as usize {
            row += 1;
            cx = 0;
            rows = rows.max(row + 1);
        }
        let rect = Rect::new(x + cx as u16, y + row, tw as u16, 1);
        app.add_hit(rect, actions[i]);
        let hover = app.hovered(rect);
        let active = match i {
            0 => app.nexus.category_filter.is_some(),
            1 => app.nexus.adult_filter != AdultFilter::All,
            _ => app.nexus.scope != NexusScope::All,
        };
        let bracket = if hover || active { YELLOW } else { FAINT };
        para(
            f,
            rect,
            vec![Line::from(vec![
                s("[", fg(bracket)),
                s(keys[i].to_string(), fg(YELLOW)),
                s("]", fg(bracket)),
                s(
                    format!(" {label}"),
                    if hover {
                        fg(YELLOW)
                    } else if active {
                        bold(TEXT)
                    } else {
                        fg(DIM)
                    },
                ),
            ])],
        );
        cx += tw + gap;
    }
    rows
}

fn draw_nexus_list(f: &mut Frame, app: &App, area: Rect) {
    // remember the list card rect so the mouse wheel can route over the list
    // vs the detail pane (set every frame; ui takes &App, hence RefCell)
    *app.nexus.list_rect.borrow_mut() = Some(area);
    let display = app.nexus_display_rows();
    let shown = display
        .iter()
        .filter(|r| matches!(r, NexusDisplayRow::Mod { .. }))
        .count();
    let total = app
        .nexus
        .catalog
        .as_ref()
        .map(|c| c.mods.len())
        .unwrap_or(0);
    let filter_active = !app.nexus.query.trim().is_empty()
        || app.nexus.tier_filter.is_some()
        || app
            .nexus
            .category_filter
            .as_deref()
            .map(|c| !c.trim().is_empty())
            .unwrap_or(false)
        || app.nexus.adult_filter != AdultFilter::All
        || app.nexus.scope != NexusScope::All;
    let title = if filter_active {
        format!("CATALOG · {shown}/{total}")
    } else {
        format!("CATALOG · {shown}")
    };
    let inner = panel(f, area, &title, true);
    let w = inner.width as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }

    // search input (left) + always-visible sort chip (right) on the first row
    let editing = app.nexus.editing_query;
    let query_txt = if editing {
        format!("{}█", app.nexus.query)
    } else if app.nexus.query.is_empty() {
        // keep the placeholder honest on narrow cards instead of mid-word `…`
        let room = {
            let sort_txt = format!("sort: {}", app.nexus.sort.label());
            let chip_w = 4 + sort_txt.chars().count();
            w.saturating_sub(chip_w + 2 + 4)
        };
        [
            "search name, author, summary, id",
            "search name, author, summary",
            "search…",
            "search",
        ]
        .into_iter()
        .find(|c| c.chars().count() <= room)
        .unwrap_or("")
        .to_string()
    } else {
        app.nexus.query.clone()
    };
    let sort_txt = format!("sort: {}", app.nexus.sort.label());
    let chip = format!("[s] {sort_txt}");
    let chip_w = chip.chars().count() as u16;
    let stay = w.saturating_sub(chip_w as usize + 2);
    let search_rect = Rect::new(inner.x, inner.y, stay.min(60) as u16, 1);
    let search_hover = app.hovered(search_rect);
    app.add_hit(search_rect, HitAction::Key('/'));
    let mut lb = Lb::new(app, inner.x, inner.y);
    lb = lb.text("[", fg(if search_hover { YELLOW } else { FAINT }));
    lb = lb.text("/", fg(YELLOW));
    lb = lb.text("] ", fg(if search_hover { YELLOW } else { FAINT }));
    lb = lb.text(
        fit(&query_txt, stay.saturating_sub(4)),
        if editing {
            Style::default().fg(TEXT).add_modifier(Modifier::BOLD)
        } else if app.nexus.query.is_empty() {
            fg(FAINT)
        } else {
            fg(TEXT)
        },
    );
    para(f, Rect::new(inner.x, inner.y, w as u16, 1), vec![lb.line()]);
    {
        let sx = inner.x + inner.width.saturating_sub(chip_w);
        let rect = Rect::new(sx, inner.y, chip_w, 1);
        app.add_hit(rect, HitAction::Key('s'));
        let hover = app.hovered(rect);
        para(
            f,
            rect,
            vec![Line::from(vec![
                s("[", fg(if hover { YELLOW } else { FAINT })),
                s("s", fg(YELLOW)),
                s("]", fg(if hover { YELLOW } else { FAINT })),
                s(
                    format!(" {sort_txt}"),
                    if hover { fg(TEXT) } else { fg(DIM) },
                ),
            ])],
        );
    }

    // clickable filter chips under search/sort
    let filter_rows = draw_nexus_filter_bar(f, app, inner.x, inner.y + 1, inner.width);
    let list_w = w.saturating_sub(2);
    let cols = nexus_list_cols(list_w);
    let header_y = inner.y + 1 + filter_rows;
    let rule_y = header_y + 1;
    let rows_y = rule_y + 1;
    let rows_top_rel = 1usize + filter_rows as usize + 2;
    let rows_h = h.saturating_sub(rows_top_rel);
    if header_y < inner.y + h as u16 {
        para(
            f,
            Rect::new(inner.x, header_y, inner.width, 1),
            vec![nexus_list_header(&cols)],
        );
    }
    if rule_y < inner.y + h as u16 {
        para(
            f,
            Rect::new(inner.x, rule_y, inner.width, 1),
            vec![Line::from(s("─".repeat(w), fg(BORDER)))],
        );
    }

    let sel_display = display
        .iter()
        .position(|r| matches!(r, NexusDisplayRow::Mod { global, .. } if *global == app.nexus.selected))
        .unwrap_or(0);
    let start = if rows_h == 0 {
        0
    } else {
        visible_window(sel_display, display.len(), rows_h)
    };

    if shown == 0 {
        if rows_h > 0 {
            let msg = fit("no mods match — press f", inner.width.saturating_sub(2) as usize);
            let pad = inner.width.saturating_sub(msg.chars().count() as u16) / 2;
            para(
                f,
                Rect::new(inner.x, rows_y, inner.width, 1),
                vec![Line::from(vec![
                    s(" ".repeat(pad as usize), Style::default()),
                    s(msg, fg(FAINT)),
                ])],
            );
        }
    } else if let Some(cat) = &app.nexus.catalog {
        let end = (start + rows_h).min(display.len());
        for (row_i, row) in display[start..end].iter().enumerate() {
            let y = rows_y + row_i as u16;
            match row {
                NexusDisplayRow::Header { section, count } => {
                    para(
                        f,
                        Rect::new(inner.x, y, inner.width, 1),
                        vec![nexus_group_header(section, *count, list_w)],
                    );
                }
                NexusDisplayRow::Mod {
                    global, catalog, ..
                } => {
                    let m = &cat.mods[*catalog];
                    let selected = *global == app.nexus.selected;
                    let rect = Rect::new(inner.x, y, inner.width, 1);
                    app.add_hit(rect, HitAction::SelectNexus(*global));
                    let hovered = app.hovered(rect) && !app.on_scrollbar();
                    let tier = app
                        .nexus
                        .classifications
                        .get(&m.mod_id)
                        .map(|c| c.tier)
                        .unwrap_or(Tier::Unknown);
                    let col = tier_color(tier);
                    let mut spans: Vec<Span<'static>> = Vec::new();
                    spans.push(s(
                        if selected {
                            "▌ "
                        } else if hovered {
                            "› "
                        } else {
                            "  "
                        },
                        fg(YELLOW),
                    ));
                    spans.push(tag(format!("{} ", tier.glyph()), col));
                    spans.push(s(
                        format!(
                            "{:<width$}",
                            fit(&m.name, cols.name_w),
                            width = cols.name_w
                        ),
                        Style::default()
                            .fg(if selected || hovered { YELLOW } else { TEXT })
                            .add_modifier(if selected {
                                Modifier::BOLD
                            } else {
                                Modifier::empty()
                            }),
                    ));
                    if cols.show_state {
                        let (full, glyph, scol) = nexus_state_parts(m, tier, app);
                        let state = if cols.state_words {
                            fit(&full, cols.state_w)
                        } else {
                            fit(&glyph, cols.state_w)
                        };
                        spans.push(s(" ", Style::default()));
                        spans.push(tag(
                            format!("{:<width$}", state, width = cols.state_w),
                            scol,
                        ));
                    }
                    if cols.endorse_w > 0 {
                        let val = human_num(m.endorsements.unwrap_or(0));
                        spans.push(s(" ", Style::default()));
                        spans.push(s(
                            format!(
                                "{:>width$}",
                                fit(&val, cols.endorse_w),
                                width = cols.endorse_w
                            ),
                            fg(DIM),
                        ));
                    }
                    if cols.dl_w > 0 {
                        let val = human_num(m.downloads.unwrap_or(0));
                        spans.push(s(" ", Style::default()));
                        spans.push(s(
                            format!(
                                "{:>width$}",
                                fit(&val, cols.dl_w),
                                width = cols.dl_w
                            ),
                            fg(FAINT),
                        ));
                    }
                    para(f, rect, vec![Line::from(spans)]);
                }
            }
        }
    }

    if inner.width > 1 && h > rows_top_rel {
        let sc = Rect::new(
            inner.x + inner.width - 1,
            inner.y + rows_top_rel as u16,
            1,
            (h - rows_top_rel) as u16,
        );
        panel_scroll(
            f,
            app,
            ScrollPane::NexusList,
            sc,
            display.len(),
            start,
            rows_h,
        );
    }
}


fn req_status_style(st: ReqStatus) -> (Color, &'static str) {
    match st {
        ReqStatus::Ok => (GREEN, "✓"),
        ReqStatus::Bump => (AMBER, "!"),
        ReqStatus::Missing => (MAGENTA, "✕"),
        ReqStatus::Info => (DIM, "·"),
    }
}

/// A clickable detail line. `spans` narrows which spans brighten/underline on
/// hover: the title row restyles only the name + `↗` (the tier badge keeps its
/// colour), single-purpose link lines (`[j] open in mods`, `[o] open mod page`)
/// take the whole line.
struct LinkHit {
    line: usize,
    action: HitAction,
    spans: Option<std::ops::RangeInclusive<usize>>,
}

impl LinkHit {
    fn line(line: usize, action: HitAction) -> LinkHit {
        LinkHit { line, action, spans: None }
    }
}

const DATE_FULL_W: usize = 10;
const DATE_SHORT_W: usize = 5;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum DateStyle {
    Full,
    Short,
    None,
}

struct VersionCols {
    ver_w: usize,
    size_w: usize,
    cat_w: usize,
    gap: &'static str,
    show_cat: bool,
    date: DateStyle,
}

fn human_bytes(b: u64) -> String {
    if b >= 1_073_741_824 {
        format!("{:.1} GB", b as f64 / 1_073_741_824.0)
    } else if b >= 1_048_576 {
        format!("{:.1} MB", b as f64 / 1_048_576.0)
    } else if b >= 1024 {
        format!("{:.0} KB", b as f64 / 1024.0)
    } else {
        format!("{b} B")
    }
}

/// Human file size from `sizeInBytes` (fallback: Nexus `size`, in KB).
fn file_size_text(f: &ModFile) -> String {
    if let Some(b) = f.size_in_bytes {
        human_bytes(b)
    } else if let Some(kb) = f.size {
        format!("{kb} KB")
    } else {
        "—".into()
    }
}

/// (full `YYYY-MM-DD`, short `MM-DD`) file date when any date field is present.
fn file_date_parts(f: &ModFile) -> Option<(String, String)> {
    let raw = f
        .uploaded_time
        .as_deref()
        .or(f.created_at.as_deref())
        .or(f.updated_at.as_deref())?;
    let full = raw.get(0..10).unwrap_or(raw);
    let short = full.get(5..10).unwrap_or(full);
    Some((full.to_string(), short.to_string()))
}

/// Computed columns for a compact file table: version / size / category / date,
/// dropping the date to `MM-DD` then category when `avail` is too narrow.
fn version_cols(files: &[&ModFile], avail: usize, gap: &'static str) -> VersionCols {
    let gap_w = gap.chars().count();
    let ver_w = files
        .iter()
        .map(|f| f.version.as_deref().unwrap_or("—").chars().count())
        .max()
        .unwrap_or(1)
        .clamp(1, 14);
    let size_w = files
        .iter()
        .map(|f| file_size_text(f).chars().count())
        .max()
        .unwrap_or(1)
        .clamp(1, 10);
    let cat_w = files
        .iter()
        .map(|f| f.category.as_deref().unwrap_or("").chars().count())
        .max()
        .unwrap_or(0)
        .clamp(0, 10);
    let has_dates = files.iter().any(|f| file_date_parts(f).is_some());
    let base = ver_w + gap_w + size_w;
    let with_cat = base + gap_w + cat_w;
    let mut cols = VersionCols {
        ver_w,
        size_w,
        cat_w,
        gap,
        show_cat: cat_w > 0 && avail >= with_cat,
        date: DateStyle::None,
    };
    // The live ModFile schema carries no date fields: only reserve the date
    // column when at least one row actually has one.
    if has_dates {
        let used = if cols.show_cat { with_cat } else { base };
        if avail >= used + gap_w + DATE_FULL_W {
            cols.date = DateStyle::Full;
        } else if avail >= used + gap_w + DATE_SHORT_W {
            cols.date = DateStyle::Short;
        }
    }
    cols
}

fn version_row_spans(
    f: &ModFile,
    cols: &VersionCols,
    ver_style: Style,
    rest_style: Style,
) -> Vec<Span<'static>> {
    let mut out: Vec<Span<'static>> = Vec::new();
    let ver = f.version.as_deref().unwrap_or("—");
    out.push(s(
        format!("{:<width$}", fit(ver, cols.ver_w), width = cols.ver_w),
        ver_style,
    ));
    out.push(s(cols.gap, fg(FAINT)));
    let size = file_size_text(f);
    out.push(s(
        format!("{:>width$}", fit(&size, cols.size_w), width = cols.size_w),
        rest_style,
    ));
    if cols.show_cat {
        out.push(s(cols.gap, fg(FAINT)));
        let cat = f.category.as_deref().unwrap_or("");
        out.push(s(
            format!("{:<width$}", fit(cat, cols.cat_w), width = cols.cat_w),
            rest_style,
        ));
    }
    if cols.date != DateStyle::None {
        let date_w = if cols.date == DateStyle::Full {
            DATE_FULL_W
        } else {
            DATE_SHORT_W
        };
        out.push(s(cols.gap, fg(FAINT)));
        match file_date_parts(f) {
            Some((full, short)) => {
                let txt = if cols.date == DateStyle::Full {
                    full
                } else {
                    short
                };
                out.push(s(
                    format!("{:<width$}", fit(&txt, date_w), width = date_w),
                    rest_style,
                ));
            }
            None => out.push(s(" ".repeat(date_w), Style::default())),
        }
    }
    out
}

/// NEXUS fixed bottom action bar: `[o] open` `[enter] versions` `[x] mods`
/// (`[x]` greyed without an installed counterpart), compacting labels when
/// the detail card is narrow.
fn draw_nexus_action_bar(f: &mut Frame, app: &App, inner: Rect, ay: u16, has_counterpart: bool) {
    let items = [
        BarItem { key: "o", enabled: true, action: HitAction::Key('o') },
        BarItem { key: "enter", enabled: true, action: HitAction::Enter },
        BarItem { key: "x", enabled: has_counterpart, action: HitAction::Key('x') },
    ];
    draw_action_bar(f, app, inner, ay, &items, NEXUS_BAR_LADDER);
}

/// Local version equality for highlighting the installed file: exact text or
/// the same parsed numeric version components.
fn versions_equal(a: &str, b: &str) -> bool {
    let a = a.trim().trim_start_matches('v');
    let b = b.trim().trim_start_matches('v');
    if a.eq_ignore_ascii_case(b) {
        return true;
    }
    let pa = crate::nexus::parse_version(a);
    let pb = crate::nexus::parse_version(b);
    !pa.is_empty() && pa == pb
}

/// The installed version of this candidate's manifest counterpart, when it is
/// actually installed on disk (deferred entries without
/// `installed_version` do not qualify).
fn installed_counterpart_version(app: &App) -> Option<String> {
    let (_, entry) = app.nexus_counterpart()?;
    if entry.effective_kind() != StatusKind::Installed {
        return None;
    }
    let version = if entry.installed_at_older() {
        entry
            .installed_version
            .clone()
            .filter(|v| !v.trim().is_empty())
            .unwrap_or_else(|| entry.version.clone())
    } else {
        entry.version.clone()
    };
    let version = version.trim().trim_start_matches('v').to_string();
    if version.is_empty() || version.eq_ignore_ascii_case("unknown") {
        None
    } else {
        Some(version)
    }
}

fn format_tags(names: &[String], width: usize) -> Vec<Line<'static>> {
    let parts: Vec<String> = names
        .iter()
        .filter_map(|n| {
            let t = n.as_str().trim().trim_start_matches('#');
            if t.is_empty() {
                None
            } else {
                Some(format!("#{t}"))
            }
        })
        .collect();
    if parts.is_empty() {
        return Vec::new();
    }
    let prefix = "tags  ";
    let body = parts.join(" · ");
    let body_w = width.saturating_sub(prefix.chars().count()).max(8);
    wrap(&body, body_w)
        .into_iter()
        .enumerate()
        .map(|(i, chunk)| {
            let lead = if i == 0 {
                prefix.to_string()
            } else {
                " ".repeat(prefix.chars().count())
            };
            Line::from(vec![s(lead, fg(DIM)), s(chunk, fg(DIM))])
        })
        .collect()
}

fn desc_bullet(line: &str) -> Option<(String, &str)> {
    for prefix in ["- ", "* ", "• ", "· ", "– ", "— "] {
        if let Some(rest) = line.strip_prefix(prefix) {
            return Some(("•".to_string(), rest.trim()));
        }
    }
    let mut digits = 0usize;
    for c in line.chars() {
        if c.is_ascii_digit() && digits < 3 {
            digits += 1;
        } else {
            break;
        }
    }
    if digits > 0 {
        let rest = &line[digits..];
        if let Some(body) = rest.strip_prefix(". ").or_else(|| rest.strip_prefix(") ")) {
            return Some((format!("{}.", &line[..digits]), body.trim()));
        }
    }
    None
}

fn is_desc_heading(line: &str) -> bool {
    let t = line.trim();
    let n = t.chars().count();
    if n == 0 || n > 64 {
        return false;
    }
    let mut letters = 0usize;
    let mut all_upper = true;
    for c in t.chars() {
        if c.is_alphabetic() {
            letters += 1;
            if !c.is_uppercase() {
                all_upper = false;
            }
        }
    }
    if letters > 0 && all_upper {
        return true;
    }
    t.ends_with(':') && n <= 48
}

/// Clean description text into readable styled lines: one blank line at most
/// between paragraphs, short all-caps/colon headings in bold TEXT, bullets and
/// numbered lines with a quiet marker and hanging indent.
fn description_lines(text: &str, width: usize) -> Vec<Line<'static>> {
    let w = width.max(8);
    let mut out: Vec<Line<'static>> = Vec::new();
    let mut prev_blank = true;
    let mut prev_heading = false;
    for raw in text.lines() {
        let t = raw.trim();
        if t.is_empty() {
            if !prev_blank {
                out.push(Line::from(""));
                prev_blank = true;
            }
            prev_heading = false;
            continue;
        }
        if prev_heading && !prev_blank {
            out.push(Line::from(""));
        }
        if let Some((marker, body)) = desc_bullet(t) {
            let lead = "  ";
            let marker_w = marker.chars().count();
            let avail = w.saturating_sub(lead.len() + marker_w + 1).max(8);
            let cont = format!("{}{} ", lead, " ".repeat(marker_w));
            let mut first = true;
            for chunk in wrap(body, avail) {
                if first {
                    out.push(Line::from(vec![
                        s(lead, Style::default()),
                        s(marker.clone(), fg(FAINT)),
                        s(" ", Style::default()),
                        s(chunk, fg(TEXT)),
                    ]));
                    first = false;
                } else {
                    out.push(Line::from(vec![
                        s(cont.clone(), Style::default()),
                        s(chunk, fg(TEXT)),
                    ]));
                }
            }
            prev_blank = false;
            prev_heading = false;
        } else if is_desc_heading(t) {
            for chunk in wrap(t, w) {
                out.push(Line::from(s(chunk, bold(TEXT))));
            }
            prev_blank = false;
            prev_heading = true;
        } else {
            for chunk in wrap(t, w) {
                out.push(Line::from(s(chunk, fg(TEXT))));
            }
            prev_blank = false;
            prev_heading = false;
        }
    }
    let is_blank = |l: &Line<'_>| l.spans.iter().all(|sp| sp.content.trim().is_empty());
    while out.last().map(is_blank).unwrap_or(false) {
        out.pop();
    }
    out
}

fn draw_nexus_detail(f: &mut Frame, app: &App, area: Rect) {
    let inner = panel(f, area, "CANDIDATE", false);
    let w = inner.width.saturating_sub(2) as usize;
    let h = inner.height as usize;
    if w == 0 || h == 0 {
        return;
    }
    let Some((m, class)) = app.nexus_selected() else {
        para(f, inner, vec![Line::from(s("nothing selected", fg(FAINT)))]);
        return;
    };
    let class = match class {
        Some(c) => c,
        None => {
            para(f, inner, vec![Line::from(s("no classification", fg(FAINT)))]);
            return;
        }
    };
    let counterpart = app.nexus_counterpart();
    let installed_ver = installed_counterpart_version(app);

    // fixed action bar
    let action_h: usize = if h >= 4 { 2 } else { 0 };
    let content_h = h.saturating_sub(action_h);
    if action_h > 0 {
        let rule_y = inner.y + (h - 2) as u16;
        para(
            f,
            Rect::new(inner.x, rule_y, inner.width, 1),
            vec![Line::from(s("─".repeat(inner.width as usize), fg(BORDER)))],
        );
        draw_nexus_action_bar(
            f,
            app,
            inner,
            inner.y + (h - 1) as u16,
            counterpart.is_some(),
        );
    }

    let col = tier_color(class.tier);
    let mut lines: Vec<Line<'static>> = Vec::new();
    let mut click_targets: Vec<LinkHit> = Vec::new();

    // 1. identity: name + tier tag, then quiet key hint, author · modId · latest · updated
    let title = vec![
        s(fit(&m.name, w.saturating_sub(22)), fg(TEXT)),
        s(" ↗", fg(FAINT)),
    ];
    let badge = vec![tag(
        format!("{} {}", class.tier.glyph(), class.tier.label()),
        col,
    )];
    lines.push(row_split(title, badge, w));
    click_targets.push(LinkHit {
        line: 0,
        action: HitAction::Key('o'),
        spans: Some(0..=1),
    });

    let hint = "[enter] versions · [o] browser · [g] category · [a] content";
    if w >= hint.chars().count() {
        lines.push(Line::from(s(hint, fg(FAINT))));
    } else if w >= 30 {
        lines.push(Line::from(s(
            "[enter] versions · [o] browser",
            fg(FAINT),
        )));
        lines.push(Line::from(s("[g] category · [a] content", fg(FAINT))));
    }

    let mut ident: Vec<String> = Vec::new();
    if let Some(a) = &m.author {
        if !a.trim().is_empty() {
            ident.push(a.trim().to_string());
        }
    }
    ident.push(format!("#{}", m.mod_id));
    for chunk in wrap(&ident.join(" · "), w) {
        lines.push(Line::from(s(chunk, fg(DIM))));
    }
    let mut ident_meta: Vec<String> = Vec::new();
    if let Some(v) = &m.version {
        ident_meta.push(format!("latest v{v}"));
    }
    if let Some(upd) = &m.updated_at {
        let date = upd.get(0..10).unwrap_or(upd);
        ident_meta.push(format!("updated {date}"));
    }
    if !ident_meta.is_empty() {
        for chunk in wrap(&ident_meta.join(" · "), w) {
            lines.push(Line::from(s(chunk, fg(DIM))));
        }
    }

    let cat_line = m
        .category_or_mod_category()
        .map(|c| clean_markup(&c))
        .filter(|c| !c.trim().is_empty());
    let adult = m.adult_content.unwrap_or(false);
    if cat_line.is_some() || adult {
        let badge_w = if adult { 5 } else { 0 };
        let mut spans: Vec<Span<'static>> = Vec::new();
        if let Some(cat) = &cat_line {
            spans.push(s(fit(cat, w.saturating_sub(badge_w)), fg(FAINT)));
        }
        if adult {
            if !spans.is_empty() {
                spans.push(s("  ", Style::default()));
            }
            spans.push(tag("18+", AMBER));
        }
        lines.push(Line::from(spans));
    }
    let tags = m.tag_names();
    lines.extend(format_tags(&tags, w));

    let end_txt = format!("{}", human_num(m.endorsements.unwrap_or(0)));
    let dl_txt = format!("{}", human_num(m.downloads.unwrap_or(0)));
    if "endorsements ".len() + end_txt.len() + 3 + "downloads ".len() + dl_txt.len() <= w {
        lines.push(Line::from(vec![
            s("endorsements ", fg(DIM)),
            s(end_txt, fg(TEXT)),
            s("   downloads ", fg(DIM)),
            s(dl_txt, fg(TEXT)),
        ]));
    } else {
        lines.push(Line::from(vec![
            s("endorsements ", fg(DIM)),
            s(end_txt, fg(TEXT)),
        ]));
        lines.push(Line::from(vec![
            s("downloads ", fg(DIM)),
            s(dl_txt, fg(TEXT)),
        ]));
    }

    // 2. INSTALLED / MANIFEST COUNTERPART (only when the manifest matches)
    if let Some((_, entry)) = counterpart {
        lines.push(Line::from(""));
        let ekind = entry.effective_kind();
        let heading = match ekind {
            StatusKind::Installed => "INSTALLED COUNTERPART",
            _ => "MANIFEST COUNTERPART",
        };
        lines.push(section(heading));
        let ccol = status_color(ekind);
        let status_txt = format!("{} {}", status_glyph(ekind), ekind.label());
        let sw = status_txt.chars().count();
        let name_budget = w.saturating_sub(sw + 3);
        lines.push(row_left_right(
            vec![
                s("  ", Style::default()),
                s(fit(&entry.name, name_budget), fg(TEXT)),
            ],
            vec![tag(status_txt, ccol)],
            w,
        ));
        let tracked = format!("tracked v{}", entry.version);
        let latest = match &m.version {
            Some(v) => format!("latest v{v}"),
            None => "latest ?".into(),
        };
        lines.push(row_left_right(
            vec![s("  ", Style::default()), s(tracked, fg(DIM))],
            vec![s(latest, fg(DIM))],
            w,
        ));
        let j_link: Vec<Span<'static>> = vec![
            s("[", fg(FAINT)),
            s("x", fg(YELLOW)),
            s("]", fg(FAINT)),
            s(" open in mods", fg(DIM)),
        ];
        let j_idx = lines.len();
        if "FRAMEWORK FLOOR".len() + 1 + spans_width(&j_link) <= w {
            lines.push(Line::from(
                row_left_right(vec![s("FRAMEWORK FLOOR", fg(DIM))], j_link, w).spans,
            ));
            click_targets.push(LinkHit::line(j_idx, HitAction::Key('x')));
            lines.extend(framework_floor_lines(app, entry, w));
        } else {
            lines.push(section("FRAMEWORK FLOOR"));
            lines.extend(framework_floor_lines(app, entry, w));
            let j_idx = lines.len();
            let mut row = vec![s("  ", Style::default())];
            row.extend(j_link);
            lines.push(Line::from(row));
            click_targets.push(LinkHit::line(j_idx, HitAction::Key('x')));
        }
    }

    // 3. VERSIONS: unprobed CTA or compact probed table (newest first)
    lines.push(Line::from(""));
    lines.push(section("VERSIONS"));
    match app.nexus.files.get(m.mod_id) {
        None => {
            let idx = lines.len();
            let prefix = vec![
                s("  ", Style::default()),
                s("[", fg(FAINT)),
                s("enter", fg(YELLOW)),
                s("]", fg(FAINT)),
                s(" probe versions", fg(DIM)),
            ];
            let suffix = " · 1 API call";
            if w >= 24 + suffix.chars().count() {
                let mut row = prefix;
                row.push(s(suffix, fg(FAINT)));
                lines.push(Line::from(row));
                click_targets.push(LinkHit::line(idx, HitAction::Key('v')));
                click_targets.push(LinkHit::line(idx, HitAction::Enter));
            } else {
                lines.push(Line::from(prefix));
                click_targets.push(LinkHit::line(idx, HitAction::Key('v')));
                click_targets.push(LinkHit::line(idx, HitAction::Enter));
                let idx2 = lines.len();
                lines.push(Line::from(vec![s("    · 1 API call", fg(FAINT))]));
                click_targets.push(LinkHit::line(idx2, HitAction::Key('v')));
                click_targets.push(LinkHit::line(idx2, HitAction::Enter));
            }
        }
        Some(entry) if entry.files.is_empty() => {
            lines.push(Line::from(s("  no files listed in the cache", fg(FAINT))));
            let idx = lines.len();
            lines.push(Line::from(vec![
                s("  ", Style::default()),
                s("[", fg(FAINT)),
                s("R", fg(YELLOW)),
                s("]", fg(FAINT)),
                s(" reprobe", fg(DIM)),
            ]));
            click_targets.push(LinkHit::line(idx, HitAction::Key('R')));
        }
        Some(entry) => {
            let ordered = crate::nexus::files_newest_first(&entry.files);
            let shown_files: Vec<&ModFile> = ordered.iter().take(5).copied().collect();
            let cols = version_cols(&shown_files, w.saturating_sub(2), "  ");
            for (row_i, file) in shown_files.iter().enumerate() {
                let newest = row_i == 0;
                let is_installed = installed_ver
                    .as_deref()
                    .and_then(|iv| {
                        file.version
                            .as_deref()
                            .map(|v| versions_equal(v, iv))
                    })
                    .unwrap_or(false);
                let mut spans: Vec<Span<'static>> = Vec::new();
                spans.push(s(
                    if is_installed {
                        "● "
                    } else if newest {
                        "▶ "
                    } else {
                        "  "
                    },
                    if is_installed {
                        bold(GREEN)
                    } else if newest {
                        bold(YELLOW)
                    } else {
                        fg(FAINT)
                    },
                ));
                spans.extend(version_row_spans(
                    *file,
                    &cols,
                    if newest && !is_installed {
                        bold(YELLOW)
                    } else if is_installed {
                        bold(GREEN)
                    } else {
                        fg(TEXT)
                    },
                    if is_installed { fg(GREEN) } else { fg(DIM) },
                ));
                lines.push(Line::from(spans));
            }
            let hidden = ordered.len().saturating_sub(shown_files.len());
            if hidden > 0 {
                lines.push(Line::from(vec![
                    s("  ", Style::default()),
                    s(format!("+{hidden} older"), fg(FAINT)),
                ]));
            }
            let idx = lines.len();
            lines.push(Line::from(vec![
                s("  ", Style::default()),
                s("[", fg(FAINT)),
                s("R", fg(YELLOW)),
                s("]", fg(FAINT)),
                s(" reprobe", fg(DIM)),
            ]));
            click_targets.push(LinkHit::line(idx, HitAction::Key('R')));
        }
    }

    // 4. classification reasons, soft flags, requirements, DLC, summary/description
    let primary: Vec<&String> = class
        .reasons
        .iter()
        .filter(|r| !class.soft.iter().any(|s| s == *r))
        .collect();
    if !primary.is_empty() {
        lines.push(Line::from(""));
        lines.push(section("CLASSIFICATION"));
        for reason in primary {
            for (i, chunk) in wrap(reason, w.saturating_sub(6)).into_iter().enumerate() {
                lines.push(Line::from(vec![
                    s(if i == 0 { "  " } else { "    " }, Style::default()),
                    s(chunk, fg(TEXT)),
                ]));
            }
        }
    }
    if !class.soft.is_empty() {
        lines.push(Line::from(""));
        lines.push(section("SOFT FLAGS"));
        for flag in &class.soft {
            for (i, chunk) in wrap(flag, w.saturating_sub(6)).into_iter().enumerate() {
                lines.push(Line::from(vec![
                    tag(if i == 0 { "  ! " } else { "    " }, AMBER),
                    s(chunk, fg(DIM)),
                ]));
            }
        }
    }

    if !class.reqs.is_empty() {
        lines.push(Line::from(""));
        lines.push(section("REQUIREMENTS"));
        for r in &class.reqs {
            let (c, glyph) = req_status_style(r.status);
            let text = format!("{} — {}", r.name, r.detail);
            for (i, chunk) in wrap(&text, w.saturating_sub(6)).into_iter().enumerate() {
                lines.push(Line::from(vec![
                    tag(
                        if i == 0 {
                            format!("  {glyph} ")
                        } else {
                            "    ".to_string()
                        },
                        c,
                    ),
                    s(
                        chunk,
                        if r.status == ReqStatus::Missing {
                            fg(c)
                        } else {
                            fg(TEXT)
                        },
                    ),
                ]));
            }
        }
    }

    let dlc = m.dlc_names();
    if !dlc.is_empty() {
        lines.push(Line::from(""));
        lines.push(section("DLC"));
        for d in dlc {
            lines.push(Line::from(vec![
                s("  ", Style::default()),
                s(fit(&d, w.saturating_sub(4)), fg(DIM)),
            ]));
        }
    }

    let clean_summary = m.summary.as_deref().map(clean_markup);
    if let Some(summary) = &clean_summary {
        let summary = summary.trim();
        if !summary.is_empty() {
            lines.push(Line::from(""));
            lines.push(section("SUMMARY"));
            for chunk in wrap(summary, w.saturating_sub(2)) {
                lines.push(Line::from(vec![
                    s("▎ ", fg(DIM)),
                    s(chunk, fg(TEXT)),
                ]));
            }
        }
    }
    if let Some(desc) = m.description.as_deref().map(clean_markup) {
        let desc = desc.trim();
        if !desc.is_empty() && desc != clean_summary.as_deref().unwrap_or("").trim() {
            lines.push(Line::from(""));
            lines.push(section("DESCRIPTION"));
            lines.extend(description_lines(desc, w));
        }
    }

    let total = lines.len();
    let start = app.nexus.detail_scroll.min(total.saturating_sub(1));
    // Clickable URL / block links only while inside the visible window
    for hit in click_targets {
        let idx = hit.line;
        if idx >= start && idx < start + content_h {
            let y = inner.y + (idx - start) as u16;
            let rect = Rect::new(inner.x, y, w as u16, 1);
            app.add_hit(rect, hit.action);
            // links underline (and brighten) under the pointer — only the spans
            // this link owns, so the title's tier badge stays untouched
            if app.hovered(rect) {
                if let Some(line) = lines.get_mut(idx) {
                    for (i, span) in line.spans.iter_mut().enumerate() {
                        if hit.spans.as_ref().map(|r| r.contains(&i)).unwrap_or(true) {
                            span.style = span
                                .style
                                .patch(fg(TEXT).add_modifier(Modifier::UNDERLINED));
                        }
                    }
                }
            }
        }
    }
    let visible: Vec<Line<'static>> = lines.into_iter().skip(start).take(content_h).collect();
    para(f, Rect::new(inner.x, inner.y, w as u16, content_h as u16), visible);
    if total > content_h && w > 1 {
        let sc = Rect::new(inner.x + inner.width - 1, inner.y, 1, content_h as u16);
        panel_scroll(f, app, ScrollPane::NexusDetail, sc, total, start, content_h);
    }
}

// ----------------------------------------------------------------- overlays

/// Shared popup bounds: content-sized, centred popups on the terminal default
/// background, capped below the page container's max width and a partial
/// screen height so no modal becomes an empty full-screen box.
const POPUP_MAX_W: u16 = 100;
const POPUP_MAX_H: u16 = 36;
const POPUP_MIN_W: u16 = 28;
const POPUP_MIN_H: u16 = 5;
/// Inner horizontal breathing room between the border and the content.
const POPUP_PAD_X: u16 = 2;
/// Gap between clickable tokens in a centred action row.
const ACTION_GAP: u16 = 4;
const CONFIRM_MAX_CONTENT_W: u16 = 72;
const CONSOLE_MAX_ROWS: usize = 18;
const REPORT_MAX_ROWS: usize = 18;

fn center_y(y0: u16, inner_h: u16, h: u16) -> u16 {
    y0 + inner_h.saturating_sub(h) / 2
}

/// Largest popup outer width that still leaves a 2-cell margin inside `area`.
fn popup_max_w(area: Rect) -> u16 {
    POPUP_MAX_W
        .min(area.width.saturating_sub(4))
        .max(POPUP_MIN_W.min(area.width))
}

/// Largest popup outer height that still leaves a 2-row margin inside `area`.
fn popup_max_h(area: Rect) -> u16 {
    POPUP_MAX_H
        .min(area.height.saturating_sub(4))
        .max(POPUP_MIN_H.min(area.height))
}

/// Content width budget (inside border + 2-column padding) for a popup in
/// `area`; wrapped lines are measured against this so they always fit.
fn popup_content_w(area: Rect, preferred: u16) -> u16 {
    let max_inner = popup_max_w(area).saturating_sub(2 + POPUP_PAD_X * 2);
    let min_inner = POPUP_MIN_W
        .saturating_sub(2 + POPUP_PAD_X * 2)
        .min(max_inner);
    preferred.clamp(min_inner, max_inner.max(min_inner))
}

/// Content height budget for a popup in `area`.
fn popup_content_h(area: Rect, preferred: u16) -> u16 {
    let max_inner = popup_max_h(area).saturating_sub(2).max(1);
    preferred.min(max_inner).max(1)
}

/// Shared popup rect: content-sized, centred with the same integer-floor rule
/// as every other centred element, capped to the popup bounds.
fn popup_rect(area: Rect, content_w: u16, content_h: u16) -> Rect {
    let max_w = popup_max_w(area);
    let max_h = popup_max_h(area);
    let min_w = POPUP_MIN_W.min(max_w);
    let min_h = POPUP_MIN_H.min(max_h);
    let w = content_w
        .saturating_add(2 + POPUP_PAD_X * 2)
        .clamp(min_w, max_w.max(min_w));
    let h = content_h.saturating_add(2).clamp(min_h, max_h.max(min_h));
    Rect::new(
        center_x(area.x, area.width, w),
        center_y(area.y, area.height, h),
        w,
        h,
    )
}

/// Draw the shared popup chrome — Clear, thin single-line border on the
/// terminal default background, centred fitted border title — and return
/// `(outer, content)` where `content` is the padded inner rect callers render
/// into.
fn popup(
    f: &mut Frame,
    area: Rect,
    title: &str,
    content_w: u16,
    content_h: u16,
) -> (Rect, Rect) {
    let outer = popup_rect(area, content_w, content_h);
    f.render_widget(Clear, outer);
    let shown_title = fit(title, outer.width.saturating_sub(4) as usize);
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(BORDER_HI))
        .style(Style::default().fg(TEXT))
        .title(
            Line::from(Span::styled(
                format!(" {shown_title} "),
                Style::default().fg(DIM),
            ))
            .centered(),
        );
    let inner = block.inner(outer);
    f.render_widget(block, outer);
    let pad = POPUP_PAD_X.min(inner.width / 2);
    let content = Rect::new(
        inner.x + pad,
        inner.y,
        inner.width.saturating_sub(pad * 2),
        inner.height,
    );
    (outer, content)
}

fn action_token_w(key: &str, label: &str) -> u16 {
    (key.chars().count() + 2 + label.chars().count()) as u16
}

/// Width of one centred action row (tokens separated by `ACTION_GAP`, optional
/// trailing counter separated by the same gap).
fn action_row_w(tokens: &[(&str, &str)], trailing: Option<&str>) -> u16 {
    let widths: Vec<u16> = tokens
        .iter()
        .map(|(key, label)| action_token_w(key, label))
        .collect();
    let mut total = row_width(&widths, ACTION_GAP);
    if let Some(t) = trailing {
        total = total
            .saturating_add(ACTION_GAP)
            .saturating_add(t.chars().count() as u16);
    }
    total
}

/// One centred, clickable `[key] label` action row shared by the confirm
/// modal and the list popup footers. Each token registers its own hit rect.
fn draw_centered_actions(
    f: &mut Frame,
    app: &App,
    content: Rect,
    y: u16,
    tokens: &[(&str, &str, HitAction, bool)],
    trailing: Option<&str>,
) {
    if tokens.is_empty() || content.width == 0 {
        return;
    }
    let widths: Vec<u16> = tokens
        .iter()
        .map(|(key, label, _, _)| action_token_w(key, label))
        .collect();
    let mut total = row_width(&widths, ACTION_GAP);
    let trail = trailing.map(|t| t.chars().count() as u16);
    if let Some(tw) = trail {
        total = total.saturating_add(ACTION_GAP).saturating_add(tw);
    }
    let mut x = center_x(content.x, content.width, total.min(content.width));
    for ((key, label, action, primary), w) in tokens.iter().zip(widths.iter().copied()) {
        if x + w > content.x + content.width {
            break;
        }
        let rect = Rect::new(x, y, w, 1);
        app.add_hit(rect, *action);
        let hover = app.hovered(rect);
        let bracket = if hover { YELLOW } else { FAINT };
        let label_style = if hover {
            fg(TEXT)
        } else if *primary {
            Style::default().fg(YELLOW).add_modifier(Modifier::BOLD)
        } else {
            fg(DIM)
        };
        para(
            f,
            rect,
            vec![Line::from(vec![
                s("[", fg(bracket)),
                s(*key, fg(YELLOW)),
                s("]", fg(bracket)),
                s(label.to_string(), label_style),
            ])],
        );
        x += w + ACTION_GAP;
    }
    if let (Some(t), Some(tw)) = (trailing, trail) {
        if x + tw <= content.x + content.width {
            para(
                f,
                Rect::new(x, y, tw, 1),
                vec![Line::from(s(t.to_string(), fg(FAINT)))],
            );
        }
    }
}

/// Scroll-and-close footer shared by the console and report overlays.
fn popup_scroll_footer() -> Vec<Span<'static>> {
    let mut foot: Vec<Span<'static>> = Vec::new();
    foot.extend(key_spans("↑ ↓ / PgUp PgDn"));
    foot.push(s(" scroll", fg(FAINT)));
    foot.push(s("   ", Style::default()));
    foot.extend(key_spans("esc"));
    foot.push(s(" close", fg(DIM)));
    foot
}

fn draw_help(f: &mut Frame, app: &App, area: Rect, scroll: usize) {
    const MIN_KEY_COL: u16 = 14;
    let intro = "MACWALL-TUI — terminal console for the Cyberpunk 2077 Epic 2.5 macOS toolkit";
    let rows: &[(&str, &str)] = &[
        ("1-4", "jump to OVERVIEW, MODS, NEXUS, PERF · esc returns to the hero"),
        ("PERF", "settings presets + benchmark history for the game: measures its benchmark runs and applies presets to UserSettings.json · the MacWall Observer plugin is a separate, measure-only observer"),
        ("tab", "cycle sections · arrows or h j k l move focus on the hero"),
        ("enter", "hero: open the focused card · NEXUS: probe/versions · modal: confirm"),
        ("m / n", "hero + overview: launch modded / launch vanilla (asks first)"),
        ("e", "hero: edit extra launch args"),
        ("?", "toggle this help"),
        ("", ""),
        ("mouse", "click tabs, hero cards, launch buttons, chips, rows and footer keys"),
        ("wheel", "scroll the detail pane (MODS / NEXUS)"),
        ("", ""),
        ("q / esc", "close overlay or quit (esc on a tab returns to the hero)"),
        ("/", "type to filter (enter or esc to finish)"),
        ("f", "MODS: cycle status filter · NEXUS: cycle tier filter"),
        ("g", "NEXUS: category filter picker (all / category)"),
        ("a", "NEXUS: cycle adult content filter · MODS: add the selected mod"),
        ("m", "NEXUS: cycle scope (all / frameworks / my mods / other mods)"),
        ("r", "OVERVIEW: reload state · MODS: remove from next boot · NEXUS: refresh catalog"),
        ("s", "NEXUS: cycle sort (endorsements, downloads, updated, name)"),
        ("o", "NEXUS: open the selected mod in the browser"),
        ("v", "NEXUS: versions modal (probe if uncached) · MODS: matching candidate versions"),
        ("R", "NEXUS: reprobe versions cache for the selected mod (nexus_files.py --refresh)"),
        ("x", "MODS: search NEXUS for the selected mod · NEXUS: open counterpart in MODS"),
        ("[ ]", "MODS / NEXUS: scroll the detail panel (also PgUp / PgDn)"),
        ("c", "open the running / last job console"),
        ("v / p", "OVERVIEW: run scripts/verify.sh or tools/preflight.py"),
        ("a / b / r", "PERF: ↑↓ selects a preset · a apply · b rollback · r rescan state"),
        ("↑↓", "versions / category modal: move the selection"),
        ("enter / esc", "modal: choose / close · confirm modal: start / cancel"),
    ];
    let key_col = rows
        .iter()
        .filter(|(k, _)| !k.is_empty())
        .map(|(k, _)| spans_width(&key_spans(k)) as u16)
        .max()
        .unwrap_or(MIN_KEY_COL)
        .max(MIN_KEY_COL);
    let running = match &app.job {
        Some(j) if j.running() => format!("{} (c for console)", j.title),
        Some(j) => format!("last job: {} → exit {}", j.title, j.code.unwrap_or(-1)),
        None => "nothing running".into(),
    };
    let status: [(&str, String); 3] = [
        ("running", running),
        ("repo", shorten_home(&app.root.to_string_lossy())),
        ("game", shorten_home(&app.repo.game.to_string_lossy())),
    ];
    let natural = rows
        .iter()
        .map(|(k, d)| {
            let kw = if k.is_empty() {
                0
            } else {
                spans_width(&key_spans(k)) as u16
            };
            key_col.max(kw) + d.chars().count() as u16
        })
        .chain(std::iter::once(intro.chars().count() as u16))
        .chain(status.iter().map(|(_, value)| 9 + value.chars().count() as u16))
        .max()
        .unwrap_or(0);
    let content_w = popup_content_w(area, natural);
    let w = content_w as usize;
    let desc_w = (content_w as usize).saturating_sub(key_col as usize).max(8);

    let mut lines: Vec<Line<'static>> = Vec::new();
    for chunk in wrap(intro, w) {
        lines.push(Line::from(s(chunk, fg(DIM))));
    }
    lines.push(Line::from(""));
    for (key, desc) in rows {
        if key.is_empty() {
            lines.push(Line::from(""));
            continue;
        }
        for (i, chunk) in wrap(desc, desc_w).into_iter().enumerate() {
            let mut spans: Vec<Span<'static>> = Vec::new();
            if i == 0 {
                let ks = key_spans(key);
                let used = spans_width(&ks) as u16;
                spans.extend(ks);
                spans.push(s(
                    " ".repeat(key_col.saturating_sub(used) as usize),
                    Style::default(),
                ));
            } else {
                spans.push(s(" ".repeat(key_col as usize), Style::default()));
            }
            spans.push(s(fit(&chunk, desc_w), fg(DIM)));
            lines.push(Line::from(spans));
        }
    }
    lines.push(Line::from(""));
    for (label, value) in &status {
        let budget = w.saturating_sub(9);
        lines.push(Line::from(vec![
            s(format!("{label:<8} "), fg(FAINT)),
            s(fit(value, budget), fg(DIM)),
        ]));
    }
    // Two-column table with one stable key column; the whole block is centred
    // by its widest line inside the content rect.
    let block_w = lines
        .iter()
        .map(|l| {
            l.spans
                .iter()
                .map(|sp| sp.content.chars().count())
                .sum::<usize>()
        })
        .max()
        .unwrap_or(0)
        .min(content_w as usize) as u16;
    let content_h = popup_content_h(area, lines.len() as u16);
    let (outer, content) = popup(f, area, "KEYS", content_w, content_h);
    add_outside_hits(app, area, outer, HitAction::Esc);
    let h = content.height as usize;
    let start = scroll.min(lines.len().saturating_sub(h));
    let visible: Vec<Line<'static>> = lines.into_iter().skip(start).take(h).collect();
    let bx = center_x(content.x, content.width, block_w);
    para(f, Rect::new(bx, content.y, block_w, content.height), visible);
}

fn draw_confirm(f: &mut Frame, app: &App, area: Rect, action: &ConfirmAction) {
    let message: Vec<String> = match action {
        ConfirmAction::Admit { id, name } => vec![
            format!("Stage “{name}” ({id}) into the game install."),
            "macwall_admit will snapshot first, stage atomically, run the".into(),
            "compatibility rules, tweak_lint, scc and preflight, then write".into(),
            format!("out/macwall/admit-{id}.report.md."),
        ],
        ConfirmAction::LaunchModded => vec![
            format!("Start modded: {}", app.launch_command_preview(0)),
            "The game window will take over the display.".into(),
            "MACWALL-TUI keeps running and shows the session in the page header (and on the hero)."
                .into(),
        ],
        ConfirmAction::LaunchVanilla => vec![
            format!("Start vanilla: {}", app.launch_command_preview(1)),
            "The game window will take over the display.".into(),
            "MACWALL-TUI keeps running and shows the session in the page header (and on the hero)."
                .into(),
        ],
        ConfirmAction::RefreshNexus => vec![
            "Refresh up to 500 mods into the Nexus explorer index (GraphQL v2).".into(),
            "Metadata first, then batched detail upgrades for prioritized fresh mods.".into(),
            "Paced, resumable and quota-aware; nothing is installed or downloaded.".into(),
        ],
        ConfirmAction::Preflight => vec![
            "Run tools/preflight.py across the dylibs in out/ (no game launch).".into(),
            "Static checks only; results land in out/infra/preflight.json.".into(),
        ],
        ConfirmAction::Verify => vec![
            "Run scripts/verify.sh read-only against the game install.".into(),
            "Checks the binary UUID, installed frameworks, codesign and config.".into(),
        ],
        ConfirmAction::PerfApply { id, label } => vec![
            format!("Apply preset “{label}” ({id}) to UserSettings.json."),
            "The game must be closed — presets are locked while a session runs.".into(),
            "tools/perf_bench.py backs up UserSettings.json first, then writes the changed keys and refreshes out/perf/state.json.".into(),
        ],
        ConfirmAction::PerfRollback => vec![
            "Restore UserSettings.json from the newest backup in out/perf/backups/.".into(),
            "The game must be closed — a running session would overwrite the restore.".into(),
            "tools/perf_bench.py makes a backup first, copies it back atomically and refreshes out/perf/state.json.".into(),
        ],
    };
    let mut natural = action_row_w(&[("y", " confirm"), ("n", " cancel")], None);
    for m in &message {
        natural = natural.max(m.chars().count() as u16);
    }
    let content_w = popup_content_w(area, natural.min(CONFIRM_MAX_CONTENT_W));
    let mut lines: Vec<String> = Vec::new();
    for m in &message {
        lines.extend(wrap(m, content_w as usize));
    }
    let content_h = (lines.len() + 2) as u16; // wrapped copy + blank + action row
    let title = action.title();
    let (outer, content) = popup(f, area, &title, content_w, content_h);
    add_outside_hits(app, area, outer, HitAction::Esc);
    let shown_h = content.height as usize;
    for (i, line) in lines.iter().take(shown_h.saturating_sub(2)).enumerate() {
        draw_centered_line(
            f,
            content.x,
            content.y + i as u16,
            content.width,
            vec![s(line.clone(), fg(TEXT))],
        );
    }
    let ay = content.y + content.height.saturating_sub(1);
    draw_centered_actions(
        f,
        app,
        content,
        ay,
        &[
            ("y", " confirm", HitAction::Key('y'), true),
            ("n", " cancel", HitAction::Key('n'), false),
        ],
        None,
    );
}

fn draw_console(f: &mut Frame, app: &App, area: Rect) {
    let Some(job) = &app.job else {
        return;
    };
    let title = if job.running() {
        format!("{} · running", job.title)
    } else {
        format!("{} · exit {}", job.title, job.code.unwrap_or(-1))
    };
    let foot = popup_scroll_footer();
    let foot_w = spans_width(&foot) as u16;
    let longest = job
        .lines
        .iter()
        .map(|l| l.chars().count())
        .max()
        .unwrap_or(0);
    let natural = (longest as u16)
        .max(foot_w)
        .max(title.chars().count() as u16 + 4)
        .max(40);
    let content_w = popup_content_w(area, natural);
    let mut lines: Vec<Line<'static>> = Vec::new();
    for raw in &job.lines {
        let col = if raw.starts_with('✓') || raw.to_lowercase().contains("pass") {
            GREEN
        } else if raw.starts_with('✗')
            || raw.to_lowercase().contains("fail")
            || raw.to_lowercase().contains("error")
        {
            RED
        } else if raw.starts_with("Fetched") || raw.starts_with("▶") {
            CYAN
        } else {
            TEXT
        };
        for chunk in wrap(raw, content_w as usize) {
            lines.push(Line::from(s(chunk, fg(col))));
        }
    }
    if lines.is_empty() {
        lines.push(Line::from(s("(no output yet)", fg(FAINT))));
    }
    let total = lines.len();
    let max_rows = (popup_content_h(area, u16::MAX) as usize)
        .saturating_sub(2)
        .min(CONSOLE_MAX_ROWS)
        .max(1);
    let view_h = total.min(max_rows).max(1);
    let start = job.scroll.min(total.saturating_sub(view_h));
    let visible: Vec<Line<'static>> = lines.into_iter().skip(start).take(view_h).collect();
    let content_h = view_h as u16 + 2; // output + blank + footer
    let (outer, content) = popup(f, area, &title, content_w, content_h);
    add_outside_hits(app, area, outer, HitAction::Esc);
    para(
        f,
        Rect::new(content.x, content.y, content.width, view_h as u16),
        visible,
    );
    draw_centered_line(
        f,
        content.x,
        content.y + content.height.saturating_sub(1),
        content.width,
        foot,
    );
}

fn draw_report(
    f: &mut Frame,
    app: &App,
    area: Rect,
    title: &str,
    lines: &[String],
    scroll: usize,
) {
    let foot = popup_scroll_footer();
    let foot_w = spans_width(&foot) as u16;
    let longest = lines
        .iter()
        .map(|l| l.chars().count())
        .max()
        .unwrap_or(0) as u16;
    let natural = longest
        .max(foot_w)
        .max(title.chars().count() as u16 + 4)
        .max(48);
    let content_w = popup_content_w(area, natural);
    let mut out: Vec<Line<'static>> = Vec::new();
    for raw in lines {
        let style = if raw.starts_with('#') {
            Style::default().fg(TEXT)
        } else if raw.starts_with("```") || raw.trim().is_empty() {
            Style::default().fg(FAINT)
        } else {
            Style::default().fg(DIM)
        };
        for chunk in wrap(raw, content_w as usize) {
            out.push(Line::from(s(chunk, style)));
        }
    }
    if out.is_empty() {
        out.push(Line::from(s("(empty report)", fg(FAINT))));
    }
    let total = out.len();
    let max_rows = (popup_content_h(area, u16::MAX) as usize)
        .saturating_sub(2)
        .min(REPORT_MAX_ROWS)
        .max(1);
    let view_h = total.min(max_rows).max(1);
    let start = scroll.min(total.saturating_sub(view_h));
    let visible: Vec<Line<'static>> = out.into_iter().skip(start).take(view_h).collect();
    let content_h = view_h as u16 + 2; // output + blank + footer
    let (outer, content) = popup(f, area, title, content_w, content_h);
    add_outside_hits(app, area, outer, HitAction::Esc);
    para(
        f,
        Rect::new(content.x, content.y, content.width, view_h as u16),
        visible,
    );
    draw_centered_line(
        f,
        content.x,
        content.y + content.height.saturating_sub(1),
        content.width,
        foot,
    );
}

fn version_cols_width(cols: &VersionCols) -> usize {
    let gap_w = cols.gap.chars().count();
    let mut w = cols.ver_w + gap_w + cols.size_w;
    if cols.show_cat {
        w += gap_w + cols.cat_w;
    }
    if cols.date != DateStyle::None {
        w += gap_w
            + if cols.date == DateStyle::Full {
                DATE_FULL_W
            } else {
                DATE_SHORT_W
            };
    }
    w
}

fn draw_versions(
    f: &mut Frame,
    app: &App,
    area: Rect,
    mod_id: u64,
    mod_name: &str,
    selected: usize,
) {
    let ordered: Vec<&ModFile> = app
        .nexus
        .files
        .get(mod_id)
        .map(|m| crate::nexus::files_newest_first(&m.files))
        .unwrap_or_default();
    let installed = installed_counterpart_version(app);
    let title = format!("VERSIONS #{} {}", mod_id, mod_name);
    let selected = selected.min(ordered.len().saturating_sub(1));
    if ordered.is_empty() {
        let msg = "no files cached for this mod";
        let close_w = action_row_w(&[("esc", " close")], None);
        let natural = (msg.chars().count() as u16)
            .max(close_w)
            .max(title.chars().count() as u16 + 4);
        let content_w = popup_content_w(area, natural);
        let (outer, content) = popup(f, area, &title, content_w, 3);
        add_outside_hits(app, area, outer, HitAction::Esc);
        draw_centered_line(
            f,
            content.x,
            content.y,
            content.width,
            vec![s(fit(msg, content.width as usize), fg(FAINT))],
        );
        draw_centered_actions(
            f,
            app,
            content,
            content.y + content.height.saturating_sub(1),
            &[("esc", " close", HitAction::Esc, false)],
            None,
        );
        return;
    }
    let info_h: u16 = if installed.is_some() { 1 } else { 0 };
    let marker_w = if installed.is_some() { 2usize } else { 0 };
    let max_content_w = popup_content_w(area, u16::MAX);
    let cols_at_max = version_cols(
        &ordered,
        max_content_w.saturating_sub((2 + marker_w) as u16) as usize,
        " · ",
    );
    let natural_row = (2 + marker_w) as u16 + version_cols_width(&cols_at_max) as u16;
    let info_plain = installed.as_deref().map(|iv| {
        let matches_any = ordered.iter().any(|f| {
            f.version
                .as_deref()
                .map(|v| versions_equal(v, iv))
                .unwrap_or(false)
        });
        if matches_any {
            format!("● installed v{iv}")
        } else {
            format!("● installed v{iv}  (not in cached files)")
        }
    });
    let pos_plain = format!("{}/{}", selected + 1, ordered.len());
    let footer_w = action_row_w(&[("↑↓", " select"), ("esc", " close")], Some(&pos_plain));
    let natural = natural_row
        .max(
            info_plain
                .as_ref()
                .map(|s| s.chars().count() as u16)
                .unwrap_or(0),
        )
        .max(footer_w)
        .max(title.chars().count() as u16 + 4);
    let content_w = popup_content_w(area, natural);
    let cols = version_cols(
        &ordered,
        content_w.saturating_sub((2 + marker_w) as u16) as usize,
        " · ",
    );
    let max_rows = (popup_content_h(area, u16::MAX) as usize)
        .saturating_sub(info_h as usize + 2)
        .max(1);
    let rows_h = ordered.len().min(12).min(max_rows);
    let content_h = info_h + rows_h as u16 + 2; // info + rows + blank + footer
    let (outer, content) = popup(f, area, &title, content_w, content_h);
    add_outside_hits(app, area, outer, HitAction::Esc);
    let w = content.width as usize;
    let block_w = (2 + marker_w + version_cols_width(&cols)).min(w) as u16;
    let bx = center_x(content.x, content.width, block_w);
    let mut rows_y = content.y;
    if let Some(iv) = installed.as_deref() {
        let matches_any = ordered.iter().any(|f| {
            f.version
                .as_deref()
                .map(|v| versions_equal(v, iv))
                .unwrap_or(false)
        });
        let mut spans: Vec<Span<'static>> = vec![
            tag("● ", GREEN),
            s("installed ", fg(DIM)),
            s(format!("v{iv}"), bold(GREEN)),
        ];
        if !matches_any {
            spans.push(s("  (not in cached files)", fg(FAINT)));
        }
        if spans_width(&spans) as u16 <= content.width {
            para(
                f,
                Rect::new(bx, content.y, block_w.max(1), 1),
                vec![Line::from(spans)],
            );
        } else {
            let plain = info_plain.clone().unwrap_or_default();
            para(
                f,
                Rect::new(bx, content.y, block_w.max(1), 1),
                vec![Line::from(s(fit(&plain, block_w as usize), fg(DIM)))],
            );
        }
        rows_y += 1;
    }
    let start = visible_window(selected, ordered.len(), rows_h);
    let end = (start + rows_h).min(ordered.len());
    let slice: Vec<&ModFile> = ordered[start..end].to_vec();
    for (row_i, (pos, file)) in (start..end).zip(slice.iter()).enumerate() {
        let y = rows_y + row_i as u16;
        let hover_rect = Rect::new(content.x, y, content.width, 1);
        app.add_hit(hover_rect, HitAction::VersionRow(pos));
        let hover = app.hovered(hover_rect);
        let is_cursor = pos == selected;
        let is_installed = installed
            .as_deref()
            .and_then(|iv| file.version.as_deref().map(|v| versions_equal(v, iv)))
            .unwrap_or(false);
        let mut spans: Vec<Span<'static>> = Vec::new();
        spans.push(s(
            if is_cursor {
                "▌ "
            } else if hover {
                "› "
            } else {
                "  "
            },
            fg(YELLOW),
        ));
        if installed.is_some() {
            spans.push(tag(
                if is_installed { "● " } else { "  " },
                if is_installed { GREEN } else { FAINT },
            ));
        }
        spans.extend(version_row_spans(
            file,
            &cols,
            if is_cursor {
                bold(YELLOW)
            } else if is_installed {
                bold(GREEN)
            } else if hover {
                Style::default().fg(TEXT).add_modifier(Modifier::BOLD)
            } else {
                fg(TEXT)
            },
            if is_cursor {
                fg(YELLOW)
            } else if is_installed {
                fg(GREEN)
            } else {
                fg(DIM)
            },
        ));
        para(
            f,
            Rect::new(bx, y, block_w.max(1), 1),
            vec![Line::from(spans)],
        );
    }
    let fy = content.y + content.height.saturating_sub(1);
    draw_centered_actions(
        f,
        app,
        content,
        fy,
        &[
            ("↑↓", " select", HitAction::Down, false),
            ("esc", " close", HitAction::Esc, false),
        ],
        Some(&pos_plain),
    );
}

fn draw_categories(f: &mut Frame, app: &App, area: Rect, selected: usize) {
    let cats = app.nexus_categories();
    let total: usize = cats.iter().map(|(_, count)| *count).sum();
    let mut rows: Vec<String> = vec![format!("all categories · {total}")];
    for (name, count) in cats {
        rows.push(format!("{name} · {count}"));
    }
    let selected = selected.min(rows.len().saturating_sub(1));
    let pos_plain = format!("{}/{}", selected + 1, rows.len());
    let footer_w = action_row_w(
        &[("↑↓/enter", " choose"), ("esc", " close")],
        Some(&pos_plain),
    );
    let rows_w = rows
        .iter()
        .map(|l| l.chars().count() as u16 + 2)
        .max()
        .unwrap_or(0);
    let title = "CATEGORY FILTER";
    let natural = rows_w
        .max(footer_w)
        .max(title.chars().count() as u16 + 4);
    let content_w = popup_content_w(area, natural);
    let max_rows = (popup_content_h(area, u16::MAX) as usize)
        .saturating_sub(2)
        .max(1);
    let rows_h = rows.len().min(14).min(max_rows);
    let content_h = rows_h as u16 + 2; // rows + blank + footer
    let (outer, content) = popup(f, area, title, content_w, content_h);
    add_outside_hits(app, area, outer, HitAction::Esc);
    let block_w = rows
        .iter()
        .map(|l| (l.chars().count() + 2).min(content.width as usize) as u16)
        .max()
        .unwrap_or(0)
        .min(content.width);
    let bx = center_x(content.x, content.width, block_w);
    let start = visible_window(selected, rows.len(), rows_h);
    let end = (start + rows_h).min(rows.len());
    for (row_i, idx) in (start..end).enumerate() {
        let y = content.y + row_i as u16;
        let hover_rect = Rect::new(content.x, y, content.width, 1);
        app.add_hit(hover_rect, HitAction::CategoryPick(idx));
        let hover = app.hovered(hover_rect);
        let is_cursor = idx == selected;
        let text = fit(&rows[idx], content.width.saturating_sub(2) as usize);
        para(
            f,
            Rect::new(bx, y, block_w.max(1), 1),
            vec![Line::from(vec![
                s(
                    if is_cursor {
                        "▌ "
                    } else if hover {
                        "› "
                    } else {
                        "  "
                    },
                    fg(YELLOW),
                ),
                s(
                    text,
                    if is_cursor {
                        bold(YELLOW)
                    } else if hover {
                        Style::default().fg(TEXT).add_modifier(Modifier::BOLD)
                    } else {
                        fg(TEXT)
                    },
                ),
            ])],
        );
    }
    let fy = content.y + content.height.saturating_sub(1);
    draw_centered_actions(
        f,
        app,
        content,
        fy,
        &[
            ("↑↓/enter", " choose", HitAction::Enter, false),
            ("esc", " close", HitAction::Esc, false),
        ],
        Some(&pos_plain),
    );
}

// --------------------------------------------------------------------- tiny

fn draw_tiny(f: &mut Frame, app: &App, area: Rect) {
    let lines: Vec<Vec<Span<'static>>> = vec![
        vec![s("MACWALL-TUI", bold(YELLOW))],
        vec![s("epic 2.5 — macos toolkit", fg(FAINT))],
        Vec::new(),
        vec![s("terminal too small", fg(TEXT))],
        vec![s(
            format!("need 70x24 · have {}x{}", area.width, area.height),
            fg(DIM),
        )],
        vec![s(format!("section: {}", app.tab.label()), fg(DIM))],
        vec![s("q quits", fg(FAINT))],
    ];
    let h = lines.len() as u16;
    let y0 = area.y + area.height.saturating_sub(h) / 2;
    for (i, spans) in lines.into_iter().enumerate() {
        let y = y0 + i as u16;
        if y >= area.y + area.height {
            break;
        }
        if !spans.is_empty() {
            draw_centered_line(f, area.x, y, area.width, spans);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::app::App;
    use crate::app::ScrollDrag;
    use ratatui::backend::TestBackend;
    use ratatui::Terminal;

    fn app_for_repo() -> App {
        let root = std::env::current_dir().unwrap().parent().unwrap().to_path_buf();
        App::new(root, None)
    }

    fn fixture_mod(id: u64, name: &str, version: &str, desc: &str) -> crate::nexus::NexusMod {
        crate::nexus::NexusMod {
            mod_id: id,
            name: name.into(),
            version: Some(version.into()),
            author: Some("tester".into()),
            description: Some(desc.into()),
            category: Some("Apparel".into()),
            updated_at: Some("2026-12-01T10:00:00Z".into()),
            ..Default::default()
        }
    }

    fn manifest_entry(
        name: &str,
        version: &str,
        kind: StatusKind,
        requires: &[(&str, Option<&str>)],
    ) -> ModEntry {
        let status = match kind {
            StatusKind::Installed => "installed",
            StatusKind::Deferred => "deferred",
        };
        ModEntry {
            id: name.to_lowercase().replace(' ', "_"),
            name: name.into(),
            version: version.into(),
            status: status.into(),
            kind,
            batch: "separate".into(),
            inputs: false,
            scc: false,
            zip: None,
            requires: requires
                .iter()
                .map(|(k, v)| (k.to_string(), v.map(|s| s.to_string())))
                .collect(),
            gates: Vec::new(),
            notes: String::new(),
            exclude: Vec::new(),
            rules: Vec::new(),
            nexus: None,
            installed_version: None,
        }
    }

    fn fixture_files(mod_id: u64) -> crate::nexus::ModFiles {
        crate::nexus::ModFiles {
            mod_id,
            fetched_at: Some("2026-12-18T15:00:00Z".into()),
            files: vec![
                crate::nexus::ModFile {
                    name: Some("Equipment-EX 1.3.3".into()),
                    version: Some("1.3.3".into()),
                    category: Some("MAIN".into()),
                    size_in_bytes: Some(2_621_440),
                    uploaded_time: Some("2026-11-25T20:14:07Z".into()),
                    ..Default::default()
                },
                crate::nexus::ModFile {
                    name: Some("Equipment-EX 1.3.1".into()),
                    version: Some("1.3.1".into()),
                    category: Some("MAIN".into()),
                    size_in_bytes: Some(2_560_000),
                    uploaded_time: Some("2026-08-01T10:00:00Z".into()),
                    ..Default::default()
                },
                crate::nexus::ModFile {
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

    fn app_with_fixture(
        mod_: crate::nexus::NexusMod,
        manifest: Vec<ModEntry>,
        files: Option<crate::nexus::ModFiles>,
    ) -> App {
        let mut app = app_for_repo();
        app.tab = Tab::Nexus;
        app.repo.mods = manifest;
        let mut cache = crate::nexus::FilesCache::default();
        if let Some(f) = files {
            cache.by_mod.insert(f.mod_id, f);
        }
        app.nexus.files = cache;
        let m = mod_.clone();
        app.nexus.catalog = Some(crate::nexus::Catalog {
            path: std::path::PathBuf::from("fixture"),
            source_name: "fixture".into(),
            mods: vec![mod_],
            loaded_at: 0,
            state: None,
            parse_errors: 0,
        });
        app.nexus.classifications.clear();
        let c = crate::nexus::classify(
            &m,
            &app.repo.frameworks,
            &app.repo.mods,
            &app.nexus.files,
        );
        app.nexus.classifications.insert(m.mod_id, c);
        app.nexus.query.clear();
        app.nexus.tier_filter = None;
        app.nexus.category_filter = None;
        app.nexus.adult_filter = AdultFilter::All;
        app.nexus.scope = NexusScope::All;
        app.nexus.selected = 0;
        app
    }

    fn app_with_catalog(
        mods: Vec<crate::nexus::NexusMod>,
        manifest: Vec<ModEntry>,
    ) -> App {
        let mut app = app_for_repo();
        app.tab = Tab::Nexus;
        app.repo.mods = manifest;
        app.nexus.files = crate::nexus::FilesCache::default();
        let cloned = mods.clone();
        app.nexus.catalog = Some(crate::nexus::Catalog {
            path: std::path::PathBuf::from("fixture"),
            source_name: "fixture".into(),
            mods,
            loaded_at: 0,
            state: None,
            parse_errors: 0,
        });
        app.nexus.classifications.clear();
        for m in &cloned {
            let c = crate::nexus::classify(
                m,
                &app.repo.frameworks,
                &app.repo.mods,
                &app.nexus.files,
            );
            app.nexus.classifications.insert(m.mod_id, c);
        }
        app.nexus.query.clear();
        app.nexus.tier_filter = None;
        app.nexus.category_filter = None;
        app.nexus.adult_filter = AdultFilter::All;
        app.nexus.scope = NexusScope::All;
        app.nexus.selected = 0;
        app.nexus.scroll = 0;
        app.nexus.detail_scroll = 0;
        app
    }

    fn render(app: &App, w: u16, h: u16) -> Vec<String> {
        let backend = TestBackend::new(w, h);
        let mut terminal = Terminal::new(backend).unwrap();
        terminal.draw(|f| draw(f, app)).unwrap();
        let buf = terminal.backend().buffer();
        let mut out = Vec::new();
        for y in 0..h {
            let mut line = String::new();
            for x in 0..w {
                let cell = &buf[(x, y)];
                line.push_str(cell.symbol());
            }
            out.push(line.trim_end().to_string());
        }
        out
    }

    /// Like `render` but keeps trailing spaces so margins can be measured.
    fn render_raw(app: &App, w: u16, h: u16) -> Vec<String> {
        let backend = TestBackend::new(w, h);
        let mut terminal = Terminal::new(backend).unwrap();
        terminal.draw(|f| draw(f, app)).unwrap();
        let buf = terminal.backend().buffer();
        (0..h)
            .map(|y| (0..w).map(|x| buf[(x, y)].symbol()).collect::<String>())
            .collect()
    }


    #[test]
    fn scrollbar_drag_maps_pointer_to_selection_and_scroll() {
        let mut app = app_for_repo();
        app.tab = Tab::Nexus;
        render(&app, 120, 40);
        // both panes registered their bars with geometry
        let bars = app.scrollbar_rects.borrow().clone();
        assert!(
            bars.iter().any(|b| b.pane == ScrollPane::NexusList),
            "nexus list scrollbar registered"
        );
        assert!(
            bars.iter().any(|b| b.pane == ScrollPane::NexusDetail),
            "nexus detail scrollbar registered"
        );
        let list_bar = bars
            .iter()
            .find(|b| b.pane == ScrollPane::NexusList)
            .unwrap();
        let len = app.nexus_filtered().len();
        // grab at the very top and very bottom of the track
        app.scroll_drag = Some(ScrollDrag { info: *list_bar });
        app.scroll_follow(list_bar.track.y);
        assert_eq!(app.nexus.selected, 0, "drag to top selects first");
        app.scroll_follow(list_bar.track.y + list_bar.track.height - 1);
        assert_eq!(
            app.nexus.selected,
            len - 1,
            "drag to bottom selects last"
        );
        // detail drag maps into detail_scroll clamped by geometry
        let detail_bar = bars
            .iter()
            .find(|b| b.pane == ScrollPane::NexusDetail)
            .unwrap();
        let max = detail_bar.total.saturating_sub(detail_bar.visible);
        app.scroll_drag = Some(ScrollDrag {
            info: *detail_bar,
        });
        app.scroll_follow(detail_bar.track.y + detail_bar.track.height - 1);
        assert_eq!(
            app.nexus.detail_scroll, max,
            "drag to bottom scrolls detail to the end"
        );
        app.scroll_follow(detail_bar.track.y);
        assert_eq!(app.nexus.detail_scroll, 0, "drag to top scrolls back");
    }

    /// (left margin, right margin) of the non-space span of a raw line.
    fn margins(line: &str) -> Option<(usize, usize)> {
        let chars: Vec<char> = line.chars().collect();
        let left = chars.iter().position(|c| *c != ' ')?;
        let right = chars.iter().rposition(|c| *c != ' ')?;
        Some((left, chars.len() - 1 - right))
    }

    /// Centre rule: left margin == right margin, or left = right - 1 when the
    /// slack is odd (integer floor everywhere).
    fn assert_centered(line: &str, what: &str) {
        let (l, r) = margins(line).unwrap_or_else(|| panic!("{what}: blank line"));
        assert!(
            l <= r && r - l <= 1,
            "{what}: not centred (left {l}, right {r}) in {line:?}"
        );
    }

    fn page_margin(_w: u16) -> usize {
        0
    }

    fn page_test_sizes() -> [(u16, u16); 7] {
        [
            (120, 40),
            (100, 24),
            (96, 30),
            (84, 28),
            (72, 24),
            (101, 31),
            (99, 27),
        ]
    }

    /// Char column of `needle` in `line`.
    fn char_col(line: &str, needle: &str) -> usize {
        let byte = line
            .find(needle)
            .unwrap_or_else(|| panic!("{needle:?} missing from {line:?}"));
        line[..byte].chars().count()
    }

    /// Outer box of the popup whose top border carries `title`: (left, right,
    /// top, bottom) char columns/rows, inclusive. The nearest top-border
    /// corners around the title identify the popup even when page panels show
    /// outside it.
    fn popup_box(raw: &[String], title: &str) -> (usize, usize, usize, usize) {
        let grid: Vec<Vec<char>> = raw.iter().map(|l| l.chars().collect()).collect();
        let needle: Vec<char> = title.chars().collect();
        let (top, left, right) = grid
            .iter()
            .enumerate()
            .find_map(|(y, row)| {
                let start = row
                    .windows(needle.len())
                    .position(|w| w == needle.as_slice())?;
                let left = row[..=start].iter().rposition(|c| *c == '┌')?;
                let right = row[start..]
                    .iter()
                    .position(|c| *c == '┐')
                    .map(|o| start + o)?;
                Some((y, left, right))
            })
            .unwrap_or_else(|| panic!("popup titled {title:?} not found:\n{}", raw.join("\n")));
        let bottom = grid
            .iter()
            .enumerate()
            .skip(top)
            .rev()
            .find_map(|(y, row)| {
                (row.get(left) == Some(&'└') && row.get(right) == Some(&'┘')).then_some(y)
            })
            .unwrap_or_else(|| panic!("popup bottom border for {title:?} not found"));
        (left, right, top, bottom)
    }

    /// Assert the popup's border title is centred inside its top border: the
    /// runs of `─` left and right of the title differ by at most one (floor rule).
    fn assert_popup_title_centred(raw: &[String], title: &str) {
        let (left, right, top, _bottom) = popup_box(raw, title);
        let row: Vec<char> = raw[top].chars().collect();
        let inner: Vec<char> = row[(left + 1)..right].to_vec();
        let first = inner.iter().position(|c| *c != '─').unwrap_or_else(|| {
            panic!("{title}: popup top border carries no title: {:?}", raw[top])
        });
        let last = inner.iter().rposition(|c| *c != '─').unwrap();
        let lgap = first;
        let rgap = inner.len() - 1 - last;
        assert!(
            lgap <= rgap && rgap - lgap <= 1,
            "{title}: popup title not centred (left {lgap}, right {rgap}): {:?}",
            raw[top]
        );
    }

    /// Assert the popup box sits inside the screen, is centred with the floor
    /// rule, keeps its border intact and leaves the 2-column content padding
    /// clear on every interior row (so content never overruns the rect).
    fn assert_popup_box(
        raw: &[String],
        title: &str,
        w: u16,
        h: u16,
    ) -> (usize, usize, usize, usize) {
        let (left, right, top, bottom) = popup_box(raw, title);
        let grid: Vec<Vec<char>> = raw.iter().map(|l| l.chars().collect()).collect();
        assert!(
            left <= right && right < w as usize,
            "{title}: popup x outside screen ({left}..{right})"
        );
        assert!(
            top <= bottom && bottom < h as usize,
            "{title}: popup y outside screen ({top}..{bottom})"
        );
        let lmargin = left;
        let rmargin = w as usize - 1 - right;
        assert!(
            lmargin <= rmargin && rmargin - lmargin <= 1,
            "{title}: popup not horizontally centred (left {lmargin}, right {rmargin})"
        );
        let tmargin = top;
        let bmargin = h as usize - 1 - bottom;
        assert!(
            tmargin <= bmargin && bmargin - tmargin <= 1,
            "{title}: popup not vertically centred (top {tmargin}, bottom {bmargin})"
        );
        assert_eq!(grid[top].get(left), Some(&'┌'), "{title}: top-left corner");
        assert_eq!(grid[top].get(right), Some(&'┐'), "{title}: top-right corner");
        assert_eq!(grid[bottom].get(left), Some(&'└'), "{title}: bottom-left corner");
        assert_eq!(grid[bottom].get(right), Some(&'┘'), "{title}: bottom-right corner");
        for (y, row) in grid.iter().enumerate().take(bottom).skip(top + 1) {
            assert_eq!(row.get(left), Some(&'│'), "{title}: left border broken at row {y}");
            assert_eq!(row.get(right), Some(&'│'), "{title}: right border broken at row {y}");
            for x in [left + 1, left + 2] {
                assert_eq!(
                    row.get(x),
                    Some(&' '),
                    "{title}: content overruns left padding at row {y}: {:?}",
                    row.iter().collect::<String>()
                );
            }
            for x in [right.saturating_sub(2), right.saturating_sub(1)] {
                assert_eq!(
                    row.get(x),
                    Some(&' '),
                    "{title}: content overruns right padding at row {y}: {:?}",
                    row.iter().collect::<String>()
                );
            }
        }
        (left, right, top, bottom)
    }

    /// Content columns inside a popup box (border + 2-column padding each side).
    fn content_seg(raw: &str, left: usize, right: usize) -> String {
        let c0 = left + 3;
        let c1 = right.saturating_sub(3);
        raw.chars().skip(c0).take(c1.saturating_sub(c0) + 1).collect()
    }

    /// Assert one popup content row is centred inside the content rect.
    fn assert_content_row_centred(
        raw: &[String],
        left: usize,
        right: usize,
        y: usize,
        what: &str,
    ) {
        let seg = content_seg(&raw[y], left, right);
        if seg.trim().is_empty() {
            return;
        }
        assert_centered(&seg, what);
    }

    fn job_with_lines(title: &str, lines: Vec<String>) -> crate::jobs::RunningJob {
        let (tx, rx) = std::sync::mpsc::channel();
        drop(tx);
        crate::jobs::RunningJob {
            title: title.to_string(),
            kind: crate::jobs::JobKind::Other,
            target: None,
            lines,
            done: false,
            code: None,
            scroll: 0,
            rx,
            show_console: false,
        }
    }

    #[test]
    fn renders_all_tabs_without_panicking() {
        let mut app = app_for_repo();
        for tab in Tab::all() {
            app.tab = tab;
            let lines = render(&app, 120, 40);
            let spaced = letterspaced(tab.label());
            assert!(
                lines.iter().any(|l| l.contains(&spaced)),
                "{tab:?} missing letterspaced page title"
            );
        }
    }

    #[test]
    fn renders_small_and_tiny() {
        let app = app_for_repo();
        let _ = render(&app, 90, 26);
        let _ = render(&app, 72, 24);
        let _ = render(&app, 60, 18);
        // tiny state lines are centred too
        let tiny = render_raw(&app, 61, 19);
        let tiny_text = tiny.join("\n");
        assert!(tiny_text.contains("epic 2.5 — macos toolkit"), "tiny tagline em dash");
        assert!(!tiny_text.contains("epic 2.5 - macos toolkit"), "tiny hyphen tagline");
        for needle in [
            "MACWALL-TUI",
            "epic 2.5 — macos toolkit",
            "terminal too small",
            "q quits",
        ] {
            let line = tiny
                .iter()
                .find(|l| l.contains(needle))
                .unwrap_or_else(|| panic!("tiny: {needle} missing"));
            assert_centered(line, &format!("tiny {needle}"));
        }
    }

    #[test]
    fn overview_contains_status() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("CYBERPUNK 2077"), "missing title");
        assert!(
            text.contains("epic 2.5 — macos toolkit"),
            "dossier tagline should use the em dash"
        );
        assert!(!text.contains("epic 2.5 - macos toolkit"), "hyphen tagline left over");
        let (installed, _) = app.repo.status_counts();
        let installed_chip = format!("installed {installed}");
        for needle in [
            "frameworks 8/8",
            "scripts compiled",
            "anchors 354 of 831",
            "game DB synced",
            installed_chip.as_str(),
            "last boot",
        ] {
            assert!(text.contains(needle), "dossier chip missing: {needle:?}");
        }
        assert!(text.contains("MOD SET"), "missing mod set panel");
        assert!(text.contains("FRAMEWORKS"), "missing frameworks panel");
        assert!(text.contains("RECENT BOOTS"), "missing recent boots panel");
    }

    fn state_summary(initialised: bool) -> crate::model::StateSummary {
        crate::model::StateSummary {
            initialised,
            head: "0231f07".into(),
            message: "install observer".into(),
            time: 1_700_000_000,
            commits: 3,
            clean: true,
            changes: 0,
            unexpected: 0,
            root_unexpected: 0,
        }
    }

    #[test]
    fn overview_game_state_line_covers_every_state() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;

        app.repo.state = Some(state_summary(true));
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("GAME STATE"), "missing GAME STATE label");
        assert!(
            text.contains("state clean · 0231f07 · 3 snapshots ·"),
            "clean line missing: {text}"
        );

        let mut dirty = state_summary(true);
        dirty.clean = false;
        dirty.changes = 4;
        dirty.unexpected = 1;
        dirty.root_unexpected = 2;
        app.repo.state = Some(dirty);
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("state 4 changes (1 unexpected)"), "dirty line: {text}");
        assert!(text.contains("2 stray root entries"), "root stray suffix: {text}");

        app.repo.state = Some(state_summary(false));
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains("state not initialised (python3 tools/macwall_state.py init)"),
            "uninitialised line: {text}"
        );

        app.repo.state = None;
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("state unknown"), "unknown line: {text}");
    }

    #[test]
    fn overview_game_state_line_keeps_the_minimum_layout() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        app.repo.state = Some(state_summary(false));
        // 80x24 and 61x19 are the narrow/tiny cases the layout must survive.
        let narrow = render(&app, 80, 24).join("\n");
        assert!(narrow.contains("MOD SET"), "panels survive at 80x24");
        let tiny = render_raw(&app, 61, 19).join("\n");
        assert!(tiny.contains("terminal too small"), "61x19 keeps the tiny screen");
    }

    #[test]
    fn mods_screen_lists_manifest() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("MOD MANIFEST"));
        assert!(text.contains("DARK FUTURE") || text.contains("Dark Future"));
        assert!(text.contains("MOD DETAIL"));
        assert!(text.contains("[x] nexus"), "missing detail action bar");
    }

    #[test]
    fn hero_shows_wordmark_cards_and_launch() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        let text = render(&app, 120, 44).join("\n");
        assert!(text.contains("M A C W A L L"), "missing hero wordmark");
        assert!(text.contains("epic 2.5 — macos toolkit"), "missing tagline");
        for label in ["OVERVIEW", "MODS", "NEXUS", "PERF"] {
            assert!(text.contains(label), "missing card {label}");
        }
        assert!(!text.contains("LAUNCH\n"), "launch screen should be gone");
        assert!(text.contains("launch modded"), "missing launch modded button");
        assert!(text.contains("launch vanilla"), "missing launch vanilla button");
        assert!(text.contains("recent runs"), "missing recent runs on a tall hero");
        // 80-column fallback must not panic and keeps the cards visible
        let narrow = render(&app, 80, 24).join("\n");
        assert!(narrow.contains("OVERVIEW"));
        assert!(narrow.contains("NEXUS"));
        assert!(narrow.contains("launch modded"));
    }

    #[test]
    fn hero_hits_cover_cards_and_launch_buttons() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        let _ = render(&app, 120, 44);
        let hits = app.hits.borrow();
        assert!(hits.iter().any(|h| h.action == HitAction::LaunchModded));
        assert!(hits.iter().any(|h| h.action == HitAction::LaunchVanilla));
        assert!(hits.iter().any(|h| h.action == HitAction::Tab(Tab::Mods)));
        assert!(hits.iter().any(|h| h.action == HitAction::EditArgs));
    }

    #[test]
    fn hero_and_footer_lines_are_centred_at_odd_and_even_widths() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        for (w, h) in page_test_sizes() {
            let lines = render_raw(&app, w, h);
            let word = lines
                .iter()
                .find(|l| l.contains("M A C W A L L"))
                .unwrap_or_else(|| panic!("{w}x{h}: hero wordmark missing"));
            assert_centered(word, &format!("hero wordmark {w}x{h}"));
            let tag = lines
                .iter()
                .find(|l| l.contains("epic 2.5 — macos toolkit"))
                .unwrap_or_else(|| panic!("{w}x{h}: hero tagline missing"));
            assert_centered(tag, &format!("hero tagline {w}x{h}"));
            let launch = lines
                .iter()
                .find(|l| l.contains("launch modded"))
                .unwrap_or_else(|| panic!("{w}x{h}: hero launch buttons missing"));
            assert_centered(launch, &format!("hero launch buttons {w}x{h}"));
            let footer = lines
                .iter()
                .rev()
                .find(|l| margins(l).is_some())
                .expect("hero footer row");
            assert_centered(footer, &format!("hero footer {w}x{h}"));
        }
    }

    #[test]
    fn footer_dock_is_centred_on_every_screen() {
        let mut app = app_for_repo();
        let mut tabs = vec![Tab::Hero];
        tabs.extend(Tab::all());
        for tab in tabs {
            app.tab = tab;
            for (w, h) in page_test_sizes() {
                let lines = render_raw(&app, w, h);
                let footer = lines
                    .iter()
                    .rev()
                    .find(|l| margins(l).is_some())
                    .unwrap_or_else(|| panic!("{tab:?} {w}x{h}: no footer"));
                assert_centered(footer, &format!("{tab:?} footer {w}x{h}"));
            }
        }
    }

    #[test]
    fn page_header_nav_is_centred_and_underlines_the_active_label() {
        let mut app = app_for_repo();
        for tab in Tab::all() {
            app.tab = tab;
            let active = format!("{} {}", tab.index() + 1, tab.label());
            for (w, h) in page_test_sizes() {
                let lines = render_raw(&app, w, h);
                let all = Tab::all();
                let first_label = format!("1 {}", all[0].label());
                let last_tab = all[all.len() - 1];
                let last_label = format!("{} {}", last_tab.index() + 1, last_tab.label());
                let nav_y = lines
                    .iter()
                    .position(|l| l.contains(&first_label) && l.contains(&last_label))
                    .unwrap_or_else(|| panic!("{tab:?} {w}x{h}: nav row missing"));
                let nav = &lines[nav_y];
                // the centred nav block sits in the middle of the page container
                let first_byte = nav.find(&first_label).unwrap();
                let last_byte = nav.find(&last_label).unwrap() + last_label.len();
                let nav_start = nav[..first_byte].chars().count();
                let nav_end = nav[..last_byte].chars().count();
                let margin = page_margin(w);
                let page_right = w as usize - margin;
                assert!(
                    nav_start >= margin && nav_end <= page_right,
                    "{tab:?} {w}x{h}: nav outside page container"
                );
                let left_slack = nav_start - margin;
                let right_slack = page_right - nav_end;
                assert!(
                    left_slack <= right_slack && right_slack - left_slack <= 1,
                    "{tab:?} {w}x{h}: nav not centred (left {left_slack}, right {right_slack})"
                );
                // underline marker row: exact active-label width, directly below it
                let active_byte = nav.find(&active).unwrap();
                let active_col = nav[..active_byte].chars().count();
                let active_w = active.chars().count();
                let underline: Vec<char> = lines[nav_y + 1].chars().collect();
                let lead = underline
                    .iter()
                    .position(|c| *c == '─')
                    .unwrap_or_else(|| panic!("{tab:?} {w}x{h}: no underline row"));
                let run = underline.iter().filter(|c| **c == '─').count();
                assert_eq!(lead, active_col, "{tab:?} {w}x{h}: underline start");
                assert_eq!(run, active_w, "{tab:?} {w}x{h}: underline width");
                assert!(
                    underline[..lead].iter().all(|c| *c == ' ')
                        && underline[lead + run..].iter().all(|c| *c == ' '),
                    "{tab:?} {w}x{h}: underline row has stray glyphs"
                );
            }
            // the active label hit rect covers both the label and its underline
            let _ = render(&app, 120, 40);
            let hits = app.hits.borrow();
            let hit = hits
                .iter()
                .find(|hit| hit.action == HitAction::Tab(tab))
                .unwrap_or_else(|| panic!("{tab:?}: nav label hit missing"));
            assert_eq!(hit.rect.height, 2, "{tab:?}: nav hit must cover label + underline");
        }
    }

    #[test]
    fn hero_recent_runs_is_an_aligned_centred_mini_table() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        if app.repo.verdicts.is_empty() {
            return;
        }
        let lines = render_raw(&app, 120, 44);
        let hdr_y = lines
            .iter()
            .position(|l| l.trim() == "recent runs")
            .expect("recent runs header row");
        assert_centered(&lines[hdr_y], "recent runs header");
        let rule = &lines[hdr_y + 1];
        assert_centered(rule, "recent runs rule");
        let rule_trim = rule.trim();
        assert!(
            !rule_trim.is_empty() && rule_trim.chars().all(|c| c == '─'),
            "rule under recent runs missing"
        );
        assert_eq!(
            rule_trim.chars().count(),
            "recent runs".chars().count(),
            "short rule matches the header width"
        );
        assert_eq!(
            rule.find('─').unwrap(),
            lines[hdr_y].find("recent runs").unwrap(),
            "rule starts under the header label"
        );
        // aligned rows: same glyph column, same block width, centred
        let rows: Vec<&String> = lines[hdr_y + 2..]
            .iter()
            .take_while(|l| {
                let t = l.trim_start();
                t.starts_with('✓') || t.starts_with('✗') || t.starts_with('!')
            })
            .collect();
        assert!(!rows.is_empty(), "no recent-run rows rendered");
        assert!(rows.len() <= 4, "at most 4 recent runs");
        let col = |l: &str| l.chars().take_while(|c| *c == ' ').count();
        let end = |l: &str| l.trim_end().chars().count();
        let (c0, e0) = (col(rows[0]), end(rows[0]));
        for row in &rows {
            assert_eq!(col(row), c0, "status glyph column aligned: {row:?}");
            assert_eq!(end(row), e0, "columns padded to one block width: {row:?}");
            assert!(
                row.contains("frameworks") || row.contains('—'),
                "frameworks column missing: {row:?}"
            );
        }
        assert_centered(rows[0], "recent runs block");
    }

    #[test]
    fn tracked_launch_shows_hero_readiness_and_nav_microline() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        app.game_pid = Some(424242);
        app.game_started = Some(std::time::Instant::now());
        app.game_mode = "MODDED".to_string();
        let hero = render(&app, 120, 40).join("\n");
        assert!(
            hero.contains("● MODDED "),
            "hero readiness row should show the tracked launch"
        );
        app.tab = Tab::Overview;
        let overview = render(&app, 120, 40).join("\n");
        assert!(
            overview.contains("● MODDED "),
            "nav microline should show the tracked launch"
        );
        // narrow: the microline truncates from the left, keeping MODDED in view
        let narrow = render(&app, 72, 24).join("\n");
        assert!(
            narrow.contains("MODDED "),
            "modded indicator survives a narrow nav microline"
        );
    }

    #[test]
    fn running_job_footer_is_centred_with_console_keycap() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        let (tx, rx) = std::sync::mpsc::channel();
        drop(tx);
        app.job = Some(crate::jobs::RunningJob {
            title: "admit dark_future".to_string(),
            kind: crate::jobs::JobKind::Admit,
            target: None,
            lines: vec!["✓ preflight passed".to_string()],
            done: false,
            code: None,
            scroll: 0,
            rx,
            show_console: false,
        });
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let lines = render_raw(&app, w, h);
            let footer = lines
                .iter()
                .rev()
                .find(|l| margins(l).is_some())
                .expect("job footer row");
            assert!(
                footer.contains("[c] console"),
                "job footer keycap missing at {w}x{h}"
            );
            assert_centered(footer, &format!("job footer {w}x{h}"));
        }
        let _ = render(&app, 120, 40);
        assert!(app
            .hits
            .borrow()
            .iter()
            .any(|hit| hit.action == HitAction::Key('c')));
    }

    #[test]
    fn page_header_subtitle_row_removed_for_title_gap() {
        let mut app = app_for_repo();
        // user preference: no subtitle line directly under the rule — the row
        // stays as breathing space between separator and nav. Live counts live
        // in the MODS slim chip row and the NEXUS tiers strip instead.
        app.tab = Tab::Mods;
        let mods = render(&app, 120, 40).join("\n");
        assert!(
            !mods.contains("manifest · admission gateway"),
            "mods subtitle should be gone"
        );
        app.tab = Tab::Nexus;
        let nexus = render(&app, 120, 40).join("\n");
        assert!(
            !nexus.contains("expandability · "),
            "nexus subtitle should be gone"
        );
        assert!(
            nexus.contains("index.jsonl") || nexus.contains("catalog.jsonl"),
            "nexus live cache data still in the tiers strip"
        );
    }

    #[test]
    fn page_headers_replace_the_old_marker_rows() {
        let mut app = app_for_repo();
        for (tab, old) in [
            (Tab::Overview, "▌ OVERVIEW"),
            (Tab::Mods, "▌ MODS"),
            (Tab::Nexus, "▌ NEXUS"),
        ] {
            app.tab = tab;
            let text = render(&app, 120, 40).join("\n");
            assert!(
                !text.contains(old),
                "{tab:?}: old header row {old:?} should be gone"
            );
            assert!(
                text.contains(&letterspaced(tab.label())),
                "{tab:?}: letterspaced header block title missing"
            );
        }
    }

    #[test]
    fn mods_slim_status_chips_are_aligned_clickable_groups() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        let (inst, deferred) = app.repo.status_counts();
        let expected = format!("● {inst} · ◇ {deferred}");
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let text = render(&app, w, h).join("\n");
            assert!(
                text.contains(&expected),
                "{w}x{h}: slim status row {expected:?} missing"
            );
            for kind in [
                StatusKind::Installed,
                StatusKind::Deferred,
            ] {
                assert!(
                    app.hits
                        .borrow()
                        .iter()
                        .any(|hit| hit.action == HitAction::StatusFilter(Some(kind))),
                    "{w}x{h}: {kind:?} chip hit missing"
                );
            }
        }
    }

    #[test]
    fn overview_tiles_keep_their_captions_clean() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        // the pass ratio depends on the repo's live verdicts (hero launches
        // count here too), so derive it instead of pinning a fixture number
        let ratio = {
            let passed = app.repo.verdicts.iter().filter(|v| v.pass()).count();
            format!("{passed}/{}", app.repo.verdicts.len())
        };
        let wide = render(&app, 120, 40).join("\n");
        let mods_total = app.repo.mod_count();
        for needle in [
            "script cache".to_string(),
            format!("anchors {} of {}", app.repo.db.verified, app.repo.db.total),
            "game DB synced".to_string(),
            format!("{mods_total} mods"),
            format!("{ratio} passed"),
        ] {
            assert!(wide.contains(&needle), "120x40 overview missing {needle:?}");
        }
        let narrow = render(&app, 72, 24).join("\n");
        for needle in [
            format!("anchors {} of {}", app.repo.db.verified, app.repo.db.total),
            format!("{mods_total} mods"),
            ratio.clone(),
            "FRAMEWORKS".to_string(),
            "game DB synced".to_string(),
        ] {
            assert!(
                narrow.contains(&needle),
                "72x24 overview missing compact caption {needle:?}"
            );
        }
    }

    #[test]
    fn overview_panels_right_align_versions_and_counts() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        let lines = render_raw(&app, 120, 40);
        let end_col = |needle: &str| -> usize {
            let line = lines
                .iter()
                .find(|l| l.contains(needle))
                .unwrap_or_else(|| panic!("overview line containing {needle:?} missing"));
            line.trim_end().chars().count()
        };
        for group in [
            &["RED4ext", "TweakXL", "ArchiveXL", "Codeware", "Mod Settings", "MacWall Gateway"][..],
            &["● INSTALLED", "◇ DEFERRED"][..],
        ] {
            let cols: Vec<usize> = group.iter().map(|n| end_col(n)).collect();
            assert!(
                cols.windows(2).all(|p| p[0] == p[1]),
                "right-aligned column ragged for {group:?}: {cols:?}"
            );
        }
        // recent boots rows end on the same column (duration + age right-aligned);
        // rows are whatever the repo's newest verdicts are (hero runs included)
        let boot_lines: Vec<&String> = lines
            .iter()
            .skip_while(|l| !l.contains("RECENT BOOTS"))
            .filter(|l| l.contains('✓') || l.contains('✗'))
            .take(3)
            .collect();
        assert_eq!(boot_lines.len(), 3, "three recent boots rows expected");
        let boots_cols: Vec<usize> = boot_lines
            .iter()
            .map(|l| l.trim_end().chars().count())
            .collect();
        assert!(
            boots_cols.windows(2).all(|p| p[0] == p[1]),
            "recent boots right edge ragged: {boots_cols:?}"
        );
    }

    #[test]
    fn mods_list_and_detail_realign_columns() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        let raw = render_raw(&app, 120, 40);
        let col_end = |line: &str, token: &str| -> usize {
            let start = line
                .find(token)
                .unwrap_or_else(|| panic!("{token:?} missing from {line:?}"));
            line[..start].chars().count() + token.chars().count()
        };
        // list versions right-align in one column
        let rows = [
            ("Dark Future", "3.0.0"),
            ("Always First Equip", "2.2.3"),
            ("Extra Iconics", "2.3.2"),
        ];
        let list_cols: Vec<usize> = rows
            .iter()
            .map(|(name, ver)| {
                let line = raw
                    .iter()
                    .find(|l| l.contains(name))
                    .unwrap_or_else(|| panic!("mods row {name:?} missing"));
                col_end(line, ver)
            })
            .collect();
        assert!(
            list_cols.windows(2).all(|p| p[0] == p[1]),
            "mods list version column ragged: {list_cols:?}"
        );
        // detail framework-floor installed versions right-align in one column
        let detail_cols: Vec<usize> = ["1.27.4", "1.38.1", "1.21.2", "1.11.4"]
            .iter()
            .map(|ver| {
                let line = raw
                    .iter()
                    .find(|l| l.contains(ver) && l.contains("installed"))
                    .unwrap_or_else(|| panic!("framework floor line for {ver:?} missing"));
                col_end(line, ver)
            })
            .collect();
        assert!(
            detail_cols.windows(2).all(|p| p[0] == p[1]),
            "framework floor versions ragged: {detail_cols:?}"
        );
        // action bar: labels compact as the detail card narrows, never clipped
        let wide = render(&app, 120, 40).join("\n");
        assert!(
            wide.contains("[a] add [r] remove [v] versions [x] nexus"),
            "spaced detail action bar missing at 120x40:\n{wide}"
        );
        let mid = render(&app, 84, 28).join("\n");
        assert!(
            mid.contains("[a] add [r] remove [v] ver [x] nexus"),
            "compacted detail action bar missing at 84x28:\n{mid}"
        );
        let narrow = render(&app, 72, 24).join("\n");
        assert!(
            narrow.contains("[a] [r] [v] [x]"),
            "key-only detail action bar missing at 72x24"
        );
    }

    #[test]
    fn nexus_tiers_strip_keeps_every_chip_clickable() {
        let mut app = app_for_repo();
        app.tab = Tab::Nexus;
        if app.nexus.catalog.is_none() {
            return;
        }
        for (w, h) in [(120u16, 40u16), (84, 28), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let text = raw.join("\n");
            assert!(
                text.contains("unknown"),
                "{w}x{h}: unknown tier chip missing"
            );
            {
                let hits = app.hits.borrow();
                assert!(
                    hits.iter().any(|hit| hit.action == HitAction::TierFilter(None)),
                    "{w}x{h}: all chip hit missing"
                );
                for t in Tier::all() {
                    assert!(
                        hits.iter()
                            .any(|hit| hit.action == HitAction::TierFilter(Some(t))),
                        "{w}x{h}: {t:?} chip hit missing"
                    );
                }
            }
            // the tier-chip row is centred inside the page container
            let row = raw
                .iter()
                .find(|l| l.contains("[all "))
                .expect("tier chips row");
            let (l, r) = margins(row).expect("tier chips row margins");
            let margin = page_margin(w);
            let (left, right) = (l - margin, r - margin);
            assert!(
                left <= right && right - left <= 1,
                "{w}x{h}: tier chips not centred (left {left}, right {right})"
            );
        }
    }

    #[test]
    fn overview_mod_set_panel_shows_all_runtime_cache_rows() {
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        let text = render(&app, 120, 40).join("\n");
        for needle in ["script cache", "input fragments", "address DB", "in sync"] {
            assert!(
                text.contains(needle),
                "overview 120x40 missing runtime cache row {needle:?}"
            );
        }
        // the dossier's mod-set chips carry the counts (labels included)
        let (i, d) = app.repo.status_counts();
        for (w, text) in [(120u16, &text), (132, &render(&app, 132, 40).join("\n"))] {
            for needle in [
                format!("installed {i}"),
                format!("deferred {d}"),
            ] {
                assert!(text.contains(&needle), "{w}-col dossier missing mod chip {needle:?}");
            }
        }
    }

    #[test]
    fn nexus_empty_filter_message_fits_narrow_cards() {
        let mut app = app_for_repo();
        app.tab = Tab::Nexus;
        if app.nexus.catalog.is_none() {
            return;
        }
        app.nexus.query = "zzz-no-such-mod-zzz".to_string();
        for (w, h) in [(84u16, 28u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let line = raw
                .iter()
                .find(|l| l.contains("no mods match"))
                .unwrap_or_else(|| panic!("{w}x{h}: empty-filter message missing"));
            let seg = line
                .split('│')
                .nth(1)
                .unwrap_or_else(|| panic!("{w}x{h}: list card segment missing"));
            assert!(
                seg.contains("no mods match — press f"),
                "{w}x{h}: message clipped: {seg:?}"
            );
            assert!(
                !seg.contains('…'),
                "{w}x{h}: message should not be ellipsized: {seg:?}"
            );
            let lead = seg.chars().take_while(|c| *c == ' ').count();
            let trail = seg.chars().rev().take_while(|c| *c == ' ').count();
            assert!(
                lead <= trail && trail - lead <= 1,
                "{w}x{h}: message not centred in the card (lead {lead}, trail {trail})"
            );
        }
    }

    #[test]
    fn hero_shows_toast_pill() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        app.toast("a game session is already running", ToastKind::Warn);
        let raw = render_raw(&app, 120, 40);
        let row = raw
            .iter()
            .position(|l| l.contains("a game session is already running"))
            .expect("hero toast pill missing");
        let line = &raw[row];
        assert!(line.contains('!'), "warn toast glyph missing: {line:?}");
        // same row as the page path's toast: 3 rows above the page bottom
        assert_eq!(row, 36, "hero toast row");
        assert!(
            line.trim_end().chars().count() <= 120,
            "hero toast should stay inside the page: {line:?}"
        );
    }

    #[test]
    fn launch_confirm_copy_mentions_page_header() {
        let mut app = app_for_repo();
        for action in [ConfirmAction::LaunchModded, ConfirmAction::LaunchVanilla] {
            app.confirm = Some(action);
            let text = render(&app, 120, 40).join("\n");
            assert!(
                text.contains("page header"),
                "confirm copy should mention the page header"
            );
            assert!(!text.contains("top bar"), "stale top-bar copy left in modal");
        }
    }

    #[test]
    fn mods_toolbar_aligns_with_card_inside_and_search_rect_is_tight() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let _ = render(&app, w, h);
            let margin = page_margin(w) as u16;
            let hits = app.hits.borrow();
            let search = hits
                .iter()
                .filter(|hit| hit.action == HitAction::Key('/'))
                .min_by_key(|hit| hit.rect.y)
                .expect("mods search hit");
            assert_eq!(search.rect.x, margin + 2, "{w}x{h}: toolbar left edge");
            assert_eq!(
                search.rect.width, 16,
                "{w}x{h}: search hit should size to the drawn `[/] filter mods…`"
            );
            let chip = hits
                .iter()
                .find(|hit| hit.action == HitAction::Key('f') && hit.rect.y == search.rect.y)
                .unwrap_or_else(|| panic!("{w}x{h}: toolbar [f] chip hit missing"));
            assert!(
                chip.rect.x >= search.rect.x + search.rect.width + 2,
                "{w}x{h}: search rect overlaps the [f] chip"
            );
            assert_eq!(
                chip.rect.x + chip.rect.width,
                w - margin - 2,
                "{w}x{h}: chip should end on the card content right edge"
            );
        }
    }

    #[test]
    fn every_expected_control_registers_a_hit() {
        let mut app = app_for_repo();
        let mut seen: Vec<HitAction> = Vec::new();
        let mut tabs = vec![Tab::Hero];
        tabs.extend(Tab::all());
        for tab in tabs {
            app.tab = tab;
            let _ = render(&app, 120, 40);
            seen.extend(app.hits.borrow().iter().map(|h| h.action));
        }
        // every control that existed before the redesign is still registered
        let expected: Vec<HitAction> = vec![
            HitAction::Tab(Tab::Hero),
            HitAction::Tab(Tab::Overview),
            HitAction::Tab(Tab::Mods),
            HitAction::Tab(Tab::Nexus),
            HitAction::LaunchModded,
            HitAction::LaunchVanilla,
            HitAction::EditArgs,
            HitAction::StatusFilter(Some(StatusKind::Installed)),
            HitAction::StatusFilter(Some(StatusKind::Deferred)),
            HitAction::TierFilter(None),
            HitAction::Key('/'),
            HitAction::Key('f'),
            HitAction::Key('s'),
            HitAction::Key('r'),
            HitAction::Key('o'),
            HitAction::Key('p'),
            HitAction::Key('g'),
            HitAction::Key('a'),
            HitAction::Key('m'),
            HitAction::Key('?'),
            HitAction::Key('q'),
            HitAction::Esc,
            HitAction::Enter,
        ];
        for want in expected {
            assert!(seen.contains(&want), "missing hit for {want:?}");
        }
        if app.nexus.catalog.is_some() {
            assert!(
                seen.iter().any(|a| matches!(a, HitAction::SelectNexus(_))),
                "missing nexus row hit"
            );
            for t in Tier::all() {
                let want = HitAction::TierFilter(Some(t));
                assert!(seen.contains(&want), "missing tier chip hit for {t:?}");
            }
        }
        assert!(seen.contains(&HitAction::SelectMod(0)));
        let has_need = app
            .repo
            .mods
            .iter()
            .any(|m| m.effective_kind() != StatusKind::Installed);
        if has_need {
            assert!(
                seen.iter().any(|a| matches!(a, HitAction::JumpMod(_))),
                "attention jump hit missing"
            );
        }
    }

    #[test]
    fn nexus_detail_identity_and_unprobed_versions_block() {
        let app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            None,
        );
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("Equipment-EX"), "name missing");
        assert!(text.contains("#6945"), "modId missing");
        assert!(text.contains("latest v1.3.3"), "latest version missing");
        assert!(text.contains("2026-12-01"), "updated date missing");
        assert!(
            text.contains("[enter] versions · [o] browser"),
            "quiet hint line missing under the title"
        );
        assert!(text.contains("[g] category · [a] content"), "second hint line missing");
        assert!(text.contains("VERSIONS"), "VERSIONS section missing");
        assert!(
            text.contains("[enter] probe versions · 1 API call"),
            "unprobed CTA missing"
        );
        assert!(
            text.contains("[o] open   [enter] versions   [x] mods"),
            "action bar missing:\n{text}"
        );
        let _ = render(&app, 120, 40);
        let hits = app.hits.borrow();
        assert!(hits.iter().any(|h| h.action == HitAction::Key('v')));
        assert!(hits.iter().any(|h| h.action == HitAction::Key('o')));
        assert!(hits.iter().any(|h| h.action == HitAction::Enter));
        assert!(!hits.iter().any(|h| h.action == HitAction::Key('V')));
        assert!(!hits.iter().any(|h| h.action == HitAction::Key('L')));
        // no counterpart in this fixture: `[x] mods` is greyed (no hit rect)
        assert!(!hits.iter().any(|h| h.action == HitAction::Key('x')));
    }

    #[test]
    fn nexus_detail_probed_versions_are_newest_first_with_newest_marker() {
        let app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            Some(fixture_files(6945)),
        );
        let raw = render_raw(&app, 120, 40);
        let find_row = |ver: &str, size: &str| -> usize {
            raw.iter()
                .position(|l| l.contains(ver) && l.contains(size))
                .unwrap_or_else(|| panic!("versions row {ver} / {size} missing"))
        };
        let r33 = find_row("1.3.3", "2.5 MB");
        let r31 = find_row("1.3.1", "2.4 MB");
        let r29 = find_row("1.2.9", "1.8 MB");
        assert!(r33 < r31 && r31 < r29, "versions not newest-first");
        assert!(raw[r33].contains('▶'), "newest marker missing: {:?}", raw[r33]);
        assert!(raw[r31].contains("MAIN"), "category missing: {:?}", raw[r31]);
        assert!(
            raw[r31].contains("2026-08-01"),
            "full date missing: {:?}",
            raw[r31]
        );
        assert!(raw[r29].contains("OPTIONAL"));
        assert!(!raw[r31].contains('▶'), "only the newest row carries ▶");
        let text = raw.join("\n");
        assert!(text.contains("[R] reprobe"), "reprobe action missing");
        assert!(
            text.contains("[enter] versions"),
            "versions action bar missing"
        );
        let reprobe_row = raw
            .iter()
            .position(|l| l.contains("[R] reprobe"))
            .expect("reprobe row");
        let _ = render(&app, 120, 40);
        let hits = app.hits.borrow();
        assert!(hits
            .iter()
            .any(|h| h.action == HitAction::Key('R') && h.rect.y as usize == reprobe_row));
        assert!(hits.iter().any(|h| h.action == HitAction::Enter));
    }

    #[test]
    fn nexus_versions_cap_keeps_newest_five_and_older_count() {
        let files = crate::nexus::ModFiles {
            mod_id: 7000,
            fetched_at: Some("2026-12-18T15:00:00Z".into()),
            files: (0..7)
                .map(|i| crate::nexus::ModFile {
                    name: Some(format!("Old Build {}", i)),
                    version: Some(format!("1.{}.0", i)),
                    category: Some("MAIN".into()),
                    size_in_bytes: Some(1_000_000 + i as u64 * 10_000),
                    uploaded_time: Some(format!("2025-01-{:02}T00:00:00Z", i + 1)),
                    ..Default::default()
                })
                .collect(),
        };
        let app = app_with_fixture(
            fixture_mod(7000, "Old Mod", "1.6.0", "Outfit manager."),
            vec![],
            Some(files),
        );
        let raw = render_raw(&app, 120, 40);
        let marked = raw
            .iter()
            .find(|l| l.contains('▶'))
            .unwrap_or_else(|| panic!("newest row missing:\n{}", raw.join("\n")));
        assert!(
            marked.contains("1.6.0"),
            "newest version should be marked: {marked:?}"
        );
        let text = raw.join("\n");
        for i in 2..=6 {
            assert!(text.contains(&format!("1.{i}.0")), "newest five row 1.{i}.0 missing");
        }
        assert!(!text.contains("1.0.0"), "oldest version should be capped");
        assert!(text.contains("+2 older"), "older count missing: {text}");
    }

    #[test]
    fn nexus_counterpart_block_shows_tracked_floor_and_jump_hit() {
        let entry = manifest_entry(
            "Dark Future",
            "1.7.0",
            StatusKind::Installed,
            &[("ArchiveXL", Some("1.28.8")), ("Codeware", Some("1.22.0"))],
        );
        let app = app_with_fixture(
            fixture_mod(1234, "Dark Future", "2.0.0", "A redscript mod with .archive files."),
            vec![entry],
            None,
        );
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("INSTALLED COUNTERPART"), "block missing");
        assert!(text.contains("Dark Future"), "manifest name missing");
        assert!(text.contains("● INSTALLED"), "manifest status word missing");
        assert!(text.contains("tracked v1.7.0"), "tracked version missing");
        assert!(text.contains("latest v2.0.0"), "latest version missing");
        assert!(text.contains("FRAMEWORK FLOOR"), "floor view missing");
        assert!(text.contains("1.28.8"), "floor value missing");
        assert!(text.contains("bump needed"), "floor state missing");
        assert!(text.contains("[x] open in mods"), "jump link missing");
        let raw = render_raw(&app, 120, 40);
        let j_row = raw
            .iter()
            .position(|l| l.contains("[x] open in mods"))
            .expect("jump link row");
        let v_row = raw
            .iter()
            .position(|l| l.contains("[enter] probe versions"))
            .expect("probe CTA row");
        let hits = app.hits.borrow();
        assert!(hits
            .iter()
            .any(|h| h.action == HitAction::Key('x') && h.rect.y as usize == j_row));
        assert!(hits
            .iter()
            .any(|h| h.action == HitAction::Key('v') && h.rect.y as usize == v_row));
        assert!(hits
            .iter()
            .any(|h| h.action == HitAction::Enter && h.rect.y as usize == v_row));
        assert!(!hits.iter().any(|h| h.action == HitAction::Key('V')));
        assert!(!hits.iter().any(|h| h.action == HitAction::Key('L')));
    }

    #[test]
    fn nexus_counterpart_block_absent_without_manifest_match() {
        let app = app_with_fixture(
            fixture_mod(1234, "Dark Future", "2.0.0", "A redscript mod with .archive files."),
            vec![],
            None,
        );
        let text = render(&app, 120, 40).join("\n");
        assert!(!text.contains("INSTALLED COUNTERPART"));
        assert!(!text.contains("[x] open in mods"));
        let _ = render(&app, 120, 40);
        assert!(!app
            .hits
            .borrow()
            .iter()
            .any(|h| h.action == HitAction::Key('j')));
    }

    #[test]
    fn nexus_counterpart_heading_matches_installed_or_manifest() {
        for (kind, expected) in [
            (StatusKind::Installed, "INSTALLED COUNTERPART"),
            (StatusKind::Deferred, "MANIFEST COUNTERPART"),
        ] {
            let app = app_with_fixture(
                fixture_mod(1234, "Dark Future", "2.0.0", "A redscript mod."),
                vec![manifest_entry("Dark Future", "1.7.0", kind, &[])],
                None,
            );
            let text = render(&app, 120, 40).join("\n");
            assert!(
                text.contains(expected),
                "{kind:?} counterpart heading should be {expected:?}:\n{text}"
            );
            let other = if expected == "INSTALLED COUNTERPART" {
                "MANIFEST COUNTERPART"
            } else {
                "INSTALLED COUNTERPART"
            };
            assert!(
                !text.contains(other),
                "{kind:?} should not show {other:?}\n{text}"
            );
        }
    }

    #[test]
    fn nexus_versions_overlay_lists_versions_and_registers_rows() {
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            Some(fixture_files(6945)),
        );
        app.overlay = Some(Overlay::Versions {
            mod_id: 6945,
            mod_name: "Equipment-EX".into(),
            selected: 1,
        });
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let text = raw.join("\n");
            assert!(
                text.contains("VERSIONS #6945 Equipment-EX"),
                "{w}x{h}: versions title missing"
            );
            let title_row = raw
                .iter()
                .position(|l| l.contains("VERSIONS #6945"))
                .expect("versions modal title row");
            let find_in_modal = |needle: &str, size: &str| -> usize {
                raw.iter()
                    .enumerate()
                    .skip(title_row)
                    .find(|(_, l)| l.contains(needle) && l.contains(size))
                    .map(|(i, _)| i)
                    .unwrap_or_else(|| panic!("{w}x{h}: {needle} row missing:\n{text}"))
            };
            let r33 = find_in_modal("1.3.3", "2.5 MB");
            let r31 = find_in_modal("1.3.1", "2.4 MB");
            let r29 = find_in_modal("1.2.9", "1.8 MB");
            let (left, right, _top, _bottom) = assert_popup_box(&raw, "VERSIONS #6945", w, h);
            assert_popup_title_centred(&raw, "VERSIONS #6945");
            let modal_seg = |row: usize| -> String {
                raw[row]
                    .chars()
                    .skip(left)
                    .take(right - left + 1)
                    .collect()
            };
            assert!(r33 < r31 && r31 < r29, "{w}x{h}: versions not newest-first");
            assert!(modal_seg(r31).contains('▌'), "{w}x{h}: selected row marker missing");
            assert!(
                !modal_seg(r33).contains('▌'),
                "{w}x{h}: only selected row carries ▌: {:?}",
                modal_seg(r33)
            );
            for row in [r33, r31, r29] {
                let seg = modal_seg(row);
                assert!(
                    !seg.contains('▲') && !seg.contains('▶'),
                    "{w}x{h}: version row still carries a pick marker: {seg:?}"
                );
            }
            assert!(raw[r31].contains("2026-08-01"), "{w}x{h}: date missing");
            let pos_line = raw
                .iter()
                .find(|l| l.contains("2/3"))
                .unwrap_or_else(|| panic!("{w}x{h}: versions position missing"));
            assert!(
                !pos_line.contains("2/3│"),
                "{w}x{h}: versions counter touches the modal border: {pos_line:?}"
            );
            let hits = app.hits.borrow();
            for i in 0..3 {
                assert!(
                    hits.iter().any(|h| h.action == HitAction::VersionRow(i)),
                    "{w}x{h}: row {i} hit missing"
                );
            }
            assert!(
                hits.iter().any(|h| h.action == HitAction::Esc),
                "{w}x{h}: outside-click Esc hit missing"
            );
            assert!(
                hits.iter().any(|h| h.action == HitAction::Down),
                "{w}x{h}: versions footer [↑↓] hit missing"
            );
        }
    }

    #[test]
    fn nexus_soft_flags_are_rendered_with_2_51_caveat() {
        let app = app_with_fixture(
            fixture_mod(
                4242,
                "Archive Mod",
                "1.0.0",
                "Updated for game 2.51. Drop the .archive into archive/pc/mod.",
            ),
            vec![],
            None,
        );
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("SOFT FLAGS"), "soft flags section missing");
        assert!(
            text.contains("targets game 2.51 — unverified on our"),
            "2.51 caveat missing: {text}"
        );
        assert!(text.contains("CLASSIFICATION"), "reasons section missing");
    }

    #[test]
    fn mods_detail_x_on_nexus_line_is_clickable() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        let raw = render_raw(&app, 120, 40);
        let line_row = raw
            .iter()
            .position(|l| l.contains("[x] on nexus"))
            .expect("x link missing from MODS detail");
        let hits = app.hits.borrow();
        assert!(
            hits.iter()
                .any(|h| h.action == HitAction::Key('x') && h.rect.y as usize == line_row),
            "x hit missing on the [x] on nexus line"
        );
    }

    #[test]
    fn mods_display_rows_group_fixed_order_and_alphabetical() {
        let app = app_for_repo();
        let filtered = app.mods_filtered();
        let rows = mods_display_rows(&filtered, &app.repo.mods);
        let mut seen_groups: Vec<StatusKind> = Vec::new();
        let mut current: Option<StatusKind> = None;
        let mut last_name = String::new();
        let mut mod_rows = 0usize;
        for row in &rows {
            match row {
                ModsRow::Header { kind, .. } => {
                    seen_groups.push(*kind);
                    current = Some(*kind);
                    last_name.clear();
                }
                ModsRow::Mod { repo, .. } => {
                    let m = &app.repo.mods[*repo];
                    assert_eq!(Some(m.effective_kind()), current, "row outside its group");
                    let name = m.name.to_lowercase();
                    assert!(
                        name >= last_name,
                        "{} out of alphabetical order inside {:?}",
                        m.name,
                        m.kind
                    );
                    last_name = name;
                    mod_rows += 1;
                }
            }
        }
        assert_eq!(mod_rows, app.repo.mod_count(), "every mod appears once");
        let expected: Vec<StatusKind> = StatusKind::all()
            .iter()
            .copied()
            .filter(|k| {
                app.repo
                    .mods
                    .iter()
                    .any(|m| !app.repo.is_framework_mod(m) && m.effective_kind() == *k)
            })
            .collect();
        assert_eq!(seen_groups, expected, "fixed group order, no empty headers");
        let mut i = 0usize;
        while i < rows.len() {
            if let ModsRow::Header { kind, count } = rows[i] {
                let mut j = i + 1;
                while j < rows.len() && matches!(rows[j], ModsRow::Mod { .. }) {
                    j += 1;
                }
                assert_eq!(j - i - 1, count, "header count for {kind:?}");
                i = j;
            } else {
                i += 1;
            }
        }
    }

    #[test]
    fn mods_list_renders_group_headers_and_status_filter_hides_groups() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        // tall enough that every group header (42 installed rows first) is on screen
        let text = render(&app, 120, 80).join("\n");
        let installed = app
            .repo
            .mods
            .iter()
            .filter(|m| !app.repo.is_framework_mod(m) && m.effective_kind() == StatusKind::Installed)
            .count();
        let deferred = app
            .repo
            .mods
            .iter()
            .filter(|m| !app.repo.is_framework_mod(m) && m.effective_kind() == StatusKind::Deferred)
            .count();
        assert!(
            text.contains(&format!("── installed · {installed}")),
            "installed header missing"
        );
        assert!(
            text.contains(&format!("── deferred · {deferred}")),
            "deferred header missing"
        );
        let pos_installed = text.find("── installed ·").expect("installed header");
        let pos_deferred = text.find("── deferred ·").expect("deferred header");
        assert!(pos_installed < pos_deferred, "installed before deferred");

        app.mods.status_filter = Some(StatusKind::Deferred);
        let only = render(&app, 120, 40).join("\n");
        assert!(
            only.contains(&format!("── deferred · {deferred}")),
            "filtered deferred header missing"
        );
        assert!(
            !only.contains("── installed ·"),
            "status filter must hide other groups"
        );
        assert_eq!(app.mods_filtered().len(), deferred);
    }

    #[test]
    fn mods_detail_shows_installed_version_and_held_upgrade() {
        let mut entry = manifest_entry(
            "Dark Future",
            "1.7.0",
            StatusKind::Installed,
            &[("ArchiveXL", Some("1.28.8")), ("Codeware", Some("1.22.0"))],
        );
        entry.installed_version = Some("1.5.6".into());
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        app.repo.mods = vec![entry];
        app.mods.selected = 0;
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains("● INSTALLED"),
            "held-upgrade mod must present as installed:\n{text}"
        );
        assert!(
            text.contains("▲ 1.5.6"),
            "list row must mark the installed version ahead of the candidate:\n{text}"
        );
        assert!(
            text.contains("installed 1.5.6 · tracked candidate 1.7.0"),
            "installed/tracked line missing:\n{text}"
        );
        assert!(text.contains("HELD UPGRADE"), "held-upgrade heading missing");
        assert!(text.contains("needs ≥ 1.28.8"), "per-framework floor missing");
        assert!(text.contains("have 1.27.4"), "per-framework have missing");
        assert!(text.contains("needs ≥ 1.22.0"));
        assert!(text.contains("have 1.21.2"));

        // floors satisfied -> installed line stays, no held-upgrade section
        let mut ok_entry = manifest_entry(
            "Dark Future",
            "1.7.0",
            StatusKind::Installed,
            &[("ArchiveXL", Some("1.20.0"))],
        );
        ok_entry.installed_version = Some("1.5.6".into());
        app.repo.mods = vec![ok_entry];
        app.mods.selected = 0;
        let ok_text = render(&app, 120, 40).join("\n");
        assert!(ok_text.contains("installed 1.5.6 · tracked candidate 1.7.0"));
        assert!(!ok_text.contains("HELD UPGRADE"));
    }

    #[test]
    fn version_cols_omit_date_column_when_no_dates_present() {
        let nodate = ModFile {
            version: Some("1.0.0".into()),
            size_in_bytes: Some(1024),
            category: Some("MAIN".into()),
            ..Default::default()
        };
        let cols = version_cols(&[&nodate], 80, "  ");
        assert_eq!(cols.date, DateStyle::None);
        assert!(cols.show_cat);
        let dated = ModFile {
            uploaded_time: Some("2026-01-01T00:00:00Z".into()),
            ..nodate.clone()
        };
        let dated_cols = version_cols(&[&dated], 80, "  ");
        assert_eq!(dated_cols.date, DateStyle::Full);
    }

    #[test]
    fn mods_deferred_group_is_filterable_with_chip_and_cycle() {
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        let entry = manifest_entry("Deferred Mod", "1.0", StatusKind::Deferred, &[]);
        app.repo.mods = vec![entry];
        app.mods.status_filter = None;
        app.mods.selected = 0;
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains("── deferred · 1 ──"),
            "deferred group header missing:\n{text}"
        );
        let hits = app.hits.borrow();
        assert!(
            hits.iter()
                .any(|h| h.action == HitAction::StatusFilter(Some(StatusKind::Deferred))),
            "deferred status chip hit missing"
        );
        drop(hits);
        app.cycle_status_filter();
        app.cycle_status_filter();
        assert_eq!(app.mods.status_filter, Some(StatusKind::Deferred));
        let filtered_text = render(&app, 120, 40).join("\n");
        assert!(filtered_text.contains("── deferred · 1 ──"));
        assert!(!filtered_text.contains("── installed ·"));
        let _ = render(&app, 72, 24);
    }

    #[test]
    fn footers_of_mods_and_nexus_keep_only_global_keys() {
        let mut app = app_for_repo();
        for tab in [Tab::Mods, Tab::Nexus] {
            app.tab = tab;
            for (w, h) in [(120u16, 40u16), (72, 24)] {
                let text = render(&app, w, h).join("\n");
                let footer = text
                    .lines()
                    .rev()
                    .find(|l| l.contains("[esc] hero"))
                    .unwrap_or_else(|| panic!("{tab:?} {w}x{h}: footer missing"));
                for global in ["[esc] hero", "[?] help", "[q] quit"] {
                    assert!(
                        footer.contains(global),
                        "{tab:?} {w}x{h}: footer lost {global}: {footer:?}"
                    );
                }
                // every page-specific keycap is gone from the footer
                for gone in [
                    "p]", "a]", "r]", "x]", "v]", "d]", "/]", "f]", "s]", "o]", "↑↓", "V]",
                    "L]", "C]",
                ] {
                    assert!(
                        !footer.contains(gone),
                        "{tab:?} {w}x{h}: footer still shows {gone}: {footer:?}"
                    );
                }
            }
        }
        // the running-job footer keeps the console keycap, still without page keys
        app.tab = Tab::Nexus;
        app.job = Some(crate::jobs::RunningJob {
            title: "probe versions #6945".into(),
            kind: crate::jobs::JobKind::NexusFiles,
            target: None,
            lines: vec!["probe: ok".into()],
            done: false,
            code: None,
            scroll: 0,
            rx: std::sync::mpsc::channel().1,
            show_console: false,
        });
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("[c] console"), "running-job footer lost the console keycap");
    }

    #[test]
    fn overview_and_hero_footers_are_unchanged_by_the_dedup() {
        let mut app = app_for_repo();
        app.tab = Tab::Hero;
        let hero = render(&app, 120, 44).join("\n");
        for want in [
            "[enter] open",
            "[m] launch modded",
            "[n] launch vanilla",
            "[?] help",
            "[q] quit",
        ] {
            assert!(hero.contains(want), "hero footer lost {want}");
        }
        app.tab = Tab::Overview;
        let ov = render(&app, 120, 40).join("\n");
        for want in [
            "[m] modded",
            "[n] vanilla",
            "[p] preflight",
            "[v] verify",
            "[r] reload",
        ] {
            assert!(ov.contains(want), "overview footer lost {want}");
        }
    }

    #[test]
    fn mods_action_bar_greys_add_when_loaded_and_remove_when_not() {
        use crate::handle_key;
        use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
        let mut app = app_for_repo();
        app.tab = Tab::Mods;
        app.mods.status_filter = None;
        app.mods.query.clear();
        let installed_pos = app
            .mods_filtered()
            .iter()
            .position(|i| app.repo.mods[*i].kind == StatusKind::Installed)
            .expect("an installed mod");
        app.mods.selected = installed_pos;
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("[r] remove"), "remove token missing: {text}");
        {
            let hits = app.hits.borrow();
            assert!(
                !hits.iter().any(|h| h.action == HitAction::Key('a')),
                "add must be greyed (no hit) for a loaded mod"
            );
            assert!(
                hits.iter().any(|h| h.action == HitAction::Key('r')),
                "remove must be clickable for a loaded mod"
            );
        }
        // pressing the greyed key is ignored for that mod
        handle_key(&mut app, KeyEvent::new(KeyCode::Char('a'), KeyModifiers::NONE));
        assert!(app.confirm.is_none(), "greyed add must not open a confirm");
        assert!(app.job.is_none(), "greyed add must not start a job");

        // a held-upgrade entry (manifest deferred + installed_version on disk)
        // presents as loaded: add greyed, remove active
        app.confirm = None;
        let held = app
            .mods_filtered()
            .iter()
            .copied()
            .find(|i| app.repo.mods[*i].installed_at_older())
            .expect("a held-upgrade entry");
        app.mods.selected = held;
        let _ = render(&app, 120, 40);
        {
            let hits = app.hits.borrow();
            assert!(
                !hits.iter().any(|h| h.action == HitAction::Key('a')),
                "a held-upgrade entry is loaded: add must be greyed"
            );
            assert!(
                hits.iter().any(|h| h.action == HitAction::Key('r')),
                "a held-upgrade entry is loaded: remove must be clickable"
            );
        }

        // a deferred mod with nothing on disk: remove greyed, add active
        let deferred_pos = app
            .mods_filtered()
            .iter()
            .position(|i| !mod_is_loaded(&app.repo.mods[*i]))
            .expect("an unloaded mod");
        app.mods.selected = deferred_pos;
        let _ = render(&app, 120, 40);
        {
            let hits = app.hits.borrow();
            assert!(
                !hits.iter().any(|h| h.action == HitAction::Key('r')),
                "remove must be greyed (no hit) for an unloaded mod"
            );
            assert!(
                hits.iter().any(|h| h.action == HitAction::Key('a')),
                "add must be clickable for an unloaded mod"
            );
        }
        handle_key(&mut app, KeyEvent::new(KeyCode::Char('r'), KeyModifiers::NONE));
        assert!(app.job.is_none(), "greyed remove must not start a job");
        handle_key(&mut app, KeyEvent::new(KeyCode::Char('a'), KeyModifiers::NONE));
        assert!(
            matches!(app.confirm, Some(ConfirmAction::Admit { .. })),
            "active add should ask for confirmation"
        );
    }

    #[test]
    fn nexus_sections_render_headers_and_state_badges() {
        let mods = vec![
            fixture_mod(107, "Cyber Engine Tweaks", "1.39.2", "Scripting framework."),
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            fixture_mod(6947, "Deferred Mod", "1.0.0", "Deferred mod."),
            fixture_mod(6949, "Other Mod", "1.0.0", "Other mod."),
            fixture_mod(7000, "Unknown Mod", "1.0.0", "No manifest match."),
        ];
        let manifest = vec![
            manifest_entry("Equipment-EX", "1.3.1", StatusKind::Installed, &[]),
            manifest_entry("Deferred Mod", "1.0.0", StatusKind::Deferred, &[]),
            manifest_entry("Other Mod", "1.0.0", StatusKind::Deferred, &[]),
        ];
        let app = app_with_catalog(mods, manifest);
        let raw = render_raw(&app, 120, 40);
        let text = raw.join("\n");
        for header in [
            "── ported frameworks · 1 ──",
            "── my mods · 3 ──",
            "── other mods · 1 ──",
        ] {
            assert!(text.contains(header), "section header missing: {header}\n{text}");
        }
        let pos = |needle: &str| text.find(needle).unwrap_or_else(|| panic!("{needle:?} missing"));
        assert!(pos("ported frameworks") < pos("my mods"));
        assert!(pos("my mods") < pos("other mods"));
        for badge in [
            "◆ framework",
            "● installed",
            "◇ deferred",
        ] {
            assert!(text.contains(badge), "state badge missing: {badge}\n{text}");
        }
        assert!(!text.contains('▣'), "multi-select check column must be gone");
        // selected row has the focus marker; no extra checkbox column
        let row = raw
            .iter()
            .find(|l| l.contains("Cyber Engine Tweaks") && !l.contains('↗'))
            .expect("focused catalog row");
        assert!(row.contains('▌'), "focused row marker missing: {row:?}");
        // the unmatched mod carries the faint dash state
        let unknown = raw
            .iter()
            .find(|l| l.contains("Unknown Mod"))
            .expect("unknown mod row");
        assert!(unknown.contains('—'), "unmatched state dash missing: {unknown:?}");
    }

    #[test]
    fn nexus_filter_chips_show_labels_and_active_title() {
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            None,
        );
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("[g] category: all"), "category chip missing:\n{text}");
        assert!(text.contains("[a] content: all"), "content chip missing:\n{text}");
        assert!(text.contains("[m] scope: all"), "scope chip missing:\n{text}");
        assert!(text.contains("CATALOG · 1"), "inactive title missing");
        assert!(!text.contains("CATALOG · 1/1"), "inactive title should omit ratio");
        {
            let hits = app.hits.borrow();
            for action in [
                HitAction::Key('g'),
                HitAction::Key('a'),
                HitAction::Key('m'),
            ] {
                assert!(hits.iter().any(|h| h.action == action), "chip hit missing: {action:?}");
            }
        }
        // query activates the shown/total title
        app.nexus.query = "zzz-no-match".into();
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains("CATALOG · 0/1"),
            "query should switch title to shown/total:\n{text}"
        );
        app.nexus.query.clear();
        // category filter
        app.nexus.category_filter = Some("Apparel".into());
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("[g] category: Apparel"), "category chip label missing:\n{text}");
        assert!(text.contains("CATALOG · 1/1"), "category filter should mark title active");
        app.nexus.category_filter = None;
        // scope filter
        app.cycle_nexus_scope();
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains("[m] scope: frameworks"),
            "scope chip label missing:\n{text}"
        );
        assert!(
            text.contains("CATALOG · 0/1"),
            "scope filter should mark title active:\n{text}"
        );
        // 72x24 compacts the chips to one clickable row
        let narrow = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            None,
        );
        let text = render(&narrow, 72, 24).join("\n");
        for needle in ["[g] cat: all", "[a] all", "[m] all"] {
            assert!(text.contains(needle), "compact chip missing at 72x24: {needle:?}\n{text}");
        }
        let hits = narrow.hits.borrow();
        for action in [
            HitAction::Key('g'),
            HitAction::Key('a'),
            HitAction::Key('m'),
        ] {
            assert!(
                hits.iter().any(|h| h.action == action),
                "compact chip hit missing: {action:?}"
            );
        }
        drop(hits);
        let _ = render(&narrow, 72, 24);
    }

    #[test]
    fn nexus_adult_filter_cycles_content_and_title() {
        let mut m = fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager.");
        m.adult_content = Some(true);
        let mut app = app_with_fixture(m, vec![], None);
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("[a] content: all"), "initial content label missing");
        assert!(text.contains("CATALOG · 1"), "initial title missing");
        assert!(text.contains("18+"), "amber 18+ badge missing from detail");
        app.cycle_adult_filter();
        assert_eq!(app.nexus.adult_filter, AdultFilter::Hide18Plus);
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains(&format!("[a] content: {}", AdultFilter::Hide18Plus.label())),
            "hide 18+ chip missing:\n{text}"
        );
        assert!(
            text.contains("CATALOG · 0/1"),
            "hide filter title should be shown/total:\n{text}"
        );
        app.cycle_adult_filter();
        assert_eq!(app.nexus.adult_filter, AdultFilter::Only18Plus);
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains(&format!("[a] content: {}", AdultFilter::Only18Plus.label())),
            "only 18+ chip missing:\n{text}"
        );
        assert!(text.contains("CATALOG · 1/1"), "only filter title active missing");
        app.cycle_adult_filter();
        assert_eq!(app.nexus.adult_filter, AdultFilter::All);
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("CATALOG · 1"), "all filter title should be inactive");
    }

    #[test]
    fn nexus_categories_overlay_lists_all_and_counts() {
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            None,
        );
        app.overlay = Some(Overlay::Categories { selected: 1 });
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let text = raw.join("\n");
            assert!(text.contains("CATEGORY FILTER"), "{w}x{h}: modal title missing");
            assert!(text.contains("all categories · 1"), "{w}x{h}: all row missing");
            assert!(text.contains("Apparel · 1"), "{w}x{h}: category row missing");
            assert!(
                text.contains("[↑↓/enter] choose"),
                "{w}x{h}: footer choose hint missing"
            );
            assert!(text.contains("[esc] close"), "{w}x{h}: footer close hint missing");
            let selected = raw
                .iter()
                .find(|l| l.contains("Apparel · 1"))
                .expect("category row");
            assert!(selected.contains('▌'), "{w}x{h}: selected marker missing: {selected:?}");
            let hits = app.hits.borrow();
            assert!(
                hits.iter().any(|h| h.action == HitAction::CategoryPick(0)),
                "{w}x{h}: all-categories hit missing"
            );
            assert!(
                hits.iter().any(|h| h.action == HitAction::CategoryPick(1)),
                "{w}x{h}: category hit missing"
            );
            assert!(
                hits.iter().any(|h| h.action == HitAction::Esc),
                "{w}x{h}: close hit missing"
            );
            assert!(
                hits.iter().any(|h| h.action == HitAction::Enter),
                "{w}x{h}: choose hit missing"
            );
        }
        let cells = frame_cells(&app, 120, 40);
        let y = (0..40)
            .find(|y| {
                let row: String = cells[*y].iter().map(|c| c.0.as_str()).collect();
                row.contains("Apparel · 1")
            })
            .expect("selected category row");
        let x = (0..120)
            .find(|x| cells[y][*x].0 == "A")
            .expect("Apparel cell");
        assert_eq!(cells[y][x].1, YELLOW, "selected category should be yellow");
        assert!(cells[y][x].2.contains(Modifier::BOLD), "selected category should be bold");
    }

    #[test]
    fn nexus_narrow_compacts_columns_without_clipping_names() {
        let app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            None,
        );
        let raw = render_raw(&app, 72, 24);
        let text = raw.join("\n");
        let row = raw
            .iter()
            .find(|l| l.contains("Equipment-EX") && !l.contains('↗'))
            .unwrap_or_else(|| panic!("narrow catalog row missing:\n{text}"));
        assert!(
            row.contains("Equipment-EX") && !row.contains('…'),
            "narrow list clipped the mod name: {row:?}"
        );
        assert!(text.contains("[g] cat: all"), "compact filter chips missing");
        let hits = app.hits.borrow();
        for action in [
            HitAction::Key('g'),
            HitAction::Key('a'),
            HitAction::Key('m'),
            HitAction::Key('o'),
        ] {
            assert!(
                hits.iter().any(|h| h.action == action),
                "narrow control hit missing: {action:?}"
            );
        }
    }

    #[test]
    fn nexus_tags_and_description_styling_helpers() {
        let tags = format_tags(&["Combat".to_string(), "Cyberware".to_string()], 60);
        let text: String = tags
            .iter()
            .flat_map(|l| l.spans.iter().map(|sp| sp.content.to_string()))
            .collect::<Vec<_>>()
            .join("");
        assert!(
            text.contains("tags  #Combat · #Cyberware"),
            "tag line missing hashed tags: {text:?}"
        );
        let lines = description_lines(
            "INTRO\n\n\n\nBody copy that is long enough to wrap across the narrow card width here.\nFeatures:\n- A long bullet item that should wrap onto a hanging indent line cleanly\n1. First numbered item\n2. Second numbered item",
            40,
        );
        let joined: Vec<String> = lines
            .iter()
            .map(|l| l.spans.iter().map(|sp| sp.content.as_ref()).collect::<String>())
            .collect();
        let text = joined.join("\n");
        assert!(text.contains("INTRO"), "heading text lost");
        assert!(text.contains("Features:"), "colon heading text lost");
        assert!(text.contains("• A long bullet item"), "bullet marker missing:\n{text}");
        assert!(text.contains("1. First numbered item"), "numbered item missing:\n{text}");
        assert!(text.contains("2. Second numbered item"), "second numbered item lost");
        assert!(
            text.contains("Body copy that is long enough"),
            "paragraph text lost:\n{text}"
        );
        assert!(
            text.contains("narrow card width here."),
            "wrapped paragraph tail lost:\n{text}"
        );
        // no two consecutive blank lines
        let mut prev_blank = false;
        for line in &joined {
            let blank = line.trim().is_empty();
            assert!(!(blank && prev_blank), "more than one blank line kept:\n{text}");
            prev_blank = blank;
        }
        // headings are bold
        let intro = lines
            .iter()
            .find(|l| l.spans.iter().any(|sp| sp.content.contains("INTRO")))
            .expect("INTRO line");
        assert!(
            intro
                .spans
                .iter()
                .any(|sp| sp.content.contains("INTRO") && sp.style.add_modifier.contains(Modifier::BOLD)),
            "all-caps heading should be bold"
        );
        let feat = lines
            .iter()
            .find(|l| l.spans.iter().any(|sp| sp.content.contains("Features:")))
            .expect("Features line");
        assert!(
            feat.spans
                .iter()
                .any(|sp| sp.content.contains("Features:") && sp.style.add_modifier.contains(Modifier::BOLD)),
            "colon heading should be bold"
        );
        // bullet continuation keeps the hanging indent
        let line_text = |l: &Line| -> String {
            l.spans.iter().map(|sp| sp.content.as_ref()).collect()
        };
        let bullet_idx = lines
            .iter()
            .position(|l| line_text(l).contains("• A long bullet"))
            .expect("bullet line");
        let bullet_text: Vec<String> = lines[bullet_idx..]
            .iter()
            .take_while(|l| !line_text(l).contains("1. First"))
            .map(|l| line_text(l))
            .collect();
        if bullet_text.len() > 1 {
            assert!(
                bullet_text[1].starts_with("    "),
                "bullet continuation lost hanging indent: {:?}",
                bullet_text[1]
            );
        }
    }

    #[test]
    fn nexus_detail_tags_line_uses_tag_names_hashes() {
        let mut m = fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager.");
        m.tags = vec![
            crate::nexus::NameRef { name: "Combat".into() },
            crate::nexus::NameRef { name: "Cyberware".into() },
        ];
        let app = app_with_fixture(m, vec![], None);
        let text = render(&app, 120, 40).join("\n");
        assert!(
            text.contains("tags  #Combat · #Cyberware"),
            "tags line missing: {text}"
        );
        assert!(!text.contains("##Combat"), "hashes should not double up");
    }

    #[test]
    fn nexus_detail_summary_is_a_lead_block_and_description_is_styled() {
        let mut m = fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager.");
        m.summary = Some("Manage outfits quickly.".into());
        m.description = Some(
            "FEATURES\n\n\n\n- Outfit slots\n1. Cypress\n\nBody copy for the mod.".into(),
        );
        let app = app_with_fixture(m, vec![], None);
        let text = render(&app, 120, 60).join("\n");
        assert!(text.contains("SUMMARY"), "SUMMARY heading missing");
        assert!(
            text.contains("▎ Manage outfits quickly."),
            "summary lead block missing:\n{text}"
        );
        assert!(text.contains("DESCRIPTION"), "DESCRIPTION heading missing");
        assert!(text.contains("FEATURES"), "description heading text missing");
        assert!(text.contains("• Outfit slots"), "description bullet missing");
        assert!(text.contains("1. Cypress"), "description numbered item missing");
        assert!(text.contains("Body copy for the mod."), "description body missing");
    }


    /// Cell snapshot of one rendered frame: symbol + foreground + modifiers.
    fn frame_cells(app: &App, w: u16, h: u16) -> Vec<Vec<(String, ratatui::style::Color, Modifier)>> {
        let backend = TestBackend::new(w, h);
        let mut terminal = Terminal::new(backend).unwrap();
        terminal.draw(|f| draw(f, app)).unwrap();
        let buf = terminal.backend().buffer();
        (0..h)
            .map(|y| {
                (0..w)
                    .map(|x| {
                        let c = &buf[(x, y)];
                        (c.symbol().to_string(), c.fg, c.modifier)
                    })
                    .collect()
            })
            .collect()
    }

    #[test]
    fn title_hover_underlines_only_the_name_and_arrow_spans() {
        // The NEXUS candidate title row also carries the tier badge; hovering it
        // must restyle only the name + ` ↗` spans so the badge keeps its colour.
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            None,
        );
        let before = frame_cells(&app, 120, 40);
        let title_y = (0..40)
            .find(|y| {
                let row: String = before[*y].iter().map(|c| c.0.as_str()).collect();
                row.contains("Equipment-EX ↗")
            })
            .expect("title row");
        let name_x = (0..120)
            .find(|x| before[title_y][*x].0 == "E")
            .expect("name cell");
        app.mouse = Some((name_x as u16 + 1, title_y as u16));
        let after = frame_cells(&app, 120, 40);
        let row = &after[title_y];
        for x in name_x..name_x + "Equipment-EX".len() {
            assert!(
                row[x].2.contains(Modifier::UNDERLINED),
                "hovered name cell {x} is not underlined"
            );
        }
        let arrow_x = (0..120)
            .find(|x| row[*x].0 == "↗")
            .expect("arrow cell");
        assert!(
            row[arrow_x].2.contains(Modifier::UNDERLINED),
            "hovered ↗ hint is not underlined"
        );
        // the tier badge and every cell right of it keep their exact style
        for x in arrow_x + 1..120 {
            assert!(
                !row[x].2.contains(Modifier::UNDERLINED),
                "hover leaked the underline past the ↗ hint at {x} ({:?})",
                row[x].0
            );
            assert_eq!(
                before[title_y][x].1, row[x].1,
                "hover changed the colour at {x} ({:?})",
                row[x].0
            );
        }
        // cells left of the name (border / indent) are untouched too
        for x in 0..name_x {
            assert!(
                !row[x].2.contains(Modifier::UNDERLINED),
                "hover leaked the underline before the name at {x}"
            );
        }
    }

    #[test]
    fn single_purpose_link_lines_keep_the_full_line_hover() {
        // A line that is nothing but a link (`[x] open in mods`) still takes the
        // whole-line underline/brighten treatment.
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![manifest_entry("Equipment-EX", "1.3.1", StatusKind::Installed, &[])],
            Some(fixture_files(6945)),
        );
        let plain = render(&app, 120, 40);
        let link_y = plain
            .iter()
            .position(|l| l.contains("[x] open in mods"))
            .expect("counterpart link row");
        let (hx, _) = {
            let _ = render(&app, 120, 40);
            let hits = app.hits.borrow();
            let hit = hits
                .iter()
                .find(|h| h.action == HitAction::Key('x') && h.rect.y as usize == link_y)
                .expect("x hit on the link row");
            (hit.rect.x, hit.rect.y)
        };
        app.mouse = Some((hx + 2, link_y as u16));
        let after = frame_cells(&app, 120, 40);
        let row = &after[link_y];
        let underlined = row.iter().filter(|c| c.2.contains(Modifier::UNDERLINED)).count();
        assert!(
            underlined >= "[x] open in mods".len(),
            "single-purpose link line should underline as a whole (got {underlined} cells)"
        );
        // and the whole row got the bright text colour
        let bright = row
            .iter()
            .filter(|c| c.1 == crate::theme::TEXT && c.0 != " ")
            .count();
        assert!(bright >= "[x] open in mods".len(), "link line did not brighten: {bright}");
    }

    #[test]
    fn action_bar_ladders_are_monotone_and_fit_keys_only_last() {
        for (name, ladder, keys) in [
            ("mods", MODS_BAR_LADDER, &["a", "r", "v", "x"][..]),
            ("nexus", NEXUS_BAR_LADDER, &["o", "enter", "x"][..]),
        ] {
            let widths: Vec<usize> = ladder
                .iter()
                .map(|(labels, sep)| {
                    labels
                        .iter()
                        .enumerate()
                        .map(|(i, l)| keys[i].chars().count() + 2 + l.chars().count())
                        .sum::<usize>()
                        + sep.chars().count() * labels.len().saturating_sub(1)
                })
                .collect();
            assert!(
                widths.windows(2).all(|p| p[0] >= p[1]),
                "{name} ladder not monotone: {widths:?}"
            );
            let (last_labels, _) = ladder.last().unwrap();
            assert_eq!(last_labels.len(), keys.len(), "{name} ladder arity");
            assert!(
                last_labels.iter().all(|l| l.is_empty()),
                "{name} ladder must end with the keys-only rung"
            );
        }
    }

    #[test]
    fn nexus_action_bar_greys_mods_jump_without_a_counterpart() {
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![manifest_entry("Equipment-EX", "1.3.1", StatusKind::Installed, &[])],
            Some(fixture_files(6945)),
        );
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("[x] open in mods"), "counterpart link missing");
        assert!(
            app.hits.borrow().iter().any(|h| h.action == HitAction::Key('x')),
            "x should be clickable with a counterpart"
        );
        // without a manifest match the `[x] mods` token greys out (no hit)
        app.repo.mods.clear();
        let text = render(&app, 120, 40).join("\n");
        assert!(text.contains("[x] mods"), "greyed token should still be drawn");
        assert!(
            !app.hits.borrow().iter().any(|h| h.action == HitAction::Key('x')),
            "greyed `[x] mods` must register no hit"
        );
    }

    #[test]
    fn help_lists_new_nexus_keys_and_drops_load_batch_keys() {
        let mut app = app_for_repo();
        app.overlay = Some(Overlay::Help { scroll: 0 });
        let text = render(&app, 120, 40).join("\n");
        for want in [
            "category filter picker",
            "cycle scope",
            "adult content filter",
            "open the selected mod in the browser",
            "versions modal",
            "reprobe versions cache",
            "MODS: add the selected mod",
        ] {
            assert!(text.contains(want), "help lost {want:?}");
        }
        for gone in [
            "probe every selected",
            "load selected",
            "awaiting a picked",
            "check ~/Downloads now",
            "toggle the focused row",
            "cancel the load queue",
        ] {
            assert!(!text.contains(gone), "obsolete help line kept: {gone:?}");
        }
    }

    #[test]
    fn nexus_empty_state_centres_legend_and_pins_fetch_button() {
        let mut app = app_for_repo();
        app.tab = Tab::Nexus;
        app.nexus.catalog = None;
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let text = raw.join("\n");
            assert!(
                text.contains("NO CATALOG YET"),
                "{w}x{h}: empty heading missing"
            );
            assert!(
                text.contains("[ r ] build explorer index"),
                "{w}x{h}: fetch button missing"
            );
            assert!(
                text.contains("N E X U S"),
                "{w}x{h}: page header title missing"
            );
            assert!(
                !text.contains("▌ NEXUS"),
                "{w}x{h}: old header row should be gone"
            );
            let y = raw
                .iter()
                .position(|l| l.contains("[ r ] build explorer index"))
                .expect("fetch line");
            assert!(
                app.hits
                    .borrow()
                    .iter()
                    .any(|hit| hit.action == HitAction::Key('r') && hit.rect.y as usize == y),
                "{w}x{h}: fetch button hit rect missing on its row"
            );
            let heading = raw
                .iter()
                .find(|l| l.contains("NO CATALOG YET"))
                .expect("empty heading line");
            assert_centered(heading, &format!("nexus empty heading {w}x{h}"));
        }
    }
    #[test]
    fn nexus_versions_overlay_highlights_installed_version() {
        let mut entry = manifest_entry("Equipment-EX", "1.3.1", StatusKind::Installed, &[]);
        entry.installed_version = Some("1.2.9".into());
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![entry],
            Some(fixture_files(6945)),
        );
        app.overlay = Some(Overlay::Versions {
            mod_id: 6945,
            mod_name: "Equipment-EX".into(),
            selected: 0,
        });
        let raw = render_raw(&app, 120, 40);
        let text = raw.join("\n");
        assert!(
            text.contains("installed v1.2.9"),
            "installed version summary line missing:\n{text}"
        );
        let installed_row = raw
            .iter()
            .find(|l| l.contains("1.2.9") && l.contains("1.8 MB"))
            .expect("installed version row");
        assert!(
            installed_row.contains('●'),
            "installed version row should carry the green marker: {installed_row:?}"
        );
        let other_row = raw
            .iter()
            .find(|l| l.contains("1.3.1") && l.contains("2.4 MB"))
            .expect("other version row");
        assert!(
            !other_row.contains('●'),
            "only the installed row carries ●: {other_row:?}"
        );
    }

    #[test]
    fn nexus_arrow_navigation_follows_sectioned_display_order() {
        let mut app = app_with_catalog(
            vec![
                fixture_mod(6945, "Zeta Other", "1.0", "Other."),
                fixture_mod(107, "Cyber Engine Tweaks", "1.39.2", "Framework."),
                fixture_mod(2557, "Alpha Mine", "1.0", "Mine."),
            ],
            vec![manifest_entry("Alpha Mine", "1.0", StatusKind::Installed, &[])],
        );
        app.tab = Tab::Nexus;
        app.nexus.selected = 0;
        let names = |app: &App| -> Vec<String> {
            app.nexus_filtered()
                .iter()
                .map(|i| app.nexus.catalog.as_ref().unwrap().mods[*i].name.clone())
                .collect()
        };
        assert_eq!(
            names(&app),
            vec!["Cyber Engine Tweaks", "Alpha Mine", "Zeta Other"],
            "filtered order must match sectioned display order"
        );
        let focused = |app: &App| app.nexus_selected().map(|(m, _)| m.name.clone());
        assert_eq!(focused(&app).as_deref(), Some("Cyber Engine Tweaks"));
        app.nexus_move(1);
        assert_eq!(focused(&app).as_deref(), Some("Alpha Mine"));
        app.nexus_move(1);
        assert_eq!(focused(&app).as_deref(), Some("Zeta Other"));
        app.nexus_move(-1);
        assert_eq!(focused(&app).as_deref(), Some("Alpha Mine"));
    }


    #[test]
    fn popup_border_titles_are_centred_in_every_overlay() {
        let mut app = app_for_repo();
        for (w, h) in [(120u16, 40u16), (72, 24), (101, 31)] {
            // help
            app.overlay = Some(Overlay::Help { scroll: 0 });
            let raw = render_raw(&app, w, h);
            assert_popup_title_centred(&raw, "KEYS");

            // confirm
            app.overlay = None;
            app.confirm = Some(ConfirmAction::Admit {
                id: "dark_future".into(),
                name: "Dark Future".into(),
            });
            let raw = render_raw(&app, w, h);
            assert_popup_title_centred(&raw, "ADMIT dark_future");
            app.confirm = None;

            // console
            app.tab = Tab::Overview;
            app.job = Some(job_with_lines(
                "admit dark_future",
                vec!["✓ staged 1 file".into(), "done".into()],
            ));
            app.overlay = Some(Overlay::Console);
            let raw = render_raw(&app, w, h);
            assert_popup_title_centred(&raw, "admit dark_future");
            app.job = None;

            // report
            app.overlay = Some(Overlay::Report {
                title: "admit-dark_future.report.md".into(),
                lines: vec!["# Admit report".into(), "ok".into()],
                scroll: 0,
            });
            let raw = render_raw(&app, w, h);
            assert_popup_title_centred(&raw, "admit-dark_future.report.md");

            // versions (no cached files still renders the titled popup)
            app.overlay = Some(Overlay::Versions {
                mod_id: 6945,
                mod_name: "Equipment-EX".into(),
                selected: 0,
            });
            let raw = render_raw(&app, w, h);
            assert_popup_title_centred(&raw, "VERSIONS #6945 Equipment-EX");

            // categories
            app.overlay = Some(Overlay::Categories { selected: 0 });
            let raw = render_raw(&app, w, h);
            assert_popup_title_centred(&raw, "CATEGORY FILTER");
        }
    }

    #[test]
    fn popup_rect_is_content_sized_centred_and_bounded() {
        let area = Rect::new(0, 0, 120, 40);
        let big = popup_rect(area, u16::MAX, u16::MAX);
        assert_eq!((big.width, big.height), (POPUP_MAX_W, POPUP_MAX_H));
        assert_eq!(big.x, center_x(0, 120, POPUP_MAX_W));
        assert_eq!(big.y, center_y(0, 40, POPUP_MAX_H));

        let small = popup_rect(area, 1, 1);
        assert_eq!((small.width, small.height), (POPUP_MIN_W, POPUP_MIN_H));
        assert_eq!(small.x, center_x(0, 120, POPUP_MIN_W));

        let cw = popup_content_w(area, u16::MAX);
        assert_eq!(cw, POPUP_MAX_W - 2 - POPUP_PAD_X * 2);
        let rect = popup_rect(area, cw, 5);
        assert_eq!((rect.width, rect.height), (POPUP_MAX_W, 7));

        let narrow_area = Rect::new(0, 0, 72, 24);
        let narrow = popup_rect(narrow_area, u16::MAX, u16::MAX);
        assert!(narrow.width <= 68 && narrow.height <= 20);
        assert_eq!(narrow.width, popup_max_w(narrow_area));
        assert_eq!(narrow.height, popup_max_h(narrow_area));
        assert!(narrow.x >= 2 && narrow.y >= 2);
    }

    #[test]
    fn confirm_modals_are_content_sized_centred_and_wrap_long_copy() {
        let actions = vec![
            ConfirmAction::Admit {
                id: "long_id".into(),
                name: "An Extremely Long Mod Display Name That Must Wrap Cleanly".into(),
            },
            ConfirmAction::LaunchModded,
            ConfirmAction::LaunchVanilla,
            ConfirmAction::RefreshNexus,
            ConfirmAction::Preflight,
            ConfirmAction::Verify,
            ConfirmAction::PerfApply {
                id: "stage0-balanced".into(),
                label: "Stage 0 · balanced".into(),
            },
            ConfirmAction::PerfRollback,
        ];
        for action in actions {
            let title = action.title();
            for (w, h) in [(120u16, 40u16), (72, 24)] {
                let mut app = app_for_repo();
                app.tab = Tab::Hero;
                app.confirm = Some(action.clone());
                let raw = render_raw(&app, w, h);
                let (left, right, top, bottom) = assert_popup_box(&raw, &title, w, h);
                assert_popup_title_centred(&raw, &title);
                let width = right - left + 1;
                let height = bottom - top + 1;
                assert!(
                    width <= POPUP_MAX_W as usize && width <= w as usize - 4,
                    "{title} {w}x{h}: confirm popup too wide ({width})"
                );
                assert!(
                    height <= 12,
                    "{title} {w}x{h}: confirm popup should hug its copy, got height {height}"
                );
                let mut action_y = None;
                for y in (top + 1)..bottom {
                    let seg = content_seg(&raw[y], left, right);
                    if seg.trim().is_empty() {
                        continue;
                    }
                    assert_content_row_centred(
                        &raw,
                        left,
                        right,
                        y,
                        &format!("{title} {w}x{h} content row {y}"),
                    );
                    if seg.contains("[y] confirm") {
                        assert!(
                            seg.contains("[n] cancel"),
                            "{title} {w}x{h}: both confirm tokens share one row"
                        );
                        action_y = Some(y);
                    }
                }
                assert!(
                    action_y.is_some(),
                    "{title} {w}x{h}: centred [y]/[n] action row missing"
                );
                let hits = app.hits.borrow();
                for act in [
                    HitAction::Key('y'),
                    HitAction::Key('n'),
                    HitAction::Esc,
                ] {
                    assert!(
                        hits.iter().any(|hit| hit.action == act),
                        "{title} {w}x{h}: hit {act:?} missing"
                    );
                }
            }
        }
    }

    #[test]
    fn help_overlay_is_content_sized_and_aligns_its_key_column() {
        let mut app = app_for_repo();
        app.overlay = Some(Overlay::Help { scroll: 0 });
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let (left, right, top, bottom) = assert_popup_box(&raw, "KEYS", w, h);
            assert_popup_title_centred(&raw, "KEYS");
            assert!(right - left + 1 <= POPUP_MAX_W as usize);
            assert!(bottom - top + 1 <= popup_max_h(Rect::new(0, 0, w, h)) as usize);
            let cols: Vec<usize> = ["jump to OVERVIEW", "cycle sections", "toggle this help"]
                .iter()
                .map(|needle| {
                    let row = raw
                        .iter()
                        .find(|l| l.contains(needle))
                        .unwrap_or_else(|| panic!("{w}x{h}: {needle} missing"));
                    char_col(row, needle)
                })
                .collect();
            assert!(
                cols.windows(2).all(|p| p[0] == p[1]),
                "{w}x{h}: help description column ragged: {cols:?}"
            );
            let key_start = raw
                .iter()
                .find(|l| l.contains("[1-4]"))
                .map(|l| char_col(l, "[1-4]"))
                .expect("help [1-4] key");
            assert_eq!(
                cols[0],
                key_start + 14,
                "{w}x{h}: descriptions should share one key column"
            );
        }
        let full = render(&app, 120, 40).join("\n");
        assert!(full.contains("enter / esc"), "help tail should be visible at 120x40");
        assert!(full.contains("confirm modal: start / cancel"));
    }

    #[test]
    fn console_overlay_is_content_sized_and_wraps_long_output() {
        // short job: the popup hugs its output instead of the old 112x34 sheet
        let mut app = app_for_repo();
        app.tab = Tab::Overview;
        app.job = Some(job_with_lines(
            "nexus index refresh",
            vec![
                "▶ fetching 500 mods".into(),
                "✓ page 1 written".into(),
                "done".into(),
            ],
        ));
        app.overlay = Some(Overlay::Console);
        let raw = render_raw(&app, 120, 40);
        let (left, right, top, bottom) =
            assert_popup_box(&raw, "nexus index refresh", 120, 40);
        assert_popup_title_centred(&raw, "nexus index refresh");
        let width = right - left + 1;
        let height = bottom - top + 1;
        assert!(width <= 60, "console should be content-sized, got width {width}");
        assert_eq!(height, 3 + 2 + 2, "3 output rows + blank + footer + borders");
        let text = raw.join("\n");
        assert!(text.contains("fetching 500 mods"));
        assert!(
            text.contains("[↑ ↓ / PgUp PgDn] scroll"),
            "console scroll footer missing:\n{text}"
        );
        let footer_y = raw
            .iter()
            .position(|l| l.contains("[esc] close"))
            .expect("console footer row");
        assert_eq!(footer_y, bottom - 1);
        assert_content_row_centred(&raw, left, right, footer_y, "console footer");

        // long output: wraps inside the rect, ellipsizes long tokens, caps height
        let long_line = format!("{}{}", "engine tick ".repeat(20), "tail segment");
        let token = "x".repeat(160);
        let mut lines = vec![long_line, token.clone()];
        for i in 0..60 {
            lines.push(format!("line {i:02} output with details"));
        }
        app.job = Some(job_with_lines("nexus index refresh", lines));
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let (left, right, top, bottom) =
                assert_popup_box(&raw, "nexus index refresh", w, h);
            assert_popup_title_centred(&raw, "nexus index refresh");
            let width = right - left + 1;
            let height = bottom - top + 1;
            assert!(width <= POPUP_MAX_W as usize && width <= w as usize - 4);
            assert!(width <= popup_max_w(Rect::new(0, 0, w, h)) as usize);
            let out_rows = height - 4; // borders + blank + footer
            assert!(
                out_rows <= CONSOLE_MAX_ROWS,
                "{w}x{h}: console rows capped at {CONSOLE_MAX_ROWS}, got {out_rows}"
            );
            let footer_y = raw
                .iter()
                .position(|l| l.contains("[esc] close"))
                .unwrap_or_else(|| panic!("{w}x{h}: console footer missing"));
            assert_eq!(footer_y, bottom - 1);
            assert_content_row_centred(&raw, left, right, footer_y, "console long footer");
            let content: Vec<String> = ((top + 1)..(bottom - 1))
                .map(|y| content_seg(&raw[y], left, right))
                .collect();
            assert!(
                content.iter().filter(|s| s.contains("engine tick")).count() > 0,
                "{w}x{h}: long line should be visible"
            );
            assert!(
                !content.iter().any(|s| s.contains(&token)),
                "{w}x{h}: 160-char token must be wrapped/ellipsized, not overrun"
            );
            let engine_rows = content
                .iter()
                .filter(|s| s.contains("engine tick"))
                .count();
            assert!(
                engine_rows >= 2,
                "{w}x{h}: long line should wrap across rows, got {engine_rows}"
            );
        }
    }

    #[test]
    fn report_overlay_is_content_sized_and_wraps_long_lines() {
        let mut app = app_for_repo();
        app.overlay = Some(Overlay::Report {
            title: "admit-dark_future.report.md".into(),
            lines: vec![
                "# Admit report".into(),
                "This is a very long single report line that should wrap cleanly across multiple rows instead of spilling across the popup border or past the intended width".into(),
                "```".into(),
                "ok".into(),
            ],
            scroll: 0,
        });
        let raw = render_raw(&app, 120, 40);
        let (left, right, top, bottom) =
            assert_popup_box(&raw, "admit-dark_future.report.md", 120, 40);
        assert_popup_title_centred(&raw, "admit-dark_future.report.md");
        let height = bottom - top + 1;
        assert!(height > 6, "long wrapped report grows past the short height");
        assert!(height <= REPORT_MAX_ROWS + 4);
        let footer_y = raw
            .iter()
            .position(|l| l.contains("[esc] close"))
            .expect("report footer row");
        assert_eq!(footer_y, bottom - 1);
        assert_content_row_centred(&raw, left, right, footer_y, "report footer");

        // short report: height hugs two rows + blank + footer
        app.overlay = Some(Overlay::Report {
            title: "admit-short.report.md".into(),
            lines: vec!["one".into(), "two".into()],
            scroll: 0,
        });
        let raw = render_raw(&app, 120, 40);
        let (_, _, top, bottom) = assert_popup_box(&raw, "admit-short.report.md", 120, 40);
        assert_popup_title_centred(&raw, "admit-short.report.md");
        assert_eq!(bottom - top + 1, 2 + 2 + 2);

        // many lines: height caps and stays inside the screen at both widths
        app.overlay = Some(Overlay::Report {
            title: "admit-big.report.md".into(),
            lines: (0..80)
                .map(|i| format!("line {i:02} of an unusually long report {}", "detail ".repeat(8)))
                .collect(),
            scroll: 0,
        });
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let (_, _, top, bottom) = assert_popup_box(&raw, "admit-big.report.md", w, h);
            assert_popup_title_centred(&raw, "admit-big.report.md");
            let height = bottom - top + 1;
            assert!(
                height <= REPORT_MAX_ROWS + 4,
                "{w}x{h}: report height {height} exceeds cap"
            );
            assert!(height <= popup_max_h(Rect::new(0, 0, w, h)) as usize);
        }
    }

    #[test]
    fn versions_overlay_popup_is_content_sized_and_aligned() {
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            Some(fixture_files(6945)),
        );
        app.overlay = Some(Overlay::Versions {
            mod_id: 6945,
            mod_name: "Equipment-EX".into(),
            selected: 1,
        });
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let (left, right, top, bottom) = assert_popup_box(&raw, "VERSIONS #6945", w, h);
            assert_popup_title_centred(&raw, "VERSIONS #6945");
            assert_eq!(bottom - top + 1, 3 + 2 + 2);
            let find_row = |version: &str| {
                raw.iter()
                    .find(|l| l.contains(version) && l.contains(" MB"))
                    .unwrap_or_else(|| panic!("{w}x{h}: {version} row missing"))
            };
            let cols: Vec<usize> = ["1.3.3", "1.3.1", "1.2.9"]
                .iter()
                .map(|v| char_col(find_row(v), v))
                .collect();
            assert!(
                cols.windows(2).all(|p| p[0] == p[1]),
                "{w}x{h}: version column ragged: {cols:?}"
            );
            let selected_row = find_row("1.3.1");
            assert_eq!(
                char_col(selected_row, "▌") + 2,
                cols[0],
                "{w}x{h}: selected marker sits in the gutter before the version column"
            );
            let footer_y = raw
                .iter()
                .position(|l| l.contains("select") && l.contains("close") && l.contains("2/3"))
                .unwrap_or_else(|| panic!("{w}x{h}: versions footer missing"));
            assert_eq!(footer_y, bottom - 1);
            assert_content_row_centred(&raw, left, right, footer_y, "versions footer");
        }
    }

    #[test]
    fn categories_overlay_popup_is_content_sized_and_aligned() {
        let mut app = app_with_fixture(
            fixture_mod(6945, "Equipment-EX", "1.3.3", "Outfit manager."),
            vec![],
            None,
        );
        app.overlay = Some(Overlay::Categories { selected: 1 });
        for (w, h) in [(120u16, 40u16), (72, 24)] {
            let raw = render_raw(&app, w, h);
            let (left, right, top, bottom) = assert_popup_box(&raw, "CATEGORY FILTER", w, h);
            assert_popup_title_centred(&raw, "CATEGORY FILTER");
            assert_eq!(bottom - top + 1, 2 + 2 + 2);
            let all_row = raw
                .iter()
                .find(|l| l.contains("all categories · 1"))
                .expect("all categories row");
            let cat_row = raw
                .iter()
                .find(|l| l.contains("Apparel · 1"))
                .expect("category row");
            let all_col = char_col(all_row, "all categories");
            let cat_col = char_col(cat_row, "Apparel");
            assert_eq!(all_col, cat_col, "{w}x{h}: category rows share one text column");
            assert_eq!(
                char_col(cat_row, "▌") + 2,
                cat_col,
                "{w}x{h}: selected marker sits in the gutter before the category name"
            );
            let footer_y = raw
                .iter()
                .position(|l| l.contains("choose") && l.contains("close") && l.contains("2/2"))
                .unwrap_or_else(|| panic!("{w}x{h}: categories footer missing"));
            assert_eq!(footer_y, bottom - 1);
            assert_content_row_centred(&raw, left, right, footer_y, "categories footer");
        }
    }

}
