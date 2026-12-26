//! `open "name"`, pure: a folder, or an app from the Start menu's app list.
//! The real backend (`win/open.rs`) reads the list, the folders and the
//! windows, and opens what these rules pick.
//!
//! - Names match exactly (case aside), never by guess. When two different
//!   apps fit, nothing opens.
//! - Only programs, run as their Start shortcut says. The list also holds web
//!   links, manuals, folders and uninstallers; those are left out.
//! - A path opens only when it is an existing folder on a drive, never a file,
//!   and never `\\server\share`: just looking at one would send the user's
//!   credentials to that server.
//! - A web page opens in the user's browser: http and https only.
//! - Of the consoles only PowerShell, the Command Prompt and Windows Terminal
//!   open ([`console`]), plain and in a window of their own: one that is there
//!   already may be running something of the user's. What is typed in them
//!   passes the brain's console rules, which ask before a change.
//! - Other shells, script hosts, prompts whose shortcut runs a script, the Run
//!   box and the registry editor never open, nor does Freefall ([`blocked`]).
//! - An app that is already running is brought forward, not started twice.
//!
//! Only drive mode on the full screen opens anything. A Private session has
//! its app running already, so there `open` can only bring that one forward.

use freefall_client_core::backend::OpenTarget;

use crate::winlist::exe_matches;

pub const NOT_FOUND: &str = "open_not_found";
/// The name is a console or the like. Nothing was opened.
pub const BLOCKED: &str = "open_blocked";
const AMBIGUOUS: &str = "open_ambiguous: more than one app has that name";
const EXPLORER: &str = "Microsoft.Windows.Explorer";

/// An entry of the Start menu's app list (`shell:AppsFolder`).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Entry {
    /// As shown in Start, in the user's language.
    pub name: String,
    /// AppUserModelID: starts the app through `shell:AppsFolder\<id>`.
    pub id: String,
    /// What the shortcut points at; None for Store apps.
    pub target: Option<String>,
    /// The shortcut passes arguments (`cmd.exe /k vcvars64.bat`, but Chrome's too).
    pub args: bool,
}

fn file_name(path: &str) -> &str {
    path.rsplit(['\\', '/']).next().unwrap_or(path)
}

/// Programs that run what is typed into them, or change how Windows works.
const SHELLS: [&str; 42] = [
    "cmd",
    "cmd-here",
    "powershell",
    "powershell_ise",
    "pwsh",
    "wt",
    "windowsterminal",
    "conhost",
    "openconsole",
    "wsl",
    "wslhost",
    "bash",
    "sh",
    "zsh",
    "fish",
    "nu",
    "git-bash",
    "git-cmd",
    "mintty",
    "msys2",
    "alacritty",
    "wezterm",
    "wezterm-gui",
    "kitty",
    "hyper",
    "tabby",
    "conemu",
    "conemu64",
    "cmder",
    "mobaxterm",
    "warp",
    "python",
    "pythonw",
    "py",
    "pyw",
    "node",
    "wscript",
    "cscript",
    "mshta",
    "rundll32",
    "regedit",
    "regedt32",
];

/// The consoles `open` may start, by program.
pub fn console(path: &str) -> bool {
    let file = file_name(path).to_lowercase();
    let stem = file.strip_suffix(".exe").unwrap_or(&file);
    ["cmd", "powershell", "pwsh", "windowsterminal"].contains(&stem)
}

/// The same by AppUserModelID, for the ones from the Store.
pub fn console_id(id: &str) -> bool {
    let id = id.to_lowercase();
    ["microsoft.windowsterminal_", "microsoft.powershell_"]
        .iter()
        .any(|p| id.starts_with(p))
}

/// Whether what `resolve` picked is a console, which always gets a new window.
pub fn opens_console(target: &OpenTarget) -> bool {
    matches!(target, OpenTarget::App { id, exe }
        if exe.as_deref().is_some_and(console) || id.as_deref().is_some_and(console_id))
}

