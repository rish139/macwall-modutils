use ratatui::style::{Color, Modifier, Style};

// MACWALL-TUI palette — neutral terminal foregrounds with a single CP2077 yellow accent.
// No background colours: panels sit on the terminal default background and are
// separated by thin borders, not filled boxes.
pub const BORDER: Color = Color::Rgb(70, 74, 84);
pub const BORDER_HI: Color = Color::Rgb(160, 164, 174);
pub const FAINT: Color = Color::Rgb(98, 102, 112);
pub const DIM: Color = Color::Rgb(150, 154, 164);
pub const TEXT: Color = Color::Rgb(230, 232, 238);

// The one accent, reserved for the wordmark, active tab, selected-row marker
// and key letters in the footer.
pub const YELLOW: Color = Color::Rgb(252, 238, 10);

// Status colours desaturated ~30% toward grey so they stay quiet on the
// default background and only ever appear as foreground text.
pub const CYAN: Color = Color::Rgb(81, 226, 234);
pub const MAGENTA: Color = Color::Rgb(214, 68, 131);
pub const RED: Color = Color::Rgb(218, 94, 94);
pub const GREEN: Color = Color::Rgb(133, 238, 159);
pub const AMBER: Color = Color::Rgb(235, 186, 91);
pub const VIOLET: Color = Color::Rgb(174, 144, 227);

pub fn fg(c: Color) -> Style {
    Style::default().fg(c)
}

pub fn bold(c: Color) -> Style {
    Style::default().fg(c).add_modifier(Modifier::BOLD)
}

pub fn rgb(c: Color) -> (u8, u8, u8) {
    match c {
        Color::Rgb(r, g, b) => (r, g, b),
        // The 24-bit dump hook cannot express the terminal default; black is
        // the closest dark-background approximation.
        Color::Reset => (0, 0, 0),
        _ => (255, 255, 255),
    }
}
