//! Synthetic pages from a local server, written byte by byte: the tag numbers here are a
//! second statement of the ones in upstream's `item_wire.rs` and `transcript_wire.rs`.
use super::*;
use bytes::Bytes;
use codex_cloud_client::Credentials;
use codex_http_client::HttpClientFactory;
use codex_http_client::OutboundProxyPolicy;
use http_body_util::BodyExt;
use http_body_util::StreamBody;
use hyper::body::Frame;
use hyper::service::service_fn;
use hyper_util::rt::TokioExecutor;
use hyper_util::rt::TokioIo;
use pretty_assertions::assert_eq;
use std::collections::VecDeque;
use std::convert::Infallible;
use std::sync::Arc;
use std::sync::Mutex;
use tonic::Status;
use tonic::body::Body;

const THREAD: &str = "019b8d99-6900-7000-8000-000000000001";

fn varint(mut value: u64) -> Vec<u8> {
    let mut bytes = Vec::new();
    while value >= 0x80 {
        bytes.push(value as u8 | 0x80);
        value >>= 7;
    }
    bytes.push(value as u8);
    bytes
}

fn number(tag: u64, value: i64) -> Vec<u8> {
    [varint(tag << 3), varint(value as u64)].concat()
}

fn data(tag: u64, value: impl AsRef<[u8]>) -> Vec<u8> {
    let value = value.as_ref();
    [
        varint(tag << 3 | 2),
        varint(value.len() as u64),
        value.to_vec(),
    ]
    .concat()
}

fn turn(id: &str, status: i64) -> Vec<u8> {
    [data(4, id), number(7, 1_767_607_200), number(8, status)].concat()
}

fn entry(turn: &str, item: Vec<u8>, times: [i64; 2]) -> Vec<u8> {
    [
        data(1, turn),
        data(2, item),
        number(3, times[0]),
        number(4, times[1]),
    ]
    .concat()
}

fn page(rows: &[Vec<u8>], next: Option<&str>) -> http::Response<Body> {
    let rows: Vec<u8> = rows.iter().flat_map(|row| data(1, row)).collect();
    let next = next.map_or_else(Vec::new, |next| data(2, next));
    answer(&[data(1, rows), next].concat())
}

fn answer(message: &[u8]) -> http::Response<Body> {
    let mut frame = vec![0];
    frame.extend((message.len() as u32).to_be_bytes());
    frame.extend(message);
    let trailers = Status::ok("").into_http::<Body>().into_parts().0.headers;
    let frames = [Frame::data(Bytes::from(frame)), Frame::trailers(trailers)];
    http::Response::builder()
        .header("content-type", "application/grpc")
        .body(Body::new(StreamBody::new(futures::stream::iter(
            frames.map(Ok::<_, Infallible>),
        ))))
        .unwrap()
}

/// The method and the message of every request that arrived.
type Requests = Arc<Mutex<Vec<(String, Vec<u8>)>>>;

async fn provider(answers: Vec<http::Response<Body>>) -> (Client, Requests) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let requests = Requests::default();
    let seen = requests.clone();
    let answers = Arc::new(Mutex::new(VecDeque::from(answers)));
    tokio::spawn(async move {
        loop {
            let (socket, _) = listener.accept().await.unwrap();
            let (seen, answers) = (seen.clone(), answers.clone());
            let service = service_fn(move |request: http::Request<hyper::body::Incoming>| {
                let (seen, answers) = (seen.clone(), answers.clone());
                async move {
                    let method = request.uri().path().rsplit('/').next().unwrap().to_owned();
                    let body = request.into_body().collect().await.unwrap().to_bytes();
                    seen.lock().unwrap().push((method, body[5..].to_vec()));
                    let answer = answers.lock().unwrap().pop_front();
                    Ok::<_, Infallible>(
                        answer.unwrap_or_else(|| Status::internal("too many requests").into_http()),
                    )
                }
            });
            tokio::spawn(
                hyper::server::conn::http2::Builder::new(TokioExecutor::new())
                    .serve_connection(TokioIo::new(socket), service),
            );
        }
    });
    (client(&origin), requests)
}

fn client(origin: &str) -> Client {
    Client::new(
        &HttpClientFactory::new(OutboundProxyPolicy::ReqwestDefault),
        origin,
        Credentials::new("synthetic-token", "synthetic-account").unwrap(),
    )
    .unwrap()
}