/// Whether `open` must leave the program at `path` alone.
pub fn blocked(path: &str) -> bool {
    let file = file_name(path).to_lowercase();
    let stem = file.strip_suffix(".exe").unwrap_or(&file);
    // Linux distributions: ubuntu2404.exe, debian.exe, kali.exe.
    let distro = ["ubuntu", "debian", "kali", "opensuse", "fedora"]
        .iter()
        .any(|d| stem.starts_with(d));
    SHELLS.contains(&stem) || distro || stem.starts_with("freefall")
}

/// The same for an entry without a program file: Store apps and shell items.
fn blocked_id(id: &str) -> bool {
    let id = id.to_lowercase();
    [
        "windowsterminal",
        "microsoft.powershell",
        "canonicalgrouplimited",
        "thedebianproject",
        "kalilinux",
        "opensuse",
        "fedora",
        "windowssubsystemforlinux",
        "pythonsoftwarefoundation",
        "windows.shell.rundialog",
    ]
    .iter()
    .any(|p| id.contains(p))
}

/// Whether an Explorer window with this title shows the folder: Windows puts
/// its name first ("Downloads - File Explorer"), or its path if so set.
pub fn shows_folder(title: &str, shown: &str, path: &str) -> bool {
    let title = title.to_lowercase();
    [shown, path].iter().any(|name| {
        let name = name.to_lowercase();
        !name.is_empty()
            && title
                .strip_prefix(&name)
                .is_some_and(|rest| rest.is_empty() || rest.starts_with([' ', ':']))
    })
}

impl Entry {
    fn console(&self) -> bool {
        !self.args && self.target.as_deref().map_or(console_id(&self.id), console)
    }
    fn blocked(&self) -> bool {
        !self.console() && self.by_name()
    }
    fn by_name(&self) -> bool {
        self.target.as_deref().is_some_and(blocked) || blocked_id(&self.id)
    }
    /// The program it runs, for a shortcut to one.
    fn exe(&self) -> Option<&str> {
        self.target
            .as_deref()
            .filter(|t| !t.contains("://") && t.to_ascii_lowercase().ends_with(".exe"))
    }
    fn is_app(&self) -> bool {
        match (self.target.as_deref(), self.exe()) {
            (_, Some(exe)) => {
                let (exe, name) = (file_name(exe).to_ascii_lowercase(), self.name.to_lowercase());
                let removes = ["unins", "unwise", "unvise", "msiexec."]
                    .iter()
                    .any(|p| exe.starts_with(p));
                !removes && !name.starts_with("uninstall") && !name.starts_with("remove ")
            }
            (Some(t), None) => t.starts_with("::{"), // File Explorer, Control Panel
            (None, None) => self.id.contains('!'),   // Store apps: Package_hash!App
        }
    }
    /// `low` is in lower case.
    fn is_named(&self, low: &str) -> bool {
        self.name.to_lowercase() == low || (self.id == EXPLORER && matches!(low, "explorer" | "file explorer"))
    }
    fn runs(&self, path: &str) -> bool {
        self.exe().is_some_and(|e| e.eq_ignore_ascii_case(path))
    }
    fn open_target(&self, all: &[Entry]) -> OpenTarget {
        // A program that several entries run (cmd.exe, Explorer) is only their
        // host: its windows may belong to another one.
        let host = |exe: &str| exe_matches(exe, "explorer") || all.iter().any(|e| e.id != self.id && e.runs(exe));
        let exe = self.exe().filter(|exe| !(self.args && host(exe)));
        OpenTarget::App {
            id: Some(self.id.clone()),
            exe: exe.map(String::from),
        }
    }
}

/// Folders by the names people say.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Known {
    Home,
    Desktop,
    Documents,
    Downloads,
    Pictures,
    Music,
    Videos,
}

fn known(name: &str) -> Option<Known> {
    Some(match name {
        "home" | "home folder" => Known::Home,
        "desktop" => Known::Desktop,
        "documents" => Known::Documents,
        "downloads" => Known::Downloads,
        "pictures" => Known::Pictures,
        "music" => Known::Music,
        "videos" | "movies" => Known::Videos,
        _ => return None,
    })
}

