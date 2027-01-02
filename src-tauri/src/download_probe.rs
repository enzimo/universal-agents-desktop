//! Isolated download workspace and run-scoped filenames for the native popup
//! smoke probe (`examples/popup_smoke.rs`).
//!
//! Keeping this pure-Rust helper separate from Tauri window code lets unit
//! tests verify Windows `Downloads` collision resistance and cleanup behavior
//! without requiring a live WebView.
use std::{
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

/// Optional parent directory for the probe's temporary workspace (set by the
/// Windows CI wrapper so its `finally` block can also reclaim files if the
/// probe is terminated on timeout).
pub const TEMP_DIR_ENV: &str = "UA_POPUP_SMOKE_TEMP_DIR";

static NEXT_RUN_SEQUENCE: AtomicU64 = AtomicU64::new(1);

/// Outcome of matching a requested download filename against the active probe.
#[derive(Clone, Debug, Eq, PartialEq)]
pub enum ProbeSaveDecision {
    Save(PathBuf),
    Cancel,
    Unexpected(String),
}

/// Cloneable run-scoped filenames and save directory shared with the static
/// download callback in `popup_smoke.rs`.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ProbeDownloadTargets {
    saved_dir: PathBuf,
    http_filename: String,
    blob_filename: String,
    cancel_filename: String,
}

impl ProbeDownloadTargets {
    pub fn http_filename(&self) -> &str {
        &self.http_filename
    }

    pub fn blob_filename(&self) -> &str {
        &self.blob_filename
    }

    pub fn cancel_filename(&self) -> &str {
        &self.cancel_filename
    }

    pub fn saved_dir(&self) -> &Path {
        &self.saved_dir
    }

    pub fn http_saved_path(&self) -> PathBuf {
        self.saved_dir.join(&self.http_filename)
    }

    pub fn blob_saved_path(&self) -> PathBuf {
        self.saved_dir.join(&self.blob_filename)
    }

    /// Match `requested_name` strictly against this run's unique filenames so
    /// unexpected renames or unrelated files still fail the probe.
    pub fn resolve_destination(&self, requested_name: &str) -> ProbeSaveDecision {
        if requested_name == self.cancel_filename {
            ProbeSaveDecision::Cancel
        } else if requested_name == self.http_filename || requested_name == self.blob_filename {
            ProbeSaveDecision::Save(self.saved_dir.join(requested_name))
        } else {
            ProbeSaveDecision::Unexpected(requested_name.to_owned())
        }
    }
}

/// Owns the temporary directories used for one `popup_smoke` execution.
///
/// The probe uses:
/// - `saved_dir`: where `save_download` writes verified download contents.
/// - `webview_downloads_dir`: an empty per-run directory assigned as WebView2's
///   `DefaultDownloadFolderPath` on Windows so pre-existing files in the user's
///   `Downloads` folder cannot trigger `"instance_config (1).yaml"` renaming.
/// - `webview_data_dir`: an isolated browser profile directory so configuring
///   `DefaultDownloadFolderPath` never mutates the shipping app's profile.
pub struct ProbeSession {
    root: Option<tempfile::TempDir>,
    root_path: PathBuf,
    webview_downloads_dir: PathBuf,
    webview_data_dir: PathBuf,
    targets: ProbeDownloadTargets,
}

impl ProbeSession {
    /// Create a session under `UA_POPUP_SMOKE_TEMP_DIR` when set, or the system
    /// temporary directory otherwise.
    pub fn new() -> std::io::Result<Self> {
        if let Some(base) = std::env::var_os(TEMP_DIR_ENV).filter(|value| !value.is_empty()) {
            let base = PathBuf::from(base);
            std::fs::create_dir_all(&base)?;
            Self::in_dir(&base)
        } else {
            let root = tempfile::Builder::new()
                .prefix("ua-popup-smoke-")
                .tempdir()?;
            Self::from_tempdir(root)
        }
    }

    /// Create a session rooted inside `base_dir`.
    pub fn in_dir(base_dir: &Path) -> std::io::Result<Self> {
        let root = tempfile::Builder::new()
            .prefix("ua-popup-smoke-")
            .tempdir_in(base_dir)?;
        Self::from_tempdir(root)
    }

