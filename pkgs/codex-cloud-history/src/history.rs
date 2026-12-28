//! All pages of one thread, as the plain records that AgentCTL keeps.

use crate::Stop;
use crate::VERSION;
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use codex_cloud_client::Client;
use codex_cloud_client::Error;
use codex_cloud_client::FileUpdate;
use codex_cloud_client::HistoryItem;
use codex_cloud_client::HistoryOrder;
use codex_cloud_client::HistoryPage;
use codex_cloud_client::HistoryQuery;
use codex_cloud_client::HistoryTurn;
use codex_cloud_client::ItemSummary;
use codex_cloud_client::ListItemsRequest;
use codex_cloud_client::ListTurnsRequest;
use codex_cloud_client::PatchKind;
use codex_cloud_client::TurnStatus;
use codex_cloud_client::UserMessageInput;
use prost::Message;
use serde_json::Value;
use serde_json::json;
use std::collections::HashSet;
use std::time::Duration;

const PAGE: u32 = 50;
const PAGE_TIME: Duration = Duration::from_secs(30);
const TURN_PAGES: usize = 500;
const ITEM_PAGES: usize = 1000;
/// Everything is held in memory until the last page is read.
const PAGE_BYTES: usize = 256 * 1024 * 1024;

/// One complete reading of a thread.
#[derive(Default)]
pub(crate) struct Read {
    turns: Vec<Value>,
    items: Vec<Value>,
    /// Tool records in the provider's own encoding, which upstream's library does not type.
    tools: Vec<Value>,
    running: bool,
    /// What the records leave out without a mark in the place itself.
    questions: usize,
    error_details: usize,
    /// Items of turns that the provider did not list.
    unlisted: usize,
}

impl Read {
    pub(crate) fn history(&self, thread: &str) -> Value {
        json!({
            "schema": "codex-typed-history/1",
            "provider": "codex",
            "session_id": thread,
            "version": VERSION,
            "turns": self.turns,
            "items": self.items,
        })
    }

    pub(crate) fn opaque_tools(&self, thread: &str) -> Option<Value> {
        (!self.tools.is_empty()).then(|| {
            json!({
                "schema": "codex-cloud-opaque-tools/1",
                "provider": "codex",
                "session_id": thread,
                "version": VERSION,
                "history_length": self.items.len(),
                "items": self.tools,
            })
        })
    }

    pub(crate) fn report(&self) -> Value {
        json!({
            "outcome": "read",
            "turns": self.turns.len(),
            "items": self.items.len(),
            "tools": self.tools.len(),
            "running": self.running,
            "questions": self.questions,
            "error_details": self.error_details,
            "unlisted": self.unlisted,
        })
    }
}

pub(crate) fn line(record: &Value) -> Vec<u8> {
    let mut line = record.to_string().into_bytes();
    line.push(b'\n');
    line
}

/// Reads the turns before and after the entries: a turn that was running at either time, or
/// that came in between, means that entries can be missing at the end.
pub(crate) async fn read(client: &Client, thread: &str) -> Result<Read, Stop> {
    let mut budget = PAGE_BYTES;
    let mut read = Read::default();
    let before = turns(client, thread, &mut budget).await?;
    let mut entries = Vec::new();
    pages(ITEM_PAGES, &mut budget, &mut entries, |page| {
        let request = ListItemsRequest {
            thread_id: thread.to_owned(),
            turn_id: None,
            page,
        };
        async move { client.list_items(&request).await }
    })
    .await?;
    if entries.is_empty() {
        return Err(Stop::Thread("no_history"));
    }
    let after = turns(client, thread, &mut budget).await?;

    let state = |turns: &[HistoryTurn]| -> Vec<(String, TurnStatus)> {
        turns
            .iter()
            .map(|turn| (turn.summary.id.clone(), turn.summary.status))
            .collect()
    };
    let (before, listed) = (state(&before), state(&after));
    read.running = before != listed
        || listed
            .iter()
            .any(|(_, status)| *status == TurnStatus::InProgress);
    let listed: HashSet<String> = listed.into_iter().map(|(id, _)| id).collect();
    for turn in after {
        read.turn(turn);
    }
    for entry in entries {
        read.unlisted += usize::from(!listed.contains(&entry.turn_id));
        read.entry(entry)?;
    }
    Ok(read)
}

async fn turns(
    client: &Client,
    thread: &str,
    budget: &mut usize,
) -> Result<Vec<HistoryTurn>, Stop> {
    let mut turns = Vec::new();
    pages(TURN_PAGES, budget, &mut turns, |page| {
        let request = ListTurnsRequest {
            thread_id: thread.to_owned(),
            page,
        };
        async move { client.list_turns(&request).await }
    })
    .await?;
    Ok(turns)
}