/// What the rules need from Windows.
pub trait System {
    fn known_folder(&self, folder: Known) -> Option<String>;
    /// An existing folder, not a file.
    fn is_folder(&self, path: &str) -> bool;
    fn entries(&self) -> Vec<Entry>;
    /// Image paths of the apps that have a window.
    fn running(&self) -> Vec<String>;
}

/// `C:\x`: a place on a drive, without a stream name (`C:\x:y`) or a quote,
/// which would end the argument Explorer gets.
fn on_drive(path: &str) -> bool {
    matches!(path.as_bytes(), [d, b':', b'\\', rest @ ..] if d.is_ascii_alphabetic() && !rest.iter().any(|c| matches!(c, b':' | b'"')))
}

/// An http or https address, whole and plain: it goes to the shell as is.
fn is_link(low: &str) -> bool {
    let rest = low.strip_prefix("https://").or_else(|| low.strip_prefix("http://"));
    let plain = |c: char| !c.is_whitespace() && !c.is_control() && !matches!(c, '"' | '\\' | '<' | '>');
    rest.is_some_and(|r| r.starts_with(|c: char| c.is_alphanumeric()) && r.chars().all(plain))
}

pub fn resolve(name: &str, sys: &dyn System) -> Result<OpenTarget, String> {
    let name = name.trim();
    let low = name.to_lowercase();
    if is_link(&low) {
        return Ok(OpenTarget::Link { url: name.into() });
    }
    let folder = |path: String| {
        let path = path.replace('/', "\\");
        if on_drive(&path) && sys.is_folder(&path) {
            Ok(OpenTarget::Folder { path })
        } else {
            Err(NOT_FOUND.into())
        }
    };
    let known_folder = |k| sys.known_folder(k).ok_or(NOT_FOUND);
    if let Some(k) = known(&low) {
        return folder(known_folder(k)?);
    }
    if name == "~" || name.starts_with("~/") || name.starts_with("~\\") {
        return folder(format!("{}{}", known_folder(Known::Home)?, &name[1..]));
    }
    if name.is_empty() || name.contains(['\\', '/']) {
        return folder(name.into());
    }
    let mut entries = sys.entries();
    entries.retain(Entry::is_app);
    let start = |found: Vec<&Entry>| {
        if found.iter().any(|e| e.blocked()) {
            return Err(BLOCKED.to_string());
        }
        only(found.iter().map(|e| e.open_target(&entries)).collect())
    };
    let shown: Vec<_> = entries.iter().filter(|e| e.is_named(&low)).collect();
    if !shown.is_empty() {
        return start(shown);
    }
    // The program's own name: `chrome` is Google Chrome, and `notepad` works
    // where Start shows it in another language. Plain shortcuts first: `cmd`
    // is not one of the many prompts that run in it.
    for args in [false, true] {
        let runs = |e: &&Entry| e.args == args && e.exe().is_some_and(|t| exe_matches(t, name));
        let mut programs: Vec<_> = entries.iter().filter(runs).collect();
        // Windows lists its 32-bit PowerShell too.
        let old = |e: &&Entry| e.console() && e.exe().is_some_and(|t| t.to_lowercase().contains(r"\syswow64\"));
        if programs.iter().any(|e| !old(e)) {
            programs.retain(|e| !old(e));
        }
        if !programs.is_empty() {
            return start(programs);
        }
    }
    // `powershell` where Start lists it under another name, or not at all.
    if blocked(name) {
        return Err(BLOCKED.into());
    }
    // Explorer always runs: its frontmost window may be the desktop.
    let running = sys
        .running()
        .into_iter()
        .filter(|p| exe_matches(p, name) && !exe_matches(p, "explorer"));
    only(running.map(|p| OpenTarget::App { id: None, exe: Some(p) }).collect())
}

/// As many names, and as long, as session.create takes.
const APPS: usize = 800;
const APP_NAME: usize = 80;

/// The apps `open` starts by the name Start shows, each once, sorted.
pub fn apps(sys: &dyn System) -> Vec<String> {
    let mut entries = sys.entries();
    entries.retain(|e| e.is_app() && !e.blocked() && !e.name.trim().is_empty());
    let mut names: Vec<_> = entries.into_iter().map(|e| e.name.trim().to_string()).collect();
    names.retain(|n| n.chars().count() <= APP_NAME);
    names.sort_by_key(|n| n.to_lowercase());
    names.dedup_by_key(|n| n.to_lowercase());
    names.truncate(APPS);
    names
}

/// The one target all candidates agree on. Two shortcuts to the same program
/// agree; two programs do not.
fn only(mut found: Vec<OpenTarget>) -> Result<OpenTarget, String> {
    let same = |a: &OpenTarget, b: &OpenTarget| match (a, b) {
        (OpenTarget::App { exe: Some(a), .. }, OpenTarget::App { exe: Some(b), .. }) => a.eq_ignore_ascii_case(b),
        _ => a == b,
    };
    let first = found.pop().ok_or(NOT_FOUND)?;
    if found.iter().all(|t| same(t, &first)) {
        Ok(first)
    } else {
        Err(AMBIGUOUS.into())
    }
}

/// Whether `name` means the program at `path`, as its file or as Start shows it.
pub fn names(path: &str, name: &str, sys: &dyn System) -> bool {
    let low = name.trim().to_lowercase();
    exe_matches(path, name)
        || sys
            .entries()
            .iter()
            .any(|e| e.is_app() && e.is_named(&low) && e.runs(path))
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Fake(Vec<Entry>);

    impl System for Fake {
        fn known_folder(&self, folder: Known) -> Option<String> {
            Some(match folder {
                Known::Home => r"C:\Users\me".into(),
                Known::Documents => r"\\server\home\Documents".into(), // redirected to a share
                f => format!(r"C:\Users\me\{f:?}"),
            })
        }
        fn is_folder(&self, path: &str) -> bool {
            assert!(!path.starts_with(r"\\"), "a share must not even be looked at: {path}");
            assert!(!path[2..].contains([':', '"']), "not a plain path on a drive: {path}");
            [r"C:\Users\me", r"C:\Users\me\Downloads", r"C:\Users\me\src", r"C:\"].contains(&path)
        }
        fn entries(&self) -> Vec<Entry> {
            self.0.clone()
        }
        fn running(&self) -> Vec<String> {
            [
                r"D:\tools\portable.exe",
                r"C:\Windows\explorer.exe",
                r"C:\a\twin.exe",
                r"C:\b\twin.exe",
            ]
            .map(String::from)
            .into()
        }
    }

    #[test]
    fn a_web_page_is_a_whole_http_address_and_nothing_else() {
        let link = |url: &str| Ok(OpenTarget::Link { url: url.into() });
        for url in [
            "https://clarin.com",
            "http://a.example/x?q=1%202#z",
            "HTTPS://Clarin.com/",
        ] {
            assert_eq!(resolve(url, &start()), link(url));
        }
        for other in [
            "https://",
            "https:///x",
            "https://a b.example",
            "https://a.example/\"x",
            "https://a.example\\x",
            "file:///C:/Windows/system32/cmd.exe",
            "ms-settings:privacy",
            "javascript:alert(1)",
            "mailto:a@b.example",
            "clarin.com",
        ] {
            assert_eq!(resolve(other, &start()), Err(NOT_FOUND.into()), "{other}");
        }
    }

    fn start() -> Fake {
        let e = |name: &str, id: &str, target: &str, args| Entry {
            name: name.into(),
            id: id.into(),
            target: (!target.is_empty()).then(|| target.into()),
            args,
        };
        Fake(vec![
            e("Блокнот", "Np", r"C:\Windows\system32\notepad.exe", false),
            e("Google Chrome", "Chrome", CHROME, true), // --source-shortcut-location=start-menu
            e("Editor", "Ed", r"C:\a\editor.exe", false),
            e("Editor", "Ed2", r"c:\A\EDITOR.EXE", false),
            e("SDK Folder", "Sdk", r"C:\Windows\explorer.exe", true),
            e("Calculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App", "", false),
            e(
                "File Explorer",
                EXPLORER,
                "::{52205FD8-5DFB-447D-801A-D0B52F2E83E1}",
                false,
            ),
            e("Command Prompt", "Cmd", r"C:\Windows\system32\cmd.exe", false),
            e("Windows PowerShell", "Ps", PS, false),
            e(
                "Windows PowerShell (x86)",
                "Ps86",
                r"C:\Windows\syswow64\WindowsPowerShell\v1.0\powershell.exe",
                false,
            ),
            e("Dev PowerShell", "Dev", PS, true),
            e("VS Prompt", "Vs", r"C:\Windows\system32\cmd.exe", true),
            e("Terminal", "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App", "", false),
            e(
                "Run",
                "Microsoft.Windows.Shell.RunDialog",
                "::{2559a1f3-21d7-11d4-bdaf-00c04f60b9f0}",
                false,
            ),
            e("Registry Editor", "Reg", r"C:\Windows\regedit.exe", false),
            e("Updates", "U1", r"C:\a\update.exe", false),
            e("Updates", "U2", r"C:\b\update.exe", false),
            e(
                "Website",
                "http://example.com/setup.exe",
                "http://example.com/setup.exe",
                false,
            ),
            e("Manual", "M", r"C:\a\manual.pdf", false),
            e("Game", "G", "steam://rungameid/440", false),
            e("Uninstall Suite", "Un", r"C:\a\suite.exe", false),
            e("Cleaner", "Cl", r"C:\b\unins000.exe", false),
            e("Suite Setup", "Rm", r"C:\Windows\System32\msiexec.exe", true),
            e("Remove Plugins", "Rp", r"C:\Windows\setup.exe", true),
        ])
    }

    const PS: &str = r"C:\Windows\system32\WindowsPowerShell\v1.0\powershell.exe";
    const CHROME: &str = r"C:\Program Files\Google\Chrome\Application\chrome.exe";

    fn app(name: &str) -> (String, Option<String>) {
        match resolve(name, &start()) {
            Ok(OpenTarget::App { id, exe }) => (id.unwrap_or_default(), exe),
            t => panic!("{name}: {t:?}"),
        }
    }

    #[test]
    fn finds_apps_by_shown_name_then_by_program() {
        assert_eq!(
            app("calculator"),
            ("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App".into(), None)
        );
        assert_eq!(app("блокнот").0, "Np");
        assert_eq!(app("Notepad").0, "Np");
        for name in ["Google Chrome", "chrome", "chrome.exe"] {
            assert_eq!(
                app(name),
                ("Chrome".into(), Some(CHROME.into())),
                "its windows are known, arguments or not"
            );
        }
        app("Editor"); // two shortcuts, one program
        assert_eq!(app("SDK Folder"), ("Sdk".into(), None), "nor is the desktop");
        assert_eq!(app("explorer").0, EXPLORER);
        assert_eq!(app("portable"), (String::new(), Some(r"D:\tools\portable.exe".into())));
    }

    #[test]
    fn opens_nothing_when_unsure_or_not_a_program() {
        for name in [
            "",
            "chrom",
            "Website",
            "Manual",
            "Game",
            "Uninstall Suite",
            "Cleaner",
            "unins000",
            "Suite Setup",
            "msiexec",
            "Remove Plugins",
        ] {
            assert_eq!(resolve(name, &start()), Err(NOT_FOUND.into()), "{name}");
        }
        for name in ["Updates", "twin"] {
            assert!(resolve(name, &start()).unwrap_err().contains("more than one"), "{name}");
        }
    }

    #[test]
    fn the_apps_it_names_are_the_ones_it_opens() {
        let names = apps(&start());
        for name in ["Google Chrome", "Calculator", "Блокнот", "Windows PowerShell"] {
            assert!(names.iter().any(|n| n == name), "{name}: {names:?}");
        }
        for name in [
            "VS Prompt",
            "Registry Editor",
            "Run",
            "Website",
            "Manual",
            "Uninstall Suite",
            "Cleaner",
        ] {
            assert!(!names.iter().any(|n| n == name), "{name}: {names:?}");
        }
        assert_eq!(names.iter().filter(|n| *n == "Editor").count(), 1);
    }

    #[test]
    fn a_plain_console_opens_in_its_own_window() {
        for (name, id) in [
            ("Command Prompt", "Cmd"),
            ("CMD.EXE", "Cmd"),
            ("Windows PowerShell", "Ps"),
            ("powershell", "Ps"),
            ("Terminal", "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"),
        ] {
            assert_eq!(app(name).0, id, "{name}");
            assert!(opens_console(&resolve(name, &start()).unwrap()), "{name}");
        }
        for name in ["chrome", "calculator", "Downloads", "https://clarin.com"] {
            assert!(!opens_console(&resolve(name, &start()).unwrap()), "{name}");
        }
    }

    #[test]
    fn scripts_other_shells_and_the_registry_editor_never_open() {
        for name in [
            "Dev PowerShell",
            "VS Prompt",
            "Run",
            "Registry Editor",
            "powershell_ise",
            "pwsh.exe",
            "python",
            "wsl",
            "ubuntu2404",
            "freefall-windows",
        ] {
            assert_eq!(resolve(name, &start()), Err(BLOCKED.into()), "{name}");
        }
        for path in [r"C:\a\notepad.exe", r"C:\a\WINWORD.EXE", r"C:\a\shotcut.exe"] {
            assert!(!blocked(path), "{path}");
        }
    }

    #[test]
    fn a_folder_window_is_known_by_its_title() {
        let shows = |title: &str| shows_folder(title, "Descargas", r"C:\Users\me\Downloads");
        assert!(shows("Descargas: Explorador de archivos") || shows("Descargas - Explorador de archivos"));
        assert!(shows("Descargas") && shows("Descargas y 1 pestaña más") && shows(r"c:\users\me\downloads"));
        assert!(!shows("Documentos - Explorador de archivos") && !shows("Mis Descargas"));
        assert!(!shows_folder("srcold - File Explorer", "src", r"C:\src"));
        assert!(!shows_folder("Anything", "", ""));
    }

    #[test]
    fn explorer_is_an_app_only_when_start_lists_it() {
        // It always runs: its frontmost window may be the desktop.
        assert_eq!(resolve("explorer", &Fake(vec![])), Err(NOT_FOUND.into()));
    }

    #[test]
    fn a_private_target_answers_to_its_own_names_only() {
        for name in ["chrome", "Chrome.exe", "google chrome"] {
            assert!(names(CHROME, name, &start()), "{name}");
        }
        for name in ["", "Blocnot", "Notepad", "Calculator"] {
            assert!(!names(CHROME, name, &start()), "{name}");
        }
        assert!(
            !names(r"D:\other\chrome2.exe", "Google Chrome", &start()),
            "another program that Start does not list"
        );
    }

    #[test]
    fn opens_existing_folders_on_a_drive_and_nothing_else() {
        let folder = |path: &str| Ok(OpenTarget::Folder { path: path.into() });
        assert_eq!(resolve("Downloads", &start()), folder(r"C:\Users\me\Downloads"));
        assert_eq!(resolve("~", &start()), folder(r"C:\Users\me"));
        assert_eq!(resolve("~/src", &start()), folder(r"C:\Users\me\src"));
        assert_eq!(resolve("C:/Users/me/src", &start()), folder(r"C:\Users\me\src"));
        for name in [
            r"\\server\share",
            "//server/share",
            r"\\?\C:\Users\me",
            r"C:\Users\me\setup.exe",
            r"src\x",
            "~me",
            "documents",
            "C:",
            "file:///C:/",
            r"C:\Users\me::$INDEX_ALLOCATION",
            "C:\\x\",\\\\server\\share\\a.exe,\"\\..\\..\\..\\..\\Users\\me",
        ] {
            assert_eq!(resolve(name, &start()), Err(NOT_FOUND.into()), "{name}");
        }
    }
}
