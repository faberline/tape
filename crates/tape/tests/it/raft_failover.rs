//! Live 3-node `kill -9` failover (#1327): three real `tape` OS processes,
//! not in-process task aborts (`raft_cluster` covers the
//! in-process shape). This is the requirement's load-bearing proof: a real
//! process crash of the raft leader must not lose any event a client was
//! already told was committed.

use std::net::TcpListener;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use anyhow::Context;
use futures::{StreamExt, TryStreamExt};
use tape_shared_kernel::TapeEvent;

// Each observed state transition receives this budget when its wait starts.
// Never pass an earlier phase's deadline into a later health, election, or
// replication wait: that would make a slow earlier phase hide the later one.
const PHASE_BUDGET: Duration = Duration::from_secs(12);
pub(crate) const REQUEST_BUDGET: Duration = Duration::from_secs(12);
const POLL_INTERVAL: Duration = Duration::from_millis(100);
const REPLAY_POLL_INTERVAL: Duration = Duration::from_millis(200);

pub(crate) struct Node {
    pub(crate) child: Child,
    bind: String,
}

impl Node {
    pub(crate) fn base_url(&self) -> String {
        format!("http://{}", self.bind)
    }
}

impl Drop for Node {
    fn drop(&mut self) {
        // Best-effort cleanup for whichever nodes the test didn't already
        // kill -9 itself.
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Bind an ephemeral port and immediately release it for the child process
/// to rebind -- a small, accepted race in this style of subprocess test.
pub(crate) fn free_addr() -> String {
    let l = TcpListener::bind("127.0.0.1:0").unwrap();
    format!("{}", l.local_addr().unwrap())
}

fn spawn_node(id: u32, bind: &str, data_dir: &std::path::Path, peers_csv: &str) -> Node {
    spawn_node_with(id, bind, data_dir, peers_csv, |_| {})
}

/// [`spawn_node`] with a hook to add flags, environment or output
/// redirection to the child before it starts.
pub(crate) fn spawn_node_with(
    id: u32,
    bind: &str,
    data_dir: &std::path::Path,
    peers_csv: &str,
    configure: impl FnOnce(&mut Command),
) -> Node {
    spawn_node_from(
        std::path::Path::new(env!("CARGO_BIN_EXE_tape")),
        id,
        bind,
        data_dir,
        peers_csv,
        configure,
    )
}

/// [`spawn_node_with`] for a `tape` binary at `program`, such as a previous
/// release. The environment and arguments are the same as for this build.
pub(crate) fn spawn_node_from(
    program: &std::path::Path,
    id: u32,
    bind: &str,
    data_dir: &std::path::Path,
    peers_csv: &str,
    configure: impl FnOnce(&mut Command),
) -> Node {
    let child_log = std::env::var("TAPE_CHILD_RUST_LOG").unwrap_or_else(|_| "warn".into());
    let stderr = if std::env::var_os("TAPE_TEST_LOG").is_some() {
        Stdio::inherit()
    } else {
        Stdio::null()
    };
    let mut command = Command::new(program);
    command
        .arg("serve")
        .arg("--bind")
        .arg(bind)
        .arg("--data-dir")
        .arg(data_dir)
        .env("REPLICAS_PER_SHARD", "3")
        .env("SHARD_COUNT", "1")
        .env("VOTER_COUNT", "3")
        .env("POD_NAME", format!("tape-{id}"))
        .env("TAPE_PEER_SERVICE", "tape")
        .env("TAPE_PEERS", peers_csv)
        .env("TAPE_AUTH", "off")
        .env("RUST_LOG", child_log)
        .stdout(Stdio::null())
        .stderr(stderr);
    configure(&mut command);
    let child = command.spawn().expect("spawn tape serve subprocess");
    Node {
        child,
        bind: bind.to_string(),
    }
}

fn phase_deadline() -> Instant {
    Instant::now() + PHASE_BUDGET
}

pub(crate) async fn wait_healthy(client: &reqwest::Client, base: &str, phase: &str) {
    let deadline = phase_deadline();
    loop {
        let last_status = match client.get(format!("{base}/healthz")).send().await {
            Ok(resp) if resp.status().is_success() => return,
            Ok(resp) => resp.status().to_string(),
            Err(error) => format!("request error: {error}"),
        };
        assert!(
            Instant::now() < deadline,
            "{phase}: {base} never became healthy; last_status={}",
            last_status,
        );
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

async fn is_leader(client: &reqwest::Client, base: &str) -> bool {
    let Ok(resp) = client.get(format!("{base}/raftz")).send().await else {
        return false;
    };
    let Ok(body) = resp.json::<serde_json::Value>().await else {
        return false;
    };
    body["is_leader"].as_bool().unwrap_or(false)
}

/// One observation rejects a split-brain sample (more than one leader). The
/// caller requires three identical whole-cluster observations before it uses
/// a leader as a routing target.
async fn observed_leader<'a>(client: &reqwest::Client, bases: &[&'a str]) -> Option<&'a str> {
    let mut leader = None;
    for base in bases {
        if is_leader(client, base).await {
            if leader.is_some() {
                return None;
            }
            leader = Some(*base);
        }
    }
    leader
}

pub(crate) async fn wait_leader<'a>(
    client: &reqwest::Client,
    bases: &[&'a str],
    phase: &str,
) -> &'a str {
    let deadline = phase_deadline();
    let mut stable = None;
    let mut samples = 0;
    loop {
        match observed_leader(client, bases).await {
            Some(base) if stable == Some(base) => samples += 1,
            Some(base) => {
                stable = Some(base);
                samples = 1;
            }
            None => {
                stable = None;
                samples = 0;
            }
        }
        if samples >= 3 {
            return stable.expect("a stable leader has a base URL");
        }
        assert!(
            Instant::now() < deadline,
            "{phase}: no stable leader after {samples} consecutive samples; last_observed={stable:?}; candidates={bases:?}",
        );
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

pub(crate) async fn append(client: &reqwest::Client, base: &str, n: i64) -> reqwest::Response {
    client
        .post(format!("{base}/topics/orders/append"))
        .json(&serde_json::json!({ "payload": { "n": n } }))
        .send()
        .await
        .unwrap()
}

async fn replayed_ns(client: &reqwest::Client, base: &str) -> Result<Vec<i64>, String> {
    let resp = client
        .get(format!("{base}/topics/orders/replay"))
        .send()
        .await
        .map_err(|error| format!("replay request error: {error}"))?;
    let status = resp.status();
    if !status.is_success() {
        return Err(format!("replay status: {status}"));
    }
    let body: serde_json::Value = resp
        .json()
        .await
        .map_err(|error| format!("replay JSON error: {error}"))?;
    let events = body["events"]
        .as_array()
        .ok_or_else(|| "replay response has no events array".to_string())?;
    let mut seen_ids = std::collections::HashSet::new();
    for event in events {
        if let Some(id) = event.get("id").and_then(|v| v.as_str()) {
            if !seen_ids.insert(id) {
                return Err(format!("duplicate envelope event id observed: {id}"));
            }
        }
    }
    events
        .iter()
        .map(|event| {
            event["payload"]["n"]
                .as_i64()
                .ok_or_else(|| "replay event has no integer payload.n".to_string())
        })
        .collect()
}

fn event_diagnostic(events: &[i64]) -> String {
    let mut seen = std::collections::HashSet::new();
    let mut duplicates = Vec::new();
    for &id in events {
        if !seen.insert(id) {
            duplicates.push(id);
        }
    }
    format!(
        "observed_count={}, first={:?}, last={:?}, duplicates_count={}, duplicate_samples={:?}",
        events.len(),
        events.first(),
        events.last(),
        duplicates.len(),
        duplicates.iter().take(5).copied().collect::<Vec<_>>(),
    )
}

async fn capture_raft_diagnostic(
    client: &reqwest::Client,
    timed_out_base: &str,
    known_replicas: &[&str],
) -> String {
    let mut diagnostics = Vec::new();
    for &replica in known_replicas {
        let (applied_index, detail) = match client.get(format!("{replica}/raftz")).send().await {
            Ok(resp) => {
                let status = resp.status();
                match resp.text().await {
                    Ok(body) if status.is_success() => {
                        let applied_index = serde_json::from_str::<serde_json::Value>(&body)
                            .ok()
                            .and_then(|v| {
                                v.get("applied_index").and_then(|idx| {
                                    idx.as_u64()
                                        .or_else(|| idx.as_str().and_then(|s| s.parse().ok()))
                                })
                            });
                        (
                            applied_index,
                            format!("status={status}, body={}", body.trim()),
                        )
                    }
                    Ok(body) => (None, format!("status={status}, body={}", body.trim())),
                    Err(err) => (None, format!("status={status}, body_err={err}")),
                }
            }
            Err(err) => (None, format!("error={err}")),
        };
        diagnostics.push((replica.to_string(), applied_index, detail));
    }

    let timed_out_index = diagnostics
        .iter()
        .find(|(r, _, _)| r == timed_out_base)
        .and_then(|(_, idx, _)| *idx);

    let classification = if let Some(t_idx) = timed_out_index {
        let peer_lag = diagnostics.iter().any(|(r, idx, _)| {
            r != timed_out_base
                && match *idx {
                    Some(p_idx) => t_idx < p_idx,
                    None => false,
                }
        });
        if peer_lag {
            "applied-index lag"
        } else {
            let all_have_index =
                !diagnostics.is_empty() && diagnostics.iter().all(|(_, idx, _)| idx.is_some());
            let all_equal = all_have_index
                && diagnostics
                    .iter()
                    .all(|(_, idx, _)| *idx == timed_out_index);
            if all_equal {
                "state-machine replay mismatch"
            } else {
                "applied-index evidence unavailable"
            }
        }
    } else {
        "applied-index evidence unavailable"
    };

    let mut diag_parts = Vec::new();
    for (replica, idx, detail) in &diagnostics {
        let role = if replica == timed_out_base {
            "timed-out"
        } else {
            "peer"
        };
        let idx_repr = match idx {
            Some(i) => i.to_string(),
            None => "unavailable".to_string(),
        };
        diag_parts.push(format!(
            "replica={replica} role={role} applied_index={idx_repr} {detail}"
        ));
    }

    format!(
        "raft_diagnostic: classification={classification}; {}",
        diag_parts.join("; ")
    )
}

/// Poll one replica until it holds every expected event with exact count,
/// exact expected event set, and no duplicate event IDs. A replica starts
/// with its own budget, so an earlier replica's catch-up cannot spend time
/// from a later one.
pub(crate) async fn wait_replayed(
    client: &reqwest::Client,
    base: &str,
    known_replicas: &[&str],
    expected: &[i64],
    phase: &str,
) {
    let deadline = phase_deadline();
    let mut observed = Vec::new();
    let expected_set: std::collections::BTreeSet<i64> = expected.iter().copied().collect();
    loop {
        let last_error = match replayed_ns(client, base).await {
            Ok(events) => {
                let mut seen = std::collections::HashSet::new();
                let mut duplicates = Vec::new();
                for &id in &events {
                    if !seen.insert(id) {
                        duplicates.push(id);
                    }
                }
                let observed_set: std::collections::BTreeSet<i64> =
                    events.iter().copied().collect();
                let exact_count = events.len() == expected.len();
                let exact_set = observed_set == expected_set;
                let no_duplicates = duplicates.is_empty();

                observed = events;
                if exact_count && exact_set && no_duplicates {
                    return;
                }
                if !no_duplicates {
                    Some(format!("duplicate event IDs: {duplicates:?}"))
                } else if !exact_count {
                    Some(format!(
                        "count mismatch: observed={}, expected={}",
                        observed.len(),
                        expected.len()
                    ))
                } else {
                    let missing: Vec<i64> =
                        expected_set.difference(&observed_set).copied().collect();
                    Some(format!("missing expected event IDs: {missing:?}"))
                }
            }
            Err(error) => Some(error),
        };
        if Instant::now() >= deadline {
            let diagnostic = capture_raft_diagnostic(client, base, known_replicas).await;
            panic!(
                "{phase}: {base} did not converge; expected_count={}, {}, last_error={}; {diagnostic}",
                expected.len(),
                event_diagnostic(&observed),
                last_error.as_deref().unwrap_or("none"),
            );
        }
        tokio::time::sleep(REPLAY_POLL_INTERVAL).await;
    }
}

/// Kill the leader with SIGKILL (`kill -9`, not a graceful SIGTERM the
/// process could drain/checkpoint against) via the real `kill` system
/// command -- proving the durable applied-marker + journal-snapshot recovery
/// path (not a graceful-shutdown code path) is what protects committed data.
fn kill_9(pid: u32) {
    let status = Command::new("kill")
        .arg("-9")
        .arg(pid.to_string())
        .status()
        .expect("run kill -9");
    assert!(status.success(), "kill -9 {pid} failed to run");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn kill_9_leader_survivors_reelect_with_no_committed_event_loss() {
    let binds: Vec<String> = (0..3).map(|_| free_addr()).collect();
    let peers_csv = binds.join(",");
    let dirs: Vec<tempfile::TempDir> = (0..3).map(|_| tempfile::tempdir().unwrap()).collect();

    let mut nodes: Vec<Node> = (0..3u32)
        .map(|i| spawn_node(i, &binds[i as usize], dirs[i as usize].path(), &peers_csv))
        .collect();

    let client = reqwest::Client::builder()
        .timeout(REQUEST_BUDGET)
        .build()
        .unwrap();

    for n in &nodes {
        let base = n.base_url();
        wait_healthy(&client, &base, "pre-crash health").await;
    }

    let base_urls: Vec<String> = nodes.iter().map(Node::base_url).collect();
    let base_refs: Vec<&str> = base_urls.iter().map(String::as_str).collect();
    let leader_url = wait_leader(&client, &base_refs, "initial election")
        .await
        .to_string();

    // Commit two events through the leader before the crash.
    for n in [1, 2] {
        let resp = append(&client, &leader_url, n).await;
        assert!(resp.status().is_success(), "append {n} failed pre-crash");
    }

    // Find the leader's node so we can SIGKILL its actual OS process (not an
    // in-process task abort).
    let leader_idx = nodes
        .iter()
        .position(|n| n.base_url() == leader_url)
        .expect("leader is one of our nodes");
    let leader_pid = nodes[leader_idx].child.id();
    kill_9(leader_pid);
    // Reap so the OS doesn't hand back a lingering zombie status; the
    // process is already dead from SIGKILL, this just collects the exit.
    let _ = nodes[leader_idx].child.wait();

    let survivor_urls: Vec<String> = nodes
        .iter()
        .enumerate()
        .filter(|(i, _)| *i != leader_idx)
        .map(|(_, n)| n.base_url())
        .collect();
    let survivor_refs: Vec<&str> = survivor_urls.iter().map(String::as_str).collect();

    // Survivors still form a quorum (2 of 3 voters) and re-elect.
    let new_leader = wait_leader(&client, &survivor_refs, "post-kill re-election")
        .await
        .to_string();
    assert_ne!(new_leader, leader_url, "a survivor took over leadership");

    // The new leader keeps accepting appends post-crash.
    let resp = append(&client, &new_leader, 3).await;
    assert!(resp.status().is_success(), "append 3 failed post-crash");

    // No committed event loss: every survivor eventually replays all three
    // events, including the two committed before the crash.
    for base in &survivor_urls {
        wait_replayed(
            &client,
            base,
            &base_refs,
            &[1, 2, 3],
            "post-kill replication convergence",
        )
        .await;
    }

    // Clean up survivor processes; `Node::drop` also best-effort kills, but
    // reaping explicitly here avoids the test process outliving them.
    for (i, mut n) in nodes.into_iter().enumerate() {
        if i != leader_idx {
            let _ = n.child.kill();
            let _ = n.child.wait();
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn concurrent_ingress_across_all_replicas_commits_without_raft_timeouts() {
    const EVENTS: usize = 256;
    const CONCURRENCY: usize = 64;

    let binds: Vec<String> = (0..3).map(|_| free_addr()).collect();
    let peers_csv = binds.join(",");
    let dirs: Vec<tempfile::TempDir> = (0..3).map(|_| tempfile::tempdir().unwrap()).collect();
    let nodes: Vec<Node> = (0..3u32)
        .map(|i| {
            let log_path = dirs[i as usize].path().join("node.log");
            spawn_node_with(
                i,
                &binds[i as usize],
                dirs[i as usize].path(),
                &peers_csv,
                move |command| {
                    command.env("RUST_LOG", "warn,raft_runtime=info,tape_replication=info");
                    capture_node_log(command, &log_path);
                },
            )
        })
        .collect();
    let client = reqwest::Client::builder()
        .http2_prior_knowledge()
        .timeout(REQUEST_BUDGET)
        .build()
        .unwrap();

    for node in &nodes {
        let base = node.base_url();
        wait_healthy(&client, &base, "concurrent-ingress health").await;
    }
    let base_urls: Vec<String> = nodes.iter().map(Node::base_url).collect();
    let base_refs: Vec<&str> = base_urls.iter().map(String::as_str).collect();
    wait_leader(&client, &base_refs, "concurrent-ingress election").await;

    let writes = futures::stream::iter(0..EVENTS)
        .map(|n| {
            let client = client.clone();
            let base = base_urls[n % base_urls.len()].clone();
            async move {
                let response = append(&client, &base, n as i64).await;
                let status = response.status();
                if !status.is_success() {
                    let body = response.text().await.unwrap_or_default();
                    anyhow::bail!("append {n} via {base}: {status} {body}");
                }
                let event: TapeEvent = response
                    .json()
                    .await
                    .with_context(|| format!("append {n} via {base}: decode TapeEvent"))?;
                anyhow::ensure!(
                    event.payload.get("n").and_then(serde_json::Value::as_i64) == Some(n as i64),
                    "append {n} via {base}: payload.n mismatch, got {:?}",
                    event.payload,
                );
                Ok::<_, anyhow::Error>((n as i64, event))
            }
        })
        .buffer_unordered(CONCURRENCY)
        .try_collect::<Vec<_>>()
        .await;
    if let Err(error) = writes {
        for base in &base_urls {
            match replayed_ns(&client, base).await {
                Ok(events) => eprintln!(
                    "phase=concurrent-ingress append failure base={base} {}",
                    event_diagnostic(&events),
                ),
                Err(replay_error) => eprintln!(
                    "phase=concurrent-ingress append failure base={base} {} replay_error={replay_error}",
                    event_diagnostic(&[]),
                ),
            };
        }
        for (i, dir) in dirs.iter().enumerate() {
            eprintln!(
                "phase=concurrent-ingress node {i} log tail:\n{}",
                log_tail(&dir.path().join("node.log"), 120),
            );
        }
        print_raft_diagnostics(&dirs);
        panic!("phase=concurrent-ingress append failure: {error:#}");
    }

    let appended_events = writes.unwrap();
    assert_eq!(
        appended_events.len(),
        EVENTS,
        "must have received exactly {EVENTS} append responses",
    );
    let mut response_identities = std::collections::HashSet::new();
    for (n, event) in &appended_events {
        assert_eq!(
            event.payload.get("n").and_then(serde_json::Value::as_i64),
            Some(*n),
            "typed returned event payload must have submitted payload.n value",
        );
        let identity = (event.topic.clone(), event.offset);
        assert!(
            response_identities.insert(identity.clone()),
            "duplicate response event identity observed: {identity:?}",
        );
    }
    assert_eq!(
        response_identities.len(),
        EVENTS,
        "append responses must contain {EVENTS} distinct (topic, offset) identities",
    );

    let expected: Vec<i64> = (0..EVENTS).map(|event| event as i64).collect();
    for base in &base_urls {
        wait_replayed(
            &client,
            base,
            &base_refs,
            &expected,
            "concurrent-ingress replication convergence",
        )
        .await;

        let replayed = replayed_ns(&client, base)
            .await
            .expect("replay after convergence");
        assert_eq!(
            replayed.len(),
            expected.len(),
            "replica {base} must have exact event count",
        );
        let mut seen = std::collections::HashSet::new();
        for id in &replayed {
            assert!(
                seen.insert(*id),
                "replica {base} has duplicate event ID {id}",
            );
        }
        let replayed_set: std::collections::BTreeSet<i64> = replayed.into_iter().collect();
        let expected_set: std::collections::BTreeSet<i64> = expected.iter().copied().collect();
        assert_eq!(
            replayed_set, expected_set,
            "replica {base} must match exact expected event set",
        );
    }
    print_raft_diagnostics(&dirs);
}

/// Sends both stdout and stderr of a child to `path`, in the order written,
/// so a failed run can print the node's log.
fn capture_node_log(command: &mut Command, path: &std::path::Path) {
    let file = std::fs::File::create(path).unwrap();
    command.stdout(Stdio::from(file.try_clone().unwrap()));
    command.stderr(Stdio::from(file));
}

#[test]
fn capture_node_log_keeps_stdout_and_stderr() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("node.log");
    let mut command = Command::new("sh");
    command
        .arg("-c")
        .arg("echo from-stdout; echo from-stderr >&2");
    capture_node_log(&mut command, &path);
    command.status().unwrap();
    let log = std::fs::read_to_string(&path).unwrap();
    assert!(
        log.lines().any(|line| line == "from-stdout"),
        "stdout line missing from node log: {log}"
    );
    assert!(
        log.lines().any(|line| line == "from-stderr"),
        "stderr line missing from node log: {log}"
    );
}

/// Last `lines` lines of a node log, or a note that the file cannot be read.
fn log_tail(path: &std::path::Path, lines: usize) -> String {
    match std::fs::read_to_string(path) {
        Ok(text) => {
            let all: Vec<&str> = text.lines().collect();
            let start = all.len().saturating_sub(lines);
            all[start..].join("\n")
        }
        Err(error) => format!("log unreadable: {error}"),
    }
}

/// Lines of a node log that show raft slow saves, late ticks, node lock
/// waits, elections or terms, each prefixed with the node index.
fn raft_diagnostic_lines(log: &str, node: usize) -> Vec<String> {
    const MARKS: [&str; 5] = [
        "raft: slow save",
        "raft: tick task woke late",
        "raft: tick waited for the node lock",
        "election",
        "term",
    ];
    log.lines()
        .filter(|line| {
            let lower = line.to_lowercase();
            MARKS.iter().any(|mark| lower.contains(mark))
        })
        .map(|line| format!("node {node}: {line}"))
        .collect()
}

/// Writes the raft diagnostic lines of every node log to the real stderr.
/// `eprintln!` is captured by the test harness for a passing test, so this
/// writes to `std::io::stderr()` directly.
fn print_raft_diagnostics(dirs: &[tempfile::TempDir]) {
    use std::io::Write;
    let mut err = std::io::stderr().lock();
    for (i, dir) in dirs.iter().enumerate() {
        match std::fs::read_to_string(dir.path().join("node.log")) {
            Ok(text) => {
                let _ = writeln!(err, "phase=concurrent-ingress raft diagnostics node {i}");
                for line in raft_diagnostic_lines(&text, i) {
                    let _ = writeln!(err, "{line}");
                }
            }
            Err(error) => {
                let _ = writeln!(
                    err,
                    "phase=concurrent-ingress raft diagnostics node {i}: log unreadable: {error}"
                );
            }
        }
    }
}

#[test]
fn log_tail_returns_last_lines_and_reports_missing_file() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("node.log");
    let content: String = (0..300).map(|n| format!("line {n}\n")).collect();
    std::fs::write(&path, content).unwrap();

    let tail = log_tail(&path, 120);
    let lines: Vec<&str> = tail.lines().collect();
    assert_eq!(lines.len(), 120, "tail must have exactly 120 lines");
    assert_eq!(lines[0], "line 180");
    assert_eq!(lines[119], "line 299");

    let missing = log_tail(&dir.path().join("missing.log"), 120);
    assert!(
        missing.contains("unreadable"),
        "missing file must be reported: {missing}"
    );
}

#[test]
fn raft_diagnostic_lines_keeps_only_raft_slow_tick_election_and_term_lines() {
    let log = [
        "INFO raft: slow save save_ms=51",
        "INFO unrelated line",
        "WARN raft: tick task woke late wait_ms=300",
        "INFO raft: tick waited for the node lock wait_ms=12",
        "INFO Election started",
        "INFO entered new TERM 7",
    ]
    .join("\n");
    let lines = raft_diagnostic_lines(&log, 2);
    assert_eq!(
        lines,
        vec![
            "node 2: INFO raft: slow save save_ms=51".to_string(),
            "node 2: WARN raft: tick task woke late wait_ms=300".to_string(),
            "node 2: INFO raft: tick waited for the node lock wait_ms=12".to_string(),
            "node 2: INFO Election started".to_string(),
            "node 2: INFO entered new TERM 7".to_string(),
        ],
    );
}

#[test]
fn raft_diagnostic_lines_returns_nothing_for_a_quiet_log() {
    let lines = raft_diagnostic_lines("INFO started\nINFO ready", 0);
    assert!(lines.is_empty(), "quiet log must give no lines: {lines:?}");
}
