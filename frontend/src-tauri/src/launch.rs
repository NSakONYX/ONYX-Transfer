//! Files and folders that a file manager passes with “Send with ONYX”.
//!
//! The command line is `onyx-transfer-desktop --send PATH...`. Everything after the
//! option is a path, also if it looks like another option. Paths are only shown in the
//! send view, where the user chooses a device and confirms. They never reach a shell.
//!
//! ONYX Hub opens a page with `--view NAME`. Unknown names only show the window.
use std::path::Path;
use std::sync::{Mutex, PoisonError};

use tauri::{AppHandle, Emitter, Manager, State};

use crate::tray;

const OPTION: &str = "--send";
const SHARED_EVENT: &str = "paths-shared";
const VIEW_OPTION: &str = "--view";
const VIEW_EVENT: &str = "view-requested";
const VIEWS: [&str; 5] = ["transfer", "devices", "history", "statistics", "settings"];
/// More than one selection can hold, so that the interface can explain its limits.
const MAX_PATHS: usize = 1024;

/// Paths that the interface has not taken yet.
#[derive(Default)]
pub struct SharedPaths(Mutex<Vec<String>>);

impl SharedPaths {
    fn add(&self, paths: Vec<String>) -> bool {
        let mut waiting = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        let free = MAX_PATHS - waiting.len();
        waiting.extend(paths.into_iter().take(free));
        !waiting.is_empty()
    }

    fn take(&self) -> Vec<String> {
        std::mem::take(&mut *self.0.lock().unwrap_or_else(PoisonError::into_inner))
    }
}

/// The page that the interface has not shown yet.
#[derive(Default)]
pub struct RequestedView(Mutex<Option<&'static str>>);

impl RequestedView {
    fn set(&self, view: &'static str) {
        *self.0.lock().unwrap_or_else(PoisonError::into_inner) = Some(view);
    }
}

/// Return the page in the arguments of a process.
fn view(arguments: &[String]) -> Option<&'static str> {
    let [_, option, name] = arguments else {
        return None;
    };
    VIEWS.into_iter().find(|view| option == VIEW_OPTION && name == view)
}

/// Return the paths in the arguments of a process that was started in a directory.
fn paths(arguments: impl IntoIterator<Item = String>, directory: &Path) -> Vec<String> {
    let mut arguments = arguments.into_iter().skip(1);
    if arguments.next().as_deref() != Some(OPTION) {
        return Vec::new();
    }
    arguments
        .filter(|path| !path.is_empty() && !path.contains('\0'))
        // An absolute path replaces the directory.
        .map(|path| directory.join(path).to_string_lossy().into_owned())
        .collect()
}

/// Remember the paths from the command line of this process.
pub fn initialize(app: &AppHandle) {
    // A name that is not valid Unicode cannot be sent. It is shown as a missing file.
    let arguments: Vec<String> =
        std::env::args_os().map(|argument| argument.to_string_lossy().into_owned()).collect();
    if let Some(view) = view(&arguments) {
        app.state::<RequestedView>().set(view);
    }
    let directory = std::env::current_dir().unwrap_or_default();
    app.state::<SharedPaths>().add(paths(arguments, &directory));
}

/// The app was started again. This process stays the only one and shows its window.
pub fn started_again(app: &AppHandle, arguments: Vec<String>, directory: String) {
    tray::show_window(app);
    if let Some(view) = view(&arguments) {
        app.state::<RequestedView>().set(view);
        let _ = app.emit_to("main", VIEW_EVENT, ());
    }
    let shared = paths(arguments, Path::new(&directory));
    if !shared.is_empty() && app.state::<SharedPaths>().add(shared) {
        let _ = app.emit_to("main", SHARED_EVENT, ());
    }
}

#[tauri::command]
pub fn take_shared_paths(shared: State<'_, SharedPaths>) -> Vec<String> {
    shared.take()
}

#[tauri::command]
pub fn take_view(requested: State<'_, RequestedView>) -> Option<&'static str> {
    requested.0.lock().unwrap_or_else(PoisonError::into_inner).take()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(arguments: &[&str]) -> Vec<String> {
        let directory = if cfg!(windows) { r"C:\work" } else { "/work" };
        paths(arguments.iter().map(ToString::to_string), Path::new(directory))
    }

    #[test]
    fn everything_after_the_option_is_a_path() {
        let absolute = if cfg!(windows) {
            [r"C:\My files\Zażółć 東京 & (1) %PATH%.txt", r"C:\--help", r"\\server\share\a;b"]
        } else {
            ["/My files/Zażółć 東京 & (1) $HOME.txt", "/--help", "/a;b|`id`"]
        };
        let mut arguments = vec!["onyx", "--send"];
        arguments.extend(absolute);
        assert_eq!(parse(&arguments), absolute);
        let separator = std::path::MAIN_SEPARATOR;
        let directory = if cfg!(windows) { r"C:\work" } else { "/work" };
        assert_eq!(
            parse(&["onyx", "--send", "--send", "", "-rf", "a\0b"]),
            [
                format!("{directory}{separator}--send"),
                format!("{directory}{separator}-rf")
            ]
        );
    }

    #[test]
    fn only_known_pages_can_be_opened() {
        let parse = |arguments: &[&str]| {
            view(&arguments.iter().map(ToString::to_string).collect::<Vec<_>>())
        };
        assert_eq!(parse(&["onyx", "--view", "history"]), Some("history"));
        for arguments in [
            &["onyx"][..],
            &["onyx", "--view"],
            &["onyx", "--view", "other"],
            &["onyx", "--view", "history", "x"],
            &["onyx", "--send", "history"],
        ] {
            assert_eq!(parse(arguments), None, "{arguments:?}");
        }
    }

    #[test]
    fn other_arguments_add_nothing() {
        for arguments in [
            &["onyx"][..],
            &["onyx", "/etc/passwd"],
            &["onyx", "--other", "--send", "/etc/passwd"],
            &["onyx", "--send"],
            &[],
        ] {
            assert!(parse(arguments).is_empty(), "{arguments:?}");
        }
    }

    #[test]
    fn paths_accumulate_up_to_a_limit_until_they_are_taken() {
        let shared = SharedPaths::default();
        assert!(!shared.add(Vec::new()));
        assert!(shared.add(vec!["a".into()]));
        assert!(shared.add(vec!["b".into(); 2 * MAX_PATHS]));
        let taken = shared.take();
        assert_eq!((taken.len(), taken[0].as_str()), (MAX_PATHS, "a"));
        assert!(shared.take().is_empty());
    }
}
