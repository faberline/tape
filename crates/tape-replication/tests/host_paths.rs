//! Single-node tests of the `TapeRaft` host paths that the crate's own unit
//! tests do not reach: each proposal wrapper, the read accessors, the
//! `Replicator` port, the quiesce and shutdown calls, the topology
//! constructor, and the non-UTF-8 data-dir refusal. Every test runs one
//! node alone, so no peer timing is involved.

use std::collections::HashMap;
use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use raft_runtime::{ClusterTopology, Index, Membership, NodeId};
use server_lifecycle::ShutdownDeadline;
use tape_replication::raft::TapeRaft;
use tape_shared_kernel::{Replicator, RetentionPolicy, TapeCommand, TapeJournal};

/// A fresh, empty directory under the system temp dir, unique per test name.
fn fresh_dir(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "tape-host-paths-{name}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn single_node_membership() -> Membership {
    Membership::new(vec![NodeId::new(0)], vec![])
}

fn spawn_single(dir: &Path) -> TapeRaft {
    let journal = Arc::new(Mutex::new(TapeJournal::default()));
    TapeRaft::spawn(
        journal,
        &dir.join("raft"),
        NodeId::new(0),
        single_node_membership(),
        HashMap::new(),
        TapeRaft::host_config(1024),
    )
    .unwrap()
}