/// Every page in the provider's order, or nothing: a history that stops early looks whole.
async fn pages<T, Reply>(
    limit: usize,
    budget: &mut usize,
    rows: &mut Vec<T>,
    ask: impl Fn(HistoryQuery) -> Reply,
) -> Result<(), Stop>
where
    Reply: Future<Output = Result<HistoryPage<T>, Error>>,
{
    let mut cursor: Option<String> = None;
    let mut used = HashSet::new();
    for _ in 0..limit {
        let query = HistoryQuery {
            cursor: cursor.take(),
            limit: Some(PAGE),
            order: HistoryOrder::Ascending,
            ..Default::default()
        };
        let page = tokio::time::timeout(PAGE_TIME, ask(query))
            .await
            .map_err(|_| Stop::Reader("timeout", None))??;
        *budget = budget
            .checked_sub(page.payload().len())
            .ok_or(Stop::Thread("too_large"))?;
        rows.extend(page.data);
        match page.next_cursor {
            None => return Ok(()),
            Some(next) if used.insert(next.clone()) => cursor = Some(next),
            Some(_) => return Err(Stop::Thread("repeated_page")),
        }
    }
    Err(Stop::Thread("too_many_pages"))
}

impl Read {
    fn turn(&mut self, turn: HistoryTurn) {
        let turn = turn.summary;
        self.error_details += usize::from(
            turn.error
                .as_ref()
                .is_some_and(|error| error.additional_details.is_some()),
        );
        self.turns.push(json!({
            "id": turn.id,
            "status": format!("{:?}", turn.status),
            "started_at": turn.started_at,
            "completed_at": turn.completed_at,
            "duration_ms": turn.duration_ms,
            "error": turn.error.map(|error| error.message),
        }));
    }

    fn entry(&mut self, entry: HistoryItem) -> Result<(), Stop> {
        let mut record = json!({
            "turn_id": entry.turn_id,
            "started_at_ms": entry.started_at_ms,
            "completed_at_ms": entry.completed_at_ms,
        });
        if entry.summary.is_none() {
            // Upstream read the same bytes without an error a moment ago.
            let kind = Entry::decode(entry.payload().clone())
                .map_err(|_| Stop::Thread("unreadable_page"))?
                .item
                .and_then(|item| item.kind);
            record["unsupported_category"] = json!(kind.as_ref().map(Kind::category));
            if let Some(data) = kind.as_ref().and_then(Kind::tool) {
                self.tools.push(json!({
                    "turn_id": entry.turn_id,
                    "ordinal": self.items.len(),
                    "category": record["unsupported_category"],
                    "started_at_ms": entry.started_at_ms,
                    "completed_at_ms": entry.completed_at_ms,
                    "bytes": data.len(),
                    "provider_tool_base64": STANDARD.encode(data),
                }));
            }
        }
        if let Some(ItemSummary::AgentMessage {
            questions: Some(_), ..
        }) = &entry.summary
        {
            self.questions += 1;
        }
        record["item"] = item(entry.summary);
        self.items.push(record);
        Ok(())
    }
}

/// An entry without a typed form stays `unsupported` in its place. An output, an exit code or
/// a duration that the provider did not give stays null.
fn item(summary: Option<ItemSummary>) -> Value {
    match summary {
        Some(ItemSummary::CommandExecution(command)) => json!({
            "type": "command",
            "id": command.id,
            "command": command.command,
            "cwd": command.cwd,
            "output": command.aggregated_output,
            "duration_ms": command.duration_ms,
            "exit_code": command.exit_code,
            "source": format!("{:?}", command.source),
            "status": format!("{:?}", command.status),
        }),
        Some(ItemSummary::FileChange {
            id,
            changes,
            status,
        }) => json!({
            "type": "file_change",
            "id": id,
            "changes": changes.into_iter().map(change).collect::<Vec<_>>(),
            "status": format!("{status:?}"),
        }),
        Some(ItemSummary::UserMessage {
            id,
            client_id,
            content,
        }) => json!({
            "type": "user",
            "id": id,
            "client_id": client_id,
            "content": content.into_iter().map(input).collect::<Vec<_>>(),
        }),
        Some(ItemSummary::AgentMessage {
            id, text, phase, ..
        }) => json!({
            "type": "assistant",
            "id": id,
            "text": text,
            "phase": phase.map(|phase| format!("{phase:?}")),
        }),
        Some(ItemSummary::Reasoning { id, .. }) => json!({"type": "not_exported", "id": id}),
        None => json!({"type": "unsupported"}),
    }
}