async fn stopped(answers: Vec<http::Response<Body>>) -> Stop {
    let (client, _) = provider(answers).await;
    match read(&client, THREAD).await {
        Ok(_) => panic!("a history was returned"),
        Err(stop) => stop,
    }
}

const COMPLETED: i64 = 1;
const IN_PROGRESS: i64 = 4;

fn assistant(id: &str, text: &str) -> Vec<u8> {
    data(
        3,
        [data(2, id), data(4, number(2, 1)), data(6, text)].concat(),
    )
}

#[tokio::test]
async fn keeps_every_entry_of_every_page_in_its_place() {
    let user = data(
        1,
        [
            data(
                2,
                [
                    data(1, data(1, data(1, "Look at this"))),
                    data(
                        1,
                        data(2, data(1, data(2, "https://example.invalid/i.png"))),
                    ),
                    data(
                        1,
                        data(7, [data(1, "notes"), data(2, "docs/notes.md")].concat()),
                    ),
                ]
                .concat(),
            ),
            data(3, "i1"),
        ]
        .concat(),
    );
    let question = data(5, data(1, data(2, "Which one?")));
    let asking = data(
        3,
        [data(2, "i2"), question, data(6, "Two ways are open.")].concat(),
    );
    let reasoning = data(
        6,
        [data(2, "i3"), data(3, data(1, "private thought"))].concat(),
    );
    // No output, no exit code and no duration were reported.
    let command = data(
        7,
        [
            data(2, "true"),
            data(3, data(1, data(4, data(1, "true")))),
            data(4, "/work"),
            data(7, "i4"),
            number(12, 7),
        ]
        .concat(),
    );
    let patch = |kind: Vec<u8>| {
        data(
            1,
            [data(1, "+line"), data(2, kind), data(3, "a.txt")].concat(),
        )
    };
    let files = data(
        8,
        [
            data(
                1,
                [
                    patch(data(1, "")),
                    patch(data(3, data(1, "b.txt"))),
                    patch(vec![]),
                ]
                .concat(),
            ),
            data(2, "i5"),
            number(3, 2),
        ]
        .concat(),
    );
    // A source this version does not know, so the whole command stays untyped.
    let newer = data(
        7,
        [
            data(7, "i6"),
            data(2, "x"),
            data(3, ""),
            data(4, "/"),
            number(11, 99),
            number(12, 2),
        ]
        .concat(),
    );
    let tool = [data(5, "call-1"), data(11, "codex_apps")].concat();
    // An input kind without a typed form hides the whole message.
    let skill = data(
        1,
        [data(2, data(1, data(6, "skill"))), data(3, "i8")].concat(),
    );
    let entries = [
        entry("t1", user, [1, 2]),
        entry("t1", asking, [3, 4]),
        entry("t1", reasoning, [5, 6]),
        entry("t1", command, [7, 8]),
        entry("t1", files, [9, 10]),
        entry("t1", newer, [11, 12]),
        entry("t1", data(9, &tool), [13, 14]),
        entry("t1", data(19, ""), [15, 16]),
        entry("t2", skill, [17, 18]),
        entry("t2", data(13, "search"), [19, 20]),
        // An item kind that upstream's list of tags does not hold.
        entry("t2", data(20, "later"), [21, 22]),
        entry("t9", assistant("i9", "Done."), [23, 24]),
    ];
    let failed = [
        turn("t2", 3),
        data(3, [data(1, "more"), data(3, "It broke")].concat()),
    ]
    .concat();
    let turns = || {
        [
            page(&[turn("t1", COMPLETED)], Some("second")),
            page(std::slice::from_ref(&failed), None),
        ]
    };
    let [first, second] = turns();
    let [third, fourth] = turns();
    let (client, requests) = provider(vec![
        first,
        second,
        page(&entries[..5], Some("middle")),
        page(&entries[5..], None),
        third,
        fourth,
    ])
    .await;

    let read = read(&client, THREAD).await.unwrap();

    let at = |start: i64, turn: &str, item: Value| json!({"turn_id": turn, "started_at_ms": start, "completed_at_ms": start + 1, "item": item});
    let untyped = |start: i64, turn: &str, category: Value| {
        let mut entry = at(start, turn, json!({"type": "unsupported"}));
        entry["unsupported_category"] = category;
        entry
    };
    assert_eq!(
        read.history(THREAD),
        json!({
            "schema": "codex-typed-history/1",
            "provider": "codex",
            "session_id": THREAD,
            "version": "rust-v0.180.0",
            "turns": [
                {"id": "t1", "status": "Completed", "started_at": 1_767_607_200, "completed_at": null, "duration_ms": null, "error": null},
                {"id": "t2", "status": "Failed", "started_at": 1_767_607_200, "completed_at": null, "duration_ms": null, "error": "It broke"},
            ],
            "items": [
                at(1, "t1", json!({"type": "user", "id": "i1", "client_id": null, "content": [{"text": "Look at this"}, {"image": "omitted"}, {"name": "notes", "path": "docs/notes.md"}]})),
                at(3, "t1", json!({"type": "assistant", "id": "i2", "text": "Two ways are open.", "phase": null})),
                at(5, "t1", json!({"type": "not_exported", "id": "i3"})),
                at(7, "t1", json!({"type": "command", "id": "i4", "command": "true", "cwd": "/work", "output": null, "duration_ms": null, "exit_code": null, "source": "Agent", "status": "Unknown(7)"})),
                at(9, "t1", json!({"type": "file_change", "id": "i5", "status": "Completed", "changes": [
                    {"kind": "add", "to": null, "path": "a.txt", "diff": "+line"},
                    {"kind": "update", "to": "b.txt", "path": "a.txt", "diff": "+line"},
                    {"kind": "unknown", "to": null, "path": "a.txt", "diff": "+line"},
                ]})),
                untyped(11, "t1", json!("command_unparsed")),
                untyped(13, "t1", json!("mcp")),
                untyped(15, "t1", json!("compaction")),
                untyped(17, "t2", json!("user_message_unparsed")),
                untyped(19, "t2", json!("web_search")),
                untyped(21, "t2", Value::Null),
                at(23, "t9", json!({"type": "assistant", "id": "i9", "text": "Done.", "phase": "FinalAnswer"})),
            ],
        })
    );
    assert_eq!(
        read.opaque_tools(THREAD).unwrap(),
        json!({
            "schema": "codex-cloud-opaque-tools/1",
            "provider": "codex",
            "session_id": THREAD,
            "version": "rust-v0.180.0",
            "history_length": 12,
            "items": [
                {"turn_id": "t1", "ordinal": 6, "category": "mcp", "started_at_ms": 13, "completed_at_ms": 14, "bytes": tool.len(), "provider_tool_base64": STANDARD.encode(&tool)},
                {"turn_id": "t2", "ordinal": 9, "category": "web_search", "started_at_ms": 19, "completed_at_ms": 20, "bytes": 6, "provider_tool_base64": STANDARD.encode("search")},
            ],
        })
    );
    assert_eq!(
        read.report(),
        json!({"outcome": "read", "turns": 2, "items": 12, "tools": 2, "running": false, "questions": 1, "error_details": 1, "unlisted": 1})
    );

    // Two kinds of request, each for exactly this thread, from the oldest entry on.
    let turns = |cursor: Vec<u8>| [data(1, THREAD), cursor, number(3, 50), number(4, 1)].concat();
    let items = |cursor: Vec<u8>| [data(1, THREAD), cursor, number(4, 50), number(5, 1)].concat();
    let turn_pages = || {
        [
            ("ListTurns".to_owned(), turns(vec![])),
            ("ListTurns".to_owned(), turns(data(2, "second"))),
        ]
    };
    let item_pages = [
        ("ListItems".to_owned(), items(vec![])),
        ("ListItems".to_owned(), items(data(3, "middle"))),
    ];
    let expected: Vec<_> = turn_pages()
        .into_iter()
        .chain(item_pages)
        .chain(turn_pages())
        .collect();
    assert_eq!(*requests.lock().unwrap(), expected);
}