async fn wait_leader(raft: &TapeRaft) {
    let deadline = Instant::now() + Duration::from_secs(8);
    while !raft.is_leader().await {
        assert!(
            Instant::now() < deadline,
            "single node never elected a leader"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

fn short_deadline() -> ShutdownDeadline {
    ShutdownDeadline::from_now(Duration::from_secs(5), Duration::ZERO).unwrap()
}

#[tokio::test]
async fn every_proposal_wrapper_commits_on_a_single_node() {
    let dir = fresh_dir("wrappers");
    let raft = spawn_single(&dir);
    wait_leader(&raft).await;

    let (index, outcome) = raft
        .propose_append("orders".into(), None, serde_json::json!({"n": 1}), 100)
        .await
        .unwrap();
    assert!(index >= Index::new(1));
    assert!(outcome.is_some(), "append outcome must be claimed");

    let (_, outcome) = raft
        .propose_subscription_create("orders".into(), "c1".into())
        .await
        .unwrap();
    assert!(outcome.is_some(), "subscription create outcome");

    let (_, outcome) = raft
        .propose_subscription_ack("orders".into(), "c1".into(), 0, None, 200)
        .await
        .unwrap();
    assert!(outcome.is_some(), "subscription ack outcome");

    let (_, outcome) = raft
        .propose_subscription_seek("orders".into(), "c1".into(), 0, 300)
        .await
        .unwrap();
    assert!(outcome.is_some(), "subscription seek outcome");

    let (_, outcome) = raft
        .propose_checkpoint("orders".into(), "c1".into(), 0, 400)
        .await
        .unwrap();
    assert!(outcome.is_some(), "checkpoint put outcome");

    let (_, outcome) = raft
        .propose_retention("orders".into(), RetentionPolicy::default(), 500)
        .await
        .unwrap();
    assert!(outcome.is_some(), "retention put outcome");

    let (_, outcome) = raft
        .propose_subscription_delete("orders".into(), "c1".into())
        .await
        .unwrap();
    assert!(outcome.is_some(), "subscription delete outcome");

    std::fs::remove_dir_all(&dir).ok();
}

#[tokio::test]
async fn read_accessors_and_replicator_port_report_the_committed_state() {
    let dir = fresh_dir("accessors");
    let raft = spawn_single(&dir);
    wait_leader(&raft).await;

    assert_eq!(raft.leader().await, Some(NodeId::new(0)));

    let (_, outcome) = raft
        .propose_append("orders".into(), None, serde_json::json!({"n": 1}), 100)
        .await
        .unwrap();
    assert!(outcome.is_some());

    // The journal handle the proposal wrote into.
    assert_eq!(raft.journal().lock().unwrap().end_offset("orders"), 1);
    assert!(raft.applied_index() >= Index::new(1));

    // The Replicator port: propose, applied index and snapshot.
    let via_port = Replicator::propose(
        &raft,
        TapeCommand::Append {
            topic: "orders".into(),
            key: None,
            payload: serde_json::json!({"n": 2}),
            timestamp_ms: 200,
            applied_at_ms: 200,
        },
    )
    .await
    .unwrap();
    assert!(via_port.is_some(), "port propose must claim the outcome");
    assert!(Replicator::applied_index(&raft) >= 2);
    let snapshot = Replicator::snapshot_bytes(&raft).unwrap();
    assert!(!snapshot.is_empty());
    assert_eq!(raft.snapshot_bytes().unwrap(), snapshot);

    std::fs::remove_dir_all(&dir).ok();
}

#[tokio::test]
async fn quiesced_node_refuses_new_proposals_and_reports_the_first_call_only() {
    let dir = fresh_dir("quiesce");
    let raft = spawn_single(&dir);
    wait_leader(&raft).await;

    assert!(raft.quiesce_proposals(), "first quiesce call takes effect");
    assert!(!raft.quiesce_proposals(), "a repeat call reports false");

    let refused = raft
        .propose_append("orders".into(), None, serde_json::json!({"n": 1}), 100)
        .await;
    assert!(refused.is_err(), "a quiesced node must refuse proposals");

    let port_refused = Replicator::propose(
        &raft,
        TapeCommand::Append {
            topic: "orders".into(),
            key: None,
            payload: serde_json::json!({"n": 2}),
            timestamp_ms: 200,
            applied_at_ms: 200,
        },
    )
    .await;
    assert!(
        port_refused.is_err(),
        "the Replicator port must map the refusal to an error"
    );

    // Build the router and drain the host: both must complete without error.
    let _router = raft.router();
    raft.shutdown().await.unwrap();

    std::fs::remove_dir_all(&dir).ok();
}

#[tokio::test]
async fn shutdown_within_a_deadline_returns_a_report() {
    let dir = fresh_dir("shutdown-within");
    let raft = spawn_single(&dir);
    wait_leader(&raft).await;

    let report = raft.shutdown_within(short_deadline()).await;
    // A second call joins the first one and returns without a hang.
    let _again = raft.shutdown_within(short_deadline()).await;
    let _ = report;

    std::fs::remove_dir_all(&dir).ok();
}

#[tokio::test]
async fn from_topology_spawns_under_the_data_dir_raft_folder() {
    let dir = fresh_dir("topology");
    let topo = ClusterTopology {
        node_id: NodeId::new(0),
        membership: single_node_membership(),
        peers: HashMap::new(),
        replicas_per_shard: 1,
        shard_index: 0,
    };
    let journal = Arc::new(Mutex::new(TapeJournal::default()));
    let raft = TapeRaft::from_topology(journal, &dir, &topo, TapeRaft::host_config(1024))
        .expect("topology spawn");
    wait_leader(&raft).await;
    assert!(
        dir.join("raft").is_dir(),
        "raft state lives under data_dir/raft"
    );

    std::fs::remove_dir_all(&dir).ok();
}

#[tokio::test]
async fn spawn_refuses_a_raft_dir_that_is_not_utf8() {
    let dir = fresh_dir("non-utf8");
    let bad = dir.join(OsStr::from_bytes(b"raft-\xff"));
    let journal = Arc::new(Mutex::new(TapeJournal::default()));
    let result = TapeRaft::spawn(
        journal,
        &bad,
        NodeId::new(0),
        single_node_membership(),
        HashMap::new(),
        TapeRaft::host_config(1024),
    );
    assert!(result.is_err(), "a non-UTF-8 raft dir must be refused");

    std::fs::remove_dir_all(&dir).ok();
}
