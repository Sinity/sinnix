//! Prints the stored history of one Codex Cloud thread.
//!
//! The only remote calls are upstream's `list_turns` and `list_items`. Nothing here sends a
//! message, opens a live connection, changes a thread or writes a file. The login is read
//! once through upstream's library and is never refreshed.
//!
//! Standard output holds the history as one line of JSON and, when there are any, the
//! provider's undecoded tool records as a second line. Both are private. Standard error holds
//! one line of JSON with counts or a fixed reason, and nothing a provider or a user wrote.

mod history;
mod login;

use codex_cloud_client::Error;
use serde_json::Value;
use serde_json::json;
use std::io::Write;
use std::process::ExitCode;

/// Where upstream's own client sends these requests at the pinned version.
const ORIGIN: &str = "https://codex-cloud-backend.chatgpt.com";
/// The upstream release whose types decoded the history: the workspace this crate is built in.
const VERSION: &str = concat!("rust-v", env!("CARGO_PKG_VERSION"));

/// Why there is no history. Upstream's texts can quote a provider, so only these words leave.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Stop {
    /// Another thread can still be read.
    Thread(&'static str),
    /// Every other thread would meet the same answer now.
    Reader(&'static str, Option<i32>),
}

impl From<Error> for Stop {
    fn from(error: Error) -> Self {
        match error {
            Error::InvalidResponse | Error::UnsupportedResponse(_) => {
                Self::Thread("unreadable_page")
            }
            Error::Timeout => Self::Reader("timeout", None),
            // Upstream's own words for a request that never got an answer.
            Error::Rpc(status) if status.message == "gRPC transport failed" => {
                Self::Reader("no_connection", None)
            }
            Error::Rpc(status) => match status.code {
                3 => Self::Thread("request_refused"),
                5 => Self::Thread("not_found"),
                7 => Self::Reader("access_refused", Some(7)),
                8 => Self::Reader("rate_limited", Some(8)),
                14 => Self::Reader("unavailable", Some(14)),
                16 => Self::Reader("signed_out", Some(16)),
                code => Self::Reader("provider_error", Some(code)),
            },
            _ => Self::Reader("client", None),
        }
    }
}

impl Stop {
    fn report(&self) -> Value {
        let (scope, reason, code) = match self {
            Self::Thread(reason) => ("thread", reason, None),
            Self::Reader(reason, code) => ("reader", reason, *code),
        };
        json!({"outcome": "failed", "scope": scope, "reason": reason, "code": code})
    }
}

/// A canonical thread ID, because it is also the name under which a history is kept.
fn thread(argument: Option<std::ffi::OsString>) -> Option<String> {
    let id = argument?.into_string().ok()?;
    let parsed = uuid::Uuid::parse_str(&id).ok()?;
    (parsed.to_string() == id).then_some(id)
}

async fn read(thread: &str) -> Result<(Vec<u8>, Value), Stop> {
    let client = login::client(ORIGIN, Default::default()).await?;
    let read = history::read(&client, thread).await?;
    let mut lines = history::line(&read.history(thread));
    if let Some(tools) = read.opaque_tools(thread) {
        lines.extend(history::line(&tools));
    }
    Ok((lines, read.report()))
}

#[tokio::main(worker_threads = 2)]
async fn main() -> ExitCode {
    // A panic message can quote the text it failed on.
    std::panic::set_hook(Box::new(|_| {}));
    let mut arguments = std::env::args_os().skip(1);
    let (Some(thread), None) = (thread(arguments.next()), arguments.next()) else {
        eprintln!("usage: codex-cloud-history THREAD_ID");
        return ExitCode::from(2);
    };
    // The process holds a login token, so it must not leave a core dump.
    let result = match codex_process_hardening::disable_process_dumping() {
        Ok(()) => read(&thread).await,
        Err(_) => Err(Stop::Reader("client", None)),
    };
    let (report, code) = match result {
        Ok((lines, report)) => {
            let mut output = std::io::stdout().lock();
            match output.write_all(&lines).and_then(|()| output.flush()) {
                Ok(()) => (report, 0),
                Err(_) => (Stop::Thread("output_lost").report(), 1),
            }
        }
        Err(stop) => (
            stop.report(),
            if matches!(stop, Stop::Thread(_)) {
                1
            } else {
                3
            },
        ),
    };
    eprintln!("{report}");
    ExitCode::from(code)
}
