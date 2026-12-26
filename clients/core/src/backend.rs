//! The OS seams. Each client implements these for its platform; `fakes`
//! implements them for tests on any OS.

use crate::plan::PlannedEvent;
use crate::privacy::{AxNode, CapturePlan, ProcessProbe, TargetBinding, WindowInfo};
use crate::protocol::{AxElement, DisplayInfo, Mode};

/// One encoded frame.
#[derive(Debug, Clone)]
pub struct Frame {
    pub jpeg: Vec<u8>,
    pub width: u32,
    pub height: u32,
    /// The process the pixels came from: Some(binding) for a Private-mode
    /// frame built only from that process's windows, None for full screen.
    pub owner: Option<TargetBinding>,
}

pub trait Capture {
    /// Re-read the display layout before bounds are used for a frame
    /// (#748). Default: no-op for backends that already read live
    /// coordinates (X11) or cannot change (portal snapshots). The session
    /// calls this at the top of every capture cycle.
    fn refresh(&mut self) {}
    fn displays(&self) -> Vec<DisplayInfo>;
    /// `[x, y, w, h]` of a display in global points.
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]>;
    /// Top-level windows with their owning process (for Private mode).
    fn windows(&self) -> Vec<WindowInfo>;
    /// On-screen windows of password managers (`privacy::is_password_manager`),
    /// `[x, y, w, h]` in global points: `grab` blacks them out when the plan
    /// lists them. Default: none, for a backend that cannot list windows
    /// (the Wayland portal hands over finished frames).
    fn password_manager_windows(&self) -> Vec<[f64; 4]> {
        Vec::new()
    }
    /// Private mode: password manager windows when only `target_pid`'s own
    /// windows can cover its vaults. Default: same as `password_manager_windows`.
    fn password_manager_windows_for(&self, _target_pid: Option<u32>) -> Vec<[f64; 4]> {
        self.password_manager_windows()
    }
    /// Capture what `plan` allows: its region, masked to `plan.keep` when set,
    /// with `plan.hide` blacked out (`privacy::black_out`) before encoding.
    /// Windows: Windows.Graphics.Capture (per window in Private mode).
    /// Linux: X11 per-window capture, or the ScreenCast portal on Wayland.
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String>;
}

#[derive(Debug, Clone, PartialEq)]
pub enum AxAction {
    Press,
    Focus,
    Insert(String),
}

pub trait Accessibility {
    /// The bound target's accessibility tree, rects in pixels of the frame
    /// that shows `region` at `frame` size. Reads only that process.
    /// Windows: UI Automation. Linux: AT-SPI.
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String>;
    /// The app in front, for whole-screen Drive: read only to tell whether
    /// typing would land in a password field, never sent. None (the default):
    /// unknown, which counts as a password field.
    fn front(&self) -> Option<TargetBinding> {
        None
    }
    /// The title of the window in front, sent to the planner in whole-screen
    /// Drive: browser tabs look alike in a screenshot. None (the default): unknown.
    fn front_title(&self) -> Option<String> {
        None
    }
    /// Whole-screen Drive: the tabs of the browser in front, left to right:
    /// title, `[x, y, w, h]` in global points, and whether it is the one shown.
    /// Nothing (the default): no browser in front, or unknown.
    fn tabs(&mut self) -> Vec<(String, [f64; 4], bool)> {
        Vec::new()
    }
    /// Whole-screen Drive: what a click at `at` (global points) or, with
    /// None, a key lands on in whatever app is there: the app's name, then the
    /// element and the control around it, by role and name only. For the
    /// brain's safety gate on this computer. Nothing (the default): unknown.
    fn landing(&mut self, _at: Option<(f64, f64)>) -> (Option<String>, Vec<AxElement>) {
        (None, Vec::new())
    }
    /// Act on an element without the pointer (invoke, focus, set value).
    /// Returns the `observed.via` value: ax-press, ax-focus, ax-insert, ax-value.
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String>;
}

pub trait Input {
    /// `input_backend` in session.create.
    fn name(&self) -> &'static str;
    /// Post events. Background mode delivers to `target` only (no pointer
    /// takeover); drive mode posts system input. Returns `observed.via`.
    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String>;
    /// Drive: the text document that has the keyboard, by a number that stays
    /// the same while it is open, and whether it has text in it. None (the
    /// default): not a document this backend can tell.
    fn document(&self) -> Option<(isize, bool)> {
        None
    }
    /// Keys and buttons the agent holds down now (`plan::Held::names`). A
    /// backend that posts system input tracks them, leaves them out of its
    /// "user holds a modifier" check, and lets go of them in `release_all`.
    fn held(&self) -> Vec<String> {
        Vec::new()
    }
    /// Let go of everything the agent holds; returns what was released. The
    /// session calls it on Esc twice, user takeover, a failed post, `release
    /// all` and exit. A backend whose post fails part way through also
    /// releases before returning the error.
    fn release_all(&mut self) -> Result<Vec<String>, String> {
        Ok(Vec::new())
    }
    /// Let go as a stop does (Esc twice, takeover, a failed post, exit): a
    /// held mouse button first goes back to where it went down
    /// (`Held::let_go_events`), so the control it was dragged onto does not
    /// fire. Backends that hold a button override it.
    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_all()
    }
}

/// What `open "name"` means on this machine.
#[derive(Debug, Clone, PartialEq)]
pub enum OpenTarget {
    /// `id` is what the launcher starts (None: it only runs already). `exe` is
    /// the program its windows belong to, when known.
    App {
        id: Option<String>,
        exe: Option<String>,
    },
    Folder {
        path: String,
    },
    /// A web page, in the user's browser.
    Link {
        url: String,
    },
}

pub trait Launcher {
    /// Looks the name up and opens nothing. Errors: open_not_found,
    /// open_timeout, or why the name is not clear.
    fn resolve(&self, name: &str) -> Result<OpenTarget, String>;
    /// Names of the apps `open` can start here, for the planner to choose from.
    fn apps(&self) -> Vec<String> {
        Vec::new()
    }
    /// Open it, or bring it forward when it already runs.
    fn open(&mut self, target: &OpenTarget) -> Result<(), String>;
    /// Private mode: whether `name` means the app this very process runs.
    fn is_named(&self, target: TargetBinding, name: &str) -> bool;
    /// Private mode: bring this very process forward. Never starts another.
    fn bring_forward(&mut self, target: TargetBinding) -> Result<(), String>;
}

/// Every OS seam a client needs, boxed so the session is OS-neutral.
pub struct Backends {
    pub capture: Box<dyn Capture>,
    pub ax: Box<dyn Accessibility>,
    pub input: Box<dyn Input>,
    pub probe: Box<dyn ProcessProbe>,
    /// None: this client cannot open apps or folders yet.
    pub launcher: Option<Box<dyn Launcher>>,
}