#[tokio::test]
async fn a_thread_that_moved_during_the_read_is_running() {
    let reply = || page(&[entry("t1", assistant("i1", "Working"), [1, 2])], None);
    for (before, after) in [
        (vec![turn("t1", IN_PROGRESS)], vec![turn("t1", IN_PROGRESS)]),
        // It ended after its last entry was read, which can be one too early.
        (vec![turn("t1", IN_PROGRESS)], vec![turn("t1", COMPLETED)]),
        (
            vec![turn("t1", COMPLETED)],
            vec![turn("t1", COMPLETED), turn("t2", COMPLETED)],
        ),
    ] {
        let status = if after == [turn("t1", IN_PROGRESS)] {
            "InProgress"
        } else {
            "Completed"
        };
        let (client, _) = provider(vec![page(&before, None), reply(), page(&after, None)]).await;
        let read = read(&client, THREAD).await.unwrap();
        assert!(read.running);
        assert_eq!(read.turns.len(), after.len());
        assert_eq!(read.turns[0]["status"], status);
        // The history itself has only the provider's records.
        assert!(read.history(THREAD).get("running").is_none());
        assert!(read.opaque_tools(THREAD).is_none());
    }
}

#[tokio::test]
async fn an_incomplete_reading_is_no_history() {
    let turns = || page(&[turn("t1", COMPLETED)], None);
    let reply = |next| page(&[entry("t1", assistant("i1", "Done"), [1, 2])], next);
    assert_eq!(
        stopped(vec![turns(), page(&[], None)]).await,
        Stop::Thread("no_history")
    );
    assert_eq!(
        stopped(vec![
            turns(),
            reply(Some("a")),
            reply(Some("b")),
            reply(Some("a"))
        ])
        .await,
        Stop::Thread("repeated_page")
    );
    // An agent message without its text, and a page that is no message at all.
    let broken = page(&[entry("t1", data(3, data(2, "i1")), [1, 2])], None);
    assert_eq!(
        stopped(vec![turns(), broken]).await,
        Stop::Thread("unreadable_page")
    );
    assert_eq!(
        stopped(vec![answer(&[10, 127])]).await,
        Stop::Thread("unreadable_page")
    );

    let (client, _) = provider(vec![reply(Some("a")), reply(Some("b"))]).await;
    let ask = |page| {
        let request = ListItemsRequest {
            thread_id: THREAD.to_owned(),
            turn_id: None,
            page,
        };
        let client = &client;
        async move { client.list_items(&request).await }
    };
    let mut rows = Vec::new();
    let mut budget = PAGE_BYTES;
    let result = pages(/*limit*/ 1, &mut budget, &mut rows, &ask).await;
    assert_eq!(result, Err(Stop::Thread("too_many_pages")));
    assert!(budget < PAGE_BYTES);
    let result = pages(/*limit*/ 1, /*budget*/ &mut 10, &mut rows, &ask).await;
    assert_eq!(result, Err(Stop::Thread("too_large")));
}

