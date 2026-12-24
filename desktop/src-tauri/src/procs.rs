//! Processes (Windows): the app's Job Object, and the Bridge's process tree.
//!
//! The app puts itself in a Job Object with KILL_ON_JOB_CLOSE (the `win32job` crate).
//! Every process it starts afterwards is in the job from creation, with no gap between
//! spawn and assignment: uv, the Bridge's python, the MCP filesystem server (node), and
//! WebView2. When the app exits, crashes or is killed (`taskkill /F`), Windows closes
//! the job handle and kills them all.
//!
//! A Bridge restart must not kill the app, so it ends only the Bridge's tree, found with a
//! Toolhelp32 snapshot (and kept while the Bridge runs, because uv's children outlive uv).

use std::collections::{HashMap, HashSet, VecDeque};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Proc {
    pub pid: u32,
    pub exe: String,
}

/// Put this process (and so everything it starts) in a kill-on-close job. Keep the
/// returned job alive for the app's whole life.
pub fn job_for_this_app() -> Result<win32job::Job, String> {
    let mut info = win32job::ExtendedLimitInfo::new();
    info.limit_kill_on_job_close();
    let job = win32job::Job::create_with_limit_info(&info).map_err(|e| e.to_string())?;
    job.assign_current_process().map_err(|e| e.to_string())?;
    Ok(job)
}

/// pid -> (parent pid, exe name) for every process now.
#[cfg(windows)]
pub fn snapshot() -> HashMap<u32, (u32, String)> {
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
        TH32CS_SNAPPROCESS,
    };
    let mut out = HashMap::new();
    // SAFETY: plain Win32 calls with a correctly sized, zeroed PROCESSENTRY32W; the
    // snapshot handle is closed before returning.
    unsafe {
        let snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snap == INVALID_HANDLE_VALUE {
            return out;
        }
        let mut e: PROCESSENTRY32W = std::mem::zeroed();
        e.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
        let mut ok = Process32FirstW(snap, &mut e) != 0;
        while ok {
            let len = e
                .szExeFile
                .iter()
                .position(|&c| c == 0)
                .unwrap_or(e.szExeFile.len());
            let exe = String::from_utf16_lossy(&e.szExeFile[..len]).to_lowercase();
            out.insert(e.th32ProcessID, (e.th32ParentProcessID, exe));
            ok = Process32NextW(snap, &mut e) != 0;
        }
        CloseHandle(snap);
    }
    out
}

#[cfg(not(windows))]
pub fn snapshot() -> HashMap<u32, (u32, String)> {
    HashMap::new()
}

/// `root` and all its descendants, from a snapshot.
pub fn descendants(root: u32, snap: &HashMap<u32, (u32, String)>) -> Vec<Proc> {
    let mut children: HashMap<u32, Vec<u32>> = HashMap::new();
    for (&pid, (ppid, _)) in snap {
        if pid != *ppid {
            children.entry(*ppid).or_default().push(pid);
        }
    }
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    let mut queue = VecDeque::from([root]);
    while let Some(pid) = queue.pop_front() {
        if !seen.insert(pid) {
            continue;
        }
        if let Some((_, exe)) = snap.get(&pid) {
            out.push(Proc {
                pid,
                exe: exe.clone(),
            });
        }
        if let Some(kids) = children.get(&pid) {
            queue.extend(kids.iter().copied());
        }
    }
    out
}

pub fn tree_of(root: u32) -> Vec<Proc> {
    descendants(root, &snapshot())
}

/// Still running: the same pid with the same exe name (a reused pid doesn't count).
pub fn alive(procs: &[Proc], snap: &HashMap<u32, (u32, String)>) -> Vec<Proc> {
    procs
        .iter()
        .filter(|p| snap.get(&p.pid).is_some_and(|(_, exe)| *exe == p.exe))
        .cloned()
        .collect()
}

pub fn any_alive(procs: &[Proc]) -> bool {
    !procs.is_empty() && !alive(procs, &snapshot()).is_empty()
}

#[cfg(windows)]
pub fn kill_tree(procs: &[Proc]) {
    use windows_sys::Win32::Foundation::CloseHandle;
    use windows_sys::Win32::System::Threading::{OpenProcess, TerminateProcess, PROCESS_TERMINATE};
    for p in alive(procs, &snapshot()) {
        // SAFETY: a handle opened for this pid only, closed right after.
        unsafe {
            let h = OpenProcess(PROCESS_TERMINATE, 0, p.pid);
            if !h.is_null() {
                TerminateProcess(h, 1);
                CloseHandle(h);
            }
        }
    }
}

#[cfg(not(windows))]
pub fn kill_tree(_procs: &[Proc]) {}

#[cfg(test)]
mod tests {
    use super::*;

    fn snap(rows: &[(u32, u32, &str)]) -> HashMap<u32, (u32, String)> {
        rows.iter()
            .map(|(pid, ppid, exe)| (*pid, (*ppid, exe.to_string())))
            .collect()
    }

    #[test]
    fn the_tree_follows_children_only() {
        let s = snap(&[
            (10, 1, "jarvis-desktop.exe"),
            (20, 10, "uv.exe"),
            (30, 20, "python.exe"),
            (40, 30, "node.exe"),
            (50, 10, "msedgewebview2.exe"),
            (60, 1, "python.exe"), // someone else's
        ]);
        let t = descendants(20, &s);
        let pids: Vec<u32> = t.iter().map(|p| p.pid).collect();
        assert_eq!(pids, vec![20, 30, 40]);
    }

    #[test]
    fn a_reused_pid_is_not_alive() {
        let known = vec![Proc {
            pid: 30,
            exe: "python.exe".into(),
        }];
        assert_eq!(alive(&known, &snap(&[(30, 1, "python.exe")])).len(), 1);
        assert!(alive(&known, &snap(&[(30, 1, "notepad.exe")])).is_empty());
        assert!(alive(&known, &snap(&[])).is_empty());
    }

    #[test]
    fn this_process_is_in_a_real_snapshot() {
        let me = std::process::id();
        let t = tree_of(me);
        assert_eq!(t.first().map(|p| p.pid), Some(me));
    }

    #[test]
    fn a_job_kills_its_children_when_closed() {
        // A child in a kill-on-close job dies when the job handle closes.
        let mut info = win32job::ExtendedLimitInfo::new();
        info.limit_kill_on_job_close();
        let job = win32job::Job::create_with_limit_info(&info).unwrap();
        let mut child = std::process::Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >NUL"])
            .spawn()
            .unwrap();
        job.assign_process(child.as_raw_handle_isize()).unwrap();
        let tree = tree_of(child.id());
        assert!(any_alive(&tree));
        drop(job);
        let until = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while std::time::Instant::now() < until && any_alive(&tree) {
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        assert!(!any_alive(&tree), "children survived the job");
        let _ = child.wait();
    }

    trait RawIsize {
        fn as_raw_handle_isize(&self) -> isize;
    }
    impl RawIsize for std::process::Child {
        fn as_raw_handle_isize(&self) -> isize {
            use std::os::windows::io::AsRawHandle;
            self.as_raw_handle() as isize
        }
    }
}