    fn from_tempdir(root: tempfile::TempDir) -> std::io::Result<Self> {
        let root_path = root.path().to_path_buf();
        let saved_dir = root_path.join("saved");
        let webview_downloads_dir = root_path.join("webview-downloads");
        let webview_data_dir = root_path.join("webview-data");
        std::fs::create_dir_all(&saved_dir)?;
        std::fs::create_dir_all(&webview_downloads_dir)?;
        std::fs::create_dir_all(&webview_data_dir)?;

        let run_id = next_run_id();
        let targets = ProbeDownloadTargets {
            saved_dir,
            http_filename: format!("instance_config-{run_id}.yaml"),
            blob_filename: format!("team-{run_id}.env"),
            cancel_filename: format!("cancel-{run_id}.txt"),
        };

        Ok(Self {
            root: Some(root),
            root_path,
            webview_downloads_dir,
            webview_data_dir,
            targets,
        })
    }

    pub fn root_dir(&self) -> &Path {
        &self.root_path
    }

    pub fn webview_downloads_dir(&self) -> &Path {
        &self.webview_downloads_dir
    }

    pub fn webview_data_dir(&self) -> &Path {
        &self.webview_data_dir
    }

    pub fn targets(&self) -> ProbeDownloadTargets {
        self.targets.clone()
    }

    /// Remove the entire probe temporary workspace, retrying briefly when a
    /// WebView child process is still releasing file locks on shutdown.
    pub fn cleanup(mut self) -> std::io::Result<()> {
        let Some(root) = self.root.take() else {
            return Ok(());
        };
        let path = root.keep();
        remove_dir_with_retry(&path)
    }
}

impl Drop for ProbeSession {
    fn drop(&mut self) {
        if let Some(root) = self.root.take() {
            let path = root.keep();
            let _ = remove_dir_with_retry(&path);
        }
    }
}

fn next_run_id() -> String {
    let pid = std::process::id();
    let seq = NEXT_RUN_SEQUENCE.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    format!("{pid}-{seq}-{nanos:x}")
}

