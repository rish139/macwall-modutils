use std::io::{BufRead, BufReader};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::thread;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobKind {
    Plan,
    Admit,
    Launch,
    CheckedBoot,
    NexusRefresh,
    NexusFiles,
    Preflight,
    Verify,
    Perf,
    Other,
}

pub enum JobMsg {
    Line(String),
    Done(i32),
}

pub struct RunningJob {
    pub title: String,
    pub kind: JobKind,
    pub target: Option<String>,
    pub lines: Vec<String>,
    pub done: bool,
    pub code: Option<i32>,
    pub scroll: usize,
    pub rx: Receiver<JobMsg>,
    pub show_console: bool,
}

impl RunningJob {
    pub fn running(&self) -> bool {
        !self.done
    }

    pub fn last_line(&self) -> String {
        self.lines
            .iter()
            .rev()
            .find(|l| !l.trim().is_empty())
            .cloned()
            .unwrap_or_default()
    }

    /// Drain pending messages; returns true when the job just finished.
    pub fn poll(&mut self) -> bool {
        let mut finished = false;
        while let Ok(msg) = self.rx.try_recv() {
            match msg {
                JobMsg::Line(line) => {
                    if self.lines.len() < 4000 {
                        self.lines.push(line);
                    }
                }
                JobMsg::Done(code) => {
                    self.code = Some(code);
                    self.done = true;
                    finished = true;
                }
            }
        }
        finished
    }
}

fn read_stream<R: std::io::Read + Send + 'static>(stream: Option<R>, tx: Sender<JobMsg>) {
    let Some(stream) = stream else { return };
    let reader = BufReader::new(stream);
    for line in reader.lines() {
        match line {
            Ok(l) => {
                if tx.send(JobMsg::Line(l)).is_err() {
                    break;
                }
            }
            Err(_) => break,
        }
    }
}

pub fn spawn_job(
    title: &str,
    kind: JobKind,
    target: Option<String>,
    program: &str,
    args: &[String],
    cwd: &Path,
) -> RunningJob {
    let (tx, rx) = channel();
    let mut cmd = Command::new(program);
    cmd.args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    match cmd.spawn() {
        Ok(mut child) => {
            let tx_out = tx.clone();
            let out = child.stdout.take();
            let h_out = thread::spawn(move || read_stream(out, tx_out));
            let tx_err = tx.clone();
            let err = child.stderr.take();
            let h_err = thread::spawn(move || read_stream(err, tx_err));
            thread::spawn(move || {
                let code = child.wait().ok().and_then(|s| s.code()).unwrap_or(-1);
                let _ = h_out.join();
                let _ = h_err.join();
                let _ = tx.send(JobMsg::Done(code));
            });
            RunningJob {
                title: title.to_string(),
                kind,
                target,
                lines: Vec::new(),
                done: false,
                code: None,
                scroll: 0,
                rx,
                show_console: false,
            }
        }
        Err(e) => {
            let (tx2, rx2) = channel();
            let _ = tx2.send(JobMsg::Line(format!("failed to start {program}: {e}")));
            let _ = tx2.send(JobMsg::Done(-1));
            RunningJob {
                title: title.to_string(),
                kind,
                target,
                lines: Vec::new(),
                done: true,
                code: Some(-1),
                scroll: 0,
                rx: rx2,
                show_console: true,
            }
        }
    }
}