#[tokio::test]
async fn a_refusal_of_the_login_stops_every_thread() {
    let said = "private text of the provider";
    for (status, expected) in [
        (Status::not_found(said), Stop::Thread("not_found")),
        (
            Status::invalid_argument(said),
            Stop::Thread("request_refused"),
        ),
        (
            Status::permission_denied(said),
            Stop::Reader("access_refused", Some(7)),
        ),
        (
            Status::resource_exhausted(said),
            Stop::Reader("rate_limited", Some(8)),
        ),
        (
            Status::unauthenticated(said),
            Stop::Reader("signed_out", Some(16)),
        ),
        (
            Status::unavailable(said),
            Stop::Reader("unavailable", Some(14)),
        ),
        (
            Status::data_loss(said),
            Stop::Reader("provider_error", Some(15)),
        ),
    ] {
        let stop = stopped(vec![status.into_http()]).await;
        assert_eq!(stop, expected);
        assert!(!stop.report().to_string().contains("private"));
    }
    for (status, expected) in [
        (401, Stop::Reader("signed_out", Some(16))),
        (403, Stop::Reader("access_refused", Some(7))),
        (429, Stop::Reader("unavailable", Some(14))),
    ] {
        let refusal = http::Response::builder()
            .status(status)
            .body(Body::empty())
            .unwrap();
        assert_eq!(stopped(vec![refusal]).await, expected);
    }

    let closed = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let origin = format!("http://{}", closed.local_addr().unwrap());
    drop(closed);
    let stop = read(&client(&origin), THREAD)
        .await
        .map(|_| ())
        .unwrap_err();
    assert_eq!(stop, Stop::Reader("no_connection", None));
}