fn remove_dir_with_retry(path: &Path) -> std::io::Result<()> {
    let mut last_error = None;
    for attempt in 0..20 {
        match std::fs::remove_dir_all(path) {
            Ok(()) => return Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => {
                last_error = Some(error);
                if attempt + 1 < 20 {
                    std::thread::sleep(Duration::from_millis(100));
                }
            }
        }
    }
    Err(last_error.expect("retry loop recorded an error"))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Models WebView2/Chromium's default download path deduplication: if
    /// `filename` already exists in `default_download_dir`, Chromium appends
    /// ` (1)` before the extension (producing `instance_config (1).yaml`).
    fn simulate_webview2_default_download_name(
        default_download_dir: &Path,
        filename: &str,
    ) -> String {
        let candidate = default_download_dir.join(filename);
        if !candidate.exists() {
            return filename.to_owned();
        }
        let path = Path::new(filename);
        let stem = path
            .file_stem()
            .and_then(|value| value.to_str())
            .unwrap_or(filename);
        let ext = path.extension().and_then(|value| value.to_str());
        for index in 1_u32.. {
            let deduped = match ext {
                Some(ext) => format!("{stem} ({index}).{ext}"),
                None => format!("{stem} ({index})"),
            };
            if !default_download_dir.join(&deduped).exists() {
                return deduped;
            }
        }
        unreachable!("unbounded deduplication counter")
    }

    #[test]
    fn preexisting_instance_config_in_user_downloads_cannot_collide_with_probe_session() {
        let user_downloads = tempfile::tempdir().unwrap();
        // Reproduce the runner state from Critic #53: leftover files already
        // exist in the signed-in account's Downloads folder.
        std::fs::write(
            user_downloads.path().join("instance_config.yaml"),
            "leftover\n",
        )
        .unwrap();
        std::fs::write(user_downloads.path().join("team.env"), "LEFTOVER=1\n").unwrap();
        std::fs::write(user_downloads.path().join("cancel.txt"), "leftover\n").unwrap();

        // Sanity check: the old hardcoded filename collided in user Downloads.
        assert_eq!(
            simulate_webview2_default_download_name(user_downloads.path(), "instance_config.yaml"),
            "instance_config (1).yaml"
        );

        let session = ProbeSession::new().unwrap();
        let targets = session.targets();

        // Layer 1: isolated empty WebView download directory never collides.
        assert!(
            std::fs::read_dir(session.webview_downloads_dir())
                .unwrap()
                .next()
                .is_none()
        );
        for name in [
            targets.http_filename(),
            targets.blob_filename(),
            targets.cancel_filename(),
        ] {
            assert_eq!(
                simulate_webview2_default_download_name(session.webview_downloads_dir(), name),
                name
            );
            // Layer 2: even if a platform ignored the custom download folder
            // and fell back to the populated user Downloads folder, run-scoped
            // filenames still avoid any pre-existing instance_config.yaml.
            assert_eq!(
                simulate_webview2_default_download_name(user_downloads.path(), name),
                name
            );
        }

        assert_eq!(
            targets.resolve_destination(targets.http_filename()),
            ProbeSaveDecision::Save(targets.http_saved_path())
        );
        assert_eq!(
            targets.resolve_destination(targets.blob_filename()),
            ProbeSaveDecision::Save(targets.blob_saved_path())
        );
        assert_eq!(
            targets.resolve_destination(targets.cancel_filename()),
            ProbeSaveDecision::Cancel
        );
        // Unexpected or deduplicated names are still rejected loudly.
        assert_eq!(
            targets.resolve_destination("instance_config (1).yaml"),
            ProbeSaveDecision::Unexpected("instance_config (1).yaml".to_owned())
        );
        assert_eq!(
            targets.resolve_destination("instance_config.yaml"),
            ProbeSaveDecision::Unexpected("instance_config.yaml".to_owned())
        );

        session.cleanup().unwrap();
    }

    #[test]
    fn consecutive_sessions_use_distinct_directories_and_filenames() {
        let base = tempfile::tempdir().unwrap();
        let first = ProbeSession::in_dir(base.path()).unwrap();
        let second = ProbeSession::in_dir(base.path()).unwrap();

        assert_ne!(first.root_dir(), second.root_dir());
        assert_ne!(
            first.webview_downloads_dir(),
            second.webview_downloads_dir()
        );
        assert_ne!(first.webview_data_dir(), second.webview_data_dir());
        assert_ne!(
            first.targets().http_filename(),
            second.targets().http_filename()
        );
        assert_ne!(
            first.targets().blob_filename(),
            second.targets().blob_filename()
        );
        assert_ne!(
            first.targets().cancel_filename(),
            second.targets().cancel_filename()
        );

        first.cleanup().unwrap();
        second.cleanup().unwrap();
    }

    #[test]
    fn probe_session_cleans_up_on_success_and_on_failure_drop() {
        let base = tempfile::tempdir().unwrap();

        // Success path: explicit cleanup removes saved files, download dir, and profile dir.
        let success_session = ProbeSession::in_dir(base.path()).unwrap();
        let success_root = success_session.root_dir().to_path_buf();
        std::fs::write(success_session.targets().http_saved_path(), "fixture\n").unwrap();
        std::fs::write(
            success_session.webview_downloads_dir().join("staged.tmp"),
            "partial",
        )
        .unwrap();
        std::fs::write(success_session.webview_data_dir().join("state"), "profile").unwrap();
        success_session.cleanup().unwrap();
        assert!(!success_root.exists());

        // Failure / early-return path: dropping ProbeSession cleans up automatically.
        let failure_root = {
            let failure_session = ProbeSession::in_dir(base.path()).unwrap();
            let root = failure_session.root_dir().to_path_buf();
            std::fs::write(
                failure_session.targets().blob_saved_path(),
                "FIXTURE=only\n",
            )
            .unwrap();
            root
        };
        assert!(!failure_root.exists());
    }
}