fn change(change: FileUpdate) -> Value {
    let (kind, to) = match change.kind {
        PatchKind::Add => ("add", None),
        PatchKind::Delete => ("delete", None),
        PatchKind::Update { move_path } => ("update", move_path),
        PatchKind::Unknown => ("unknown", None),
    };
    json!({"kind": kind, "to": to, "path": change.path, "diff": change.diff})
}

fn input(input: UserMessageInput) -> Value {
    match input {
        UserMessageInput::Text { text, .. } => json!({"text": text}),
        UserMessageInput::Image { .. } => json!({"image": "omitted"}),
        UserMessageInput::Mention { name, path } => json!({"name": name, "path": path}),
    }
}

/// The item kinds of upstream's `cloud-client/src/item_wire.rs`, each as undecoded bytes, so
/// that the same one is selected as in upstream's own decoder.
#[derive(Clone, PartialEq, prost::Message)]
struct Entry {
    #[prost(message, optional, tag = "2")]
    item: Option<Item>,
}

#[derive(Clone, PartialEq, prost::Message)]
struct Item {
    #[prost(
        oneof = "Kind",
        tags = "1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19"
    )]
    kind: Option<Kind>,
}

#[derive(Clone, PartialEq, prost::Oneof)]
enum Kind {
    #[prost(bytes = "vec", tag = "1")]
    UserMessage(Vec<u8>),
    #[prost(bytes = "vec", tag = "2")]
    HookPrompt(Vec<u8>),
    #[prost(bytes = "vec", tag = "3")]
    AgentMessage(Vec<u8>),
    #[prost(bytes = "vec", tag = "4")]
    FunctionOutput(Vec<u8>),
    #[prost(bytes = "vec", tag = "5")]
    Plan(Vec<u8>),
    #[prost(bytes = "vec", tag = "6")]
    Reasoning(Vec<u8>),
    #[prost(bytes = "vec", tag = "7")]
    Command(Vec<u8>),
    #[prost(bytes = "vec", tag = "8")]
    FileChange(Vec<u8>),
    #[prost(bytes = "vec", tag = "9")]
    Mcp(Vec<u8>),
    #[prost(bytes = "vec", tag = "10")]
    DynamicTool(Vec<u8>),
    #[prost(bytes = "vec", tag = "11")]
    CollabAgent(Vec<u8>),
    #[prost(bytes = "vec", tag = "12")]
    Subagent(Vec<u8>),
    #[prost(bytes = "vec", tag = "13")]
    WebSearch(Vec<u8>),
    #[prost(bytes = "vec", tag = "14")]
    ImageView(Vec<u8>),
    #[prost(bytes = "vec", tag = "15")]
    Sleep(Vec<u8>),
    #[prost(bytes = "vec", tag = "16")]
    ImageGeneration(Vec<u8>),
    #[prost(bytes = "vec", tag = "17")]
    EnterReview(Vec<u8>),
    #[prost(bytes = "vec", tag = "18")]
    ExitReview(Vec<u8>),
    #[prost(bytes = "vec", tag = "19")]
    Compaction(Vec<u8>),
}

impl Kind {
    fn category(&self) -> &'static str {
        match self {
            // Typed kinds arrive here when upstream could not type this one.
            Self::UserMessage(_) => "user_message_unparsed",
            Self::AgentMessage(_) => "agent_message_unparsed",
            Self::Reasoning(_) => "reasoning_unparsed",
            Self::Command(_) => "command_unparsed",
            Self::FileChange(_) => "file_change_unparsed",
            Self::HookPrompt(_) => "hook_prompt",
            Self::FunctionOutput(_) => "function_output",
            Self::Plan(_) => "plan",
            Self::Mcp(_) => "mcp",
            Self::DynamicTool(_) => "dynamic_tool",
            Self::CollabAgent(_) => "collab_agent",
            Self::Subagent(_) => "subagent",
            Self::WebSearch(_) => "web_search",
            Self::ImageView(_) => "image_view",
            Self::Sleep(_) => "sleep",
            Self::ImageGeneration(_) => "image_generation",
            Self::EnterReview(_) => "enter_review",
            Self::ExitReview(_) => "exit_review",
            Self::Compaction(_) => "compaction",
        }
    }

    /// The record of a tool call, which another program can decode later without a new read.
    fn tool(&self) -> Option<&[u8]> {
        match self {
            Self::Mcp(data) | Self::DynamicTool(data) | Self::WebSearch(data) => Some(data),
            _ => None,
        }
    }
}

#[cfg(test)]
#[path = "history_tests.rs"]
mod tests;
