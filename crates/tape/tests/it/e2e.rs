//! End-to-end suites (faberline/aw docs/standards/rust-tests.md): each module
//! is one suite that talks to a tape running somewhere else, at
//! `E2E_ENDPOINT`. Every test is `#[ignore]`, so plain `cargo test` needs no
//! cluster; a suite runs with `--ignored --test-threads=1 e2e::<suite>::`.
//!
//! On Faberline's shared GKE test cluster the test Job in
//! `k8s/gke-test-job/<suite>/` runs this binary next to the deploy of
//! `k8s/overlays/gke-test` (`.github/workflows/gke-test.yml`). Cluster actions
//! are `kubectl` calls in the Job's namespace; every check is here in Rust,
//! and each step prints one `E2E_EVIDENCE {json}` line to stdout.
//!
//! The suite `image` is the one exception (rust-tests.md rule 6): it starts
//! the image under test with `docker` on the runner, from
//! `E2E_STANDALONE_IMAGE`, for the architecture GKE does not run.

mod image;
mod operator_diskfull;
mod operator_ha;
mod operator_nodeloss;
mod operator_partition;
mod operator_recovery;
mod operator_restore;
mod operator_rollback;
mod operator_soak;
mod operator_upgrade;

use std::process::Command;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

/// Base URL of the tape under test, without a trailing slash. A missing
/// endpoint fails the test: an e2e test never passes or skips in silence.
pub(crate) fn endpoint() -> String {
    let endpoint = required_env("E2E_ENDPOINT");
    endpoint.trim_end_matches('/').to_owned()
}

/// A variable the run must set; a missing or empty one fails the test.
pub(crate) fn required_env(name: &str) -> String {
    match std::env::var(name) {
        Ok(value) if !value.trim().is_empty() => value.trim().to_owned(),
        _ => panic!("{name} is not set; the e2e suites run from the GKE test Job, which sets it"),
    }
}

/// Prints one evidence line. `detail` is merged into the line's object.
pub(crate) fn evidence(suite: &str, step: &str, detail: Value) {
    let mut line = json!({ "suite": suite, "step": step, "ok": true });
    if let (Some(line), Value::Object(detail)) = (line.as_object_mut(), detail) {
        line.extend(detail);
    }
    println!("E2E_EVIDENCE {line}");
}

/// The 12 fields of the GKE release receipt. Each field names one step of a
/// suite that proves it; the receipt is built from the `receipt_field` key of
/// the `E2E_EVIDENCE` lines.
pub(crate) const RECEIPT_FIELDS: [&str; 12] = [
    "operator_reconcile_1x1",
    "append_replay_lifecycle",
    "subscription_pull_ack_cursor",
    "subscription_lag_gauge",
    "pod_restart_data_retention",
    "gcs_backup",
    "cold_restore_from_backup",
    "bootstrap_seed_uri_restart",
    "seed_cleared_rolling_restart_retention",
    "topology_1_to_3",
    "raft_failover",
    "post_failover_write_committed",
];

/// [`evidence`] for one receipt field: the line also carries
/// `"receipt_field": field`. Panics when `field` is not one of
/// [`RECEIPT_FIELDS`], so a typo fails the run instead of a receipt.
pub(crate) fn receipt_evidence(suite: &str, step: &str, field: &str, detail: Value) {
    assert!(
        RECEIPT_FIELDS.contains(&field),
        "receipt_evidence: {field} is not a receipt field"
    );
    let mut detail = match detail {
        Value::Object(detail) => detail,
        other => panic!("receipt_evidence {field}: detail must be an object, got {other}"),
    };
    detail.insert("receipt_field".to_owned(), json!(field));
    evidence(suite, step, Value::Object(detail));
}

/// Runs `kubectl -n $NAMESPACE <args>` and returns its stdout, or its stderr
/// as the error.
pub(crate) fn try_kubectl(args: &[&str]) -> Result<String, String> {
    let namespace = required_env("NAMESPACE");
    let output = Command::new("kubectl")
        .arg("-n")
        .arg(&namespace)
        .args(args)
        .output()
        .unwrap_or_else(|err| panic!("cannot start kubectl: {err}"));
    if output.status.success() {
        Ok(String::from_utf8_lossy(&output.stdout).into_owned())
    } else {
        Err(String::from_utf8_lossy(&output.stderr).trim().to_owned())
    }
}

/// [`try_kubectl`] that fails the test on a kubectl error.
pub(crate) fn kubectl(args: &[&str]) -> String {
    try_kubectl(args).unwrap_or_else(|err| panic!("kubectl {}: {err}", args.join(" ")))
}

/// `kubectl get ... -o json`, parsed.
pub(crate) fn kubectl_json(args: &[&str]) -> Value {
    let mut args = args.to_vec();
    args.extend(["-o", "json"]);
    let out = kubectl(&args);
    serde_json::from_str(&out)
        .unwrap_or_else(|err| panic!("kubectl {}: not JSON: {err}", args.join(" ")))
}

/// Polls `probe` every 2 seconds until it returns `Some`, and fails the test
/// with `what` after `timeout`. `probe` also returns the last state it saw,
/// for the failure message.
pub(crate) fn wait_for<T>(
    what: &str,
    timeout: Duration,
    mut probe: impl FnMut() -> Result<T, String>,
) -> T {
    let deadline = Instant::now() + timeout;
    loop {
        match probe() {
            Ok(value) => return value,
            Err(last) if Instant::now() >= deadline => {
                panic!("{what}: not reached within {timeout:?}; last saw: {last}")
            }
            Err(_) => std::thread::sleep(Duration::from_secs(2)),
        }
    }
}

/// The identity the run expects, from the ConfigMap `gke-test-env`.
pub(crate) struct Expected {
    /// Version `tape --version` reports, for example `0.6.0`.
    pub(crate) version: String,
    /// The commit the image was built from: 8 to 40 lowercase hex.
    pub(crate) git_sha: String,
    /// `ghcr.io/faberline/tape@sha256:<root index digest>`.
    pub(crate) image: String,
    /// `sha256:` digest of the image index itself.
    pub(crate) root_digest: String,
    /// `sha256:` digest of the linux/amd64 child of the index.
    pub(crate) runtime_digest: String,
}

impl Expected {
    pub(crate) fn from_env() -> Self {
        let version = required_env("E2E_EXPECTED_VERSION");
        let git_sha = required_env("E2E_EXPECTED_GIT_SHA");
        let image = required_env("E2E_EXPECTED_IMAGE");
        let runtime_digest = required_env("E2E_EXPECTED_RUNTIME_DIGEST");
        assert!(
            is_sha(&git_sha),
            "E2E_EXPECTED_GIT_SHA must be 8 to 40 lowercase hex, got {git_sha}"
        );
        let root_digest = image
            .strip_prefix("ghcr.io/faberline/tape@")
            .filter(|digest| is_digest(digest))
            .unwrap_or_else(|| {
                panic!("E2E_EXPECTED_IMAGE must be ghcr.io/faberline/tape@sha256:<64 hex>, got {image}")
            })
            .to_owned();
        assert!(
            is_digest(&runtime_digest),
            "E2E_EXPECTED_RUNTIME_DIGEST must be sha256:<64 hex>, got {runtime_digest}"
        );
        assert_ne!(
            runtime_digest, root_digest,
            "the runtime child digest must differ from the root index digest"
        );
        Self {
            version,
            git_sha,
            image,
            root_digest,
            runtime_digest,
        }
    }

    /// Whether a container status `imageID` binds this image: its digest is
    /// the root index or the platform child.
    pub(crate) fn binds(&self, image_id: &str) -> bool {
        image_digest(image_id)
            .is_some_and(|digest| digest == self.root_digest || digest == self.runtime_digest)
    }
}

/// Polls `{base}/healthz` every 2 seconds until it answers 2xx, and fails
/// the test after `timeout`.
pub(crate) async fn wait_healthy(http: &reqwest::Client, base: &str, timeout: Duration) {
    let deadline = tokio::time::Instant::now() + timeout;
    loop {
        let last = match http.get(format!("{base}/healthz")).send().await {
            Ok(response) if response.status().is_success() => return,
            Ok(response) => response.status().to_string(),
            Err(err) => err.to_string(),
        };
        assert!(
            tokio::time::Instant::now() < deadline,
            "{base}/healthz not healthy within {timeout:?}; last saw: {last}"
        );
        tokio::time::sleep(Duration::from_secs(2)).await;
    }
}

/// Reads `{base}/version` and checks that the running server is the build
/// under test: its version is the expected one, and its stamped git sha is
/// the expected commit. Returns the response for the evidence line.
pub(crate) async fn assert_version(
    http: &reqwest::Client,
    base: &str,
    expected: &Expected,
) -> Value {
    let response = http
        .get(format!("{base}/version"))
        .send()
        .await
        .unwrap_or_else(|err| panic!("GET {base}/version: {err}"));
    let status = response.status();
    let body: Value = response
        .json()
        .await
        .unwrap_or_else(|err| panic!("GET {base}/version: {err}"));
    assert!(status.is_success(), "GET {base}/version: {status} {body}");
    assert_eq!(
        body["version"],
        expected.version.as_str(),
        "{base}/version version: {body}"
    );
    let git_sha = body["git_sha"].as_str().unwrap_or_default();
    assert!(
        stamps(git_sha, &expected.git_sha),
        "{base}/version git_sha {git_sha:?} is not the commit {}: {body}",
        expected.git_sha
    );
    body
}

/// Whether a stamped `git_sha` names the commit `want`. Either side is the
/// short sha or the full one (`TAPE_SOURCE_REVISION`), so one is a prefix of
/// the other.
fn stamps(git_sha: &str, want: &str) -> bool {
    is_sha(git_sha) && is_sha(want) && (git_sha.starts_with(want) || want.starts_with(git_sha))
}

/// 8 to 40 lowercase hex: a short or a full git sha.
fn is_sha(value: &str) -> bool {
    (8..=40).contains(&value.len()) && is_lower_hex(value)
}

/// Appends `{"id": id}` to `topic` and checks the echoed payload.
pub(crate) async fn append(http: &reqwest::Client, base: &str, topic: &str, id: &str) {
    let response = http
        .post(format!("{base}/topics/{topic}/append"))
        .json(&json!({ "payload": { "id": id } }))
        .send()
        .await
        .unwrap_or_else(|err| panic!("append {id}: {err}"));
    let status = response.status();
    let body: Value = response
        .json()
        .await
        .unwrap_or_else(|err| panic!("append {id}: {err}"));
    assert!(status.is_success(), "append {id}: {status} {body}");
    assert_eq!(
        body["payload"]["id"], id,
        "append {id} echoes the payload: {body}"
    );
}

/// Replays `topic` from the start and checks the payload ids, in order.
pub(crate) async fn assert_replay(http: &reqwest::Client, base: &str, topic: &str, want: &[&str]) {
    let response = http
        .get(format!("{base}/topics/{topic}/replay"))
        .send()
        .await
        .unwrap_or_else(|err| panic!("replay: {err}"));
    let status = response.status();
    let body: Value = response
        .json()
        .await
        .unwrap_or_else(|err| panic!("replay: {err}"));
    assert!(status.is_success(), "replay: {status} {body}");
    let ids: Vec<&str> = body["events"]
        .as_array()
        .map(|all| {
            all.iter()
                .filter_map(|e| e["payload"]["id"].as_str())
                .collect()
        })
        .unwrap_or_default();
    assert_eq!(ids, want, "replay of {topic}: {body}");
}

/// The server bounds one replay to this many events (`docs/glossary.md`).
pub(crate) const REPLAY_PAGE: usize = 1_000;

/// Replays every event of `topic` in order and returns its payload ids.
/// The server bounds each replay to `REPLAY_PAGE` events, so this reads the
/// topic page by page, each page starting after the last offset of the one before.
pub(crate) async fn replay_all_ids(http: &reqwest::Client, base: &str, topic: &str) -> Vec<String> {
    let mut ids = Vec::new();
    let mut from: u64 = 0;
    loop {
        let response = http
            .get(format!(
                "{base}/topics/{topic}/replay?from_offset={from}&limit={REPLAY_PAGE}"
            ))
            .send()
            .await
            .unwrap_or_else(|err| panic!("replay {topic}: {err}"));
        let status = response.status();
        let body: Value = response
            .json()
            .await
            .unwrap_or_else(|err| panic!("replay {topic}: {err}"));
        assert!(status.is_success(), "replay {topic}: {status} {body}");
        let events = body["events"].as_array().cloned().unwrap_or_default();
        if events.is_empty() {
            return ids;
        }
        for event in &events {
            if let Some(id) = event["payload"]["id"].as_str() {
                ids.push(id.to_owned());
            }
        }
        let last = events.last().expect("page is not empty");
        let offset = last["offset"]
            .as_u64()
            .unwrap_or_else(|| panic!("replay {topic}: event without offset"));
        from = offset + 1;
    }
}

/// The pods of a `kubectl get pods -o json` list that are alive: not being
/// deleted, and not finished. A pod that a node shutdown ended stays in the
/// list with phase `Failed` and no `deletionTimestamp`, while its
/// controller already made the replacement.
fn live_pods(pods: &Value) -> Vec<&Value> {
    pods["items"]
        .as_array()
        .map(|all| {
            all.iter()
                .filter(|p| p["metadata"]["deletionTimestamp"].is_null())
                .filter(|p| !matches!(p["status"]["phase"].as_str(), Some("Failed" | "Succeeded")))
                .collect()
        })
        .unwrap_or_default()
}

/// Checks that exactly `want` live pods (not being deleted, not Failed or
/// Succeeded) match `label`, that each runs the expected image in `name`, and
/// that each runtime `imageID` binds it. Returns the image IDs.
pub(crate) fn assert_pods_run(
    expected: &Expected,
    label: &str,
    name: &str,
    want: u64,
) -> Vec<String> {
    let pods = kubectl_json(&["get", "pods", "-l", label]);
    let live = live_pods(&pods);
    assert_eq!(live.len() as u64, want, "pods with {label}");
    live.iter()
        .map(|pod| {
            let pod_name = pod["metadata"]["name"].as_str().unwrap_or_default();
            assert_eq!(
                container(&pod["spec"], name)["image"],
                expected.image.as_str(),
                "pod {pod_name} container {name} image"
            );
            let image_id = pod["status"]["containerStatuses"]
                .as_array()
                .and_then(|all| all.iter().find(|s| s["name"] == name))
                .and_then(|s| s["imageID"].as_str())
                .unwrap_or_default()
                .to_owned();
            assert!(
                expected.binds(&image_id),
                "pod {pod_name} container {name} runs imageID {image_id:?}, not {} or {}",
                expected.root_digest,
                expected.runtime_digest
            );
            image_id
        })
        .collect()
}

pub(crate) fn container<'a>(pod_spec: &'a Value, name: &str) -> &'a Value {
    pod_spec["containers"]
        .as_array()
        .and_then(|all| all.iter().find(|c| c["name"] == name))
        .unwrap_or_else(|| panic!("no container {name} in {pod_spec}"))
}

/// The `sha256:` digest of a container status `imageID`, in any of the forms
/// a runtime reports: `<repo>@sha256:…`, `docker-pullable://<repo>@sha256:…`,
/// or `containerd://sha256:…`.
pub(crate) fn image_digest(image_id: &str) -> Option<&str> {
    let digest = match image_id.rsplit_once('@') {
        Some((_, digest)) => digest,
        None => image_id
            .rsplit_once("://")
            .map_or(image_id, |(_, rest)| rest),
    };
    is_digest(digest).then_some(digest)
}

fn is_digest(value: &str) -> bool {
    value
        .strip_prefix("sha256:")
        .is_some_and(|hex| hex.len() == 64 && is_lower_hex(hex))
}

fn is_lower_hex(value: &str) -> bool {
    value
        .bytes()
        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

#[test]
fn image_digest_reads_every_runtime_form() {
    let digest = format!("sha256:{}", "a".repeat(64));
    for image_id in [
        format!("ghcr.io/faberline/tape@{digest}"),
        format!("docker-pullable://ghcr.io/faberline/tape@{digest}"),
        format!("containerd://{digest}"),
        digest.clone(),
    ] {
        assert_eq!(image_digest(&image_id), Some(digest.as_str()), "{image_id}");
    }
    assert_eq!(image_digest("ghcr.io/faberline/tape:0.6.0"), None);
    assert_eq!(image_digest("sha256:ABC"), None);
}

#[test]
fn stamps_accepts_the_short_and_the_full_sha() {
    let full = "0123456789abcdef0123456789abcdef01234567";
    assert!(stamps(&full[..8], "01234567"));
    assert!(stamps(full, "01234567"));
    assert!(stamps(&full[..8], full));
    assert!(stamps(full, full));
    assert!(!stamps("unknown", "01234567"));
    assert!(!stamps("0123456", "0123456"));
    assert!(!stamps("89abcdef", "01234567"));
    assert!(!stamps("0123456789ABCDEF", "01234567"));
    assert!(!stamps("89abcdef", full));
}

/// A pod object for the live-pod filter tests: a name, a phase and an
/// optional `deletionTimestamp`.
fn filter_pod(name: &str, phase: &str, deleting: bool) -> Value {
    let mut meta = json!({ "name": name });
    if deleting {
        meta["deletionTimestamp"] = json!("2026-12-08T00:00:00Z");
    }
    json!({ "metadata": meta, "status": { "phase": phase } })
}

/// The names of the live pods of a list of pod objects, in order.
fn live_names(items: Vec<Value>) -> Vec<String> {
    let list = json!({ "items": items });
    live_pods(&list)
        .iter()
        .map(|p| p["metadata"]["name"].as_str().unwrap().to_owned())
        .collect()
}

#[test]
fn live_pods_drops_a_failed_pod() {
    // A pod that a node shutdown ended: phase Failed, no deletionTimestamp.
    let got = live_names(vec![
        filter_pod("a", "Running", false),
        filter_pod("b", "Failed", false),
        filter_pod("c", "Running", false),
    ]);
    assert_eq!(got, ["a", "c"]);
}

#[test]
fn live_pods_drops_a_succeeded_pod() {
    let got = live_names(vec![
        filter_pod("a", "Running", false),
        filter_pod("b", "Succeeded", false),
    ]);
    assert_eq!(got, ["a"]);
}

#[test]
fn live_pods_drops_a_pod_being_deleted() {
    let got = live_names(vec![
        filter_pod("a", "Running", false),
        filter_pod("b", "Running", true),
    ]);
    assert_eq!(got, ["a"]);
}

#[test]
fn live_pods_keeps_pending_and_running() {
    let got = live_names(vec![
        filter_pod("a", "Pending", false),
        filter_pod("b", "Running", false),
    ]);
    assert_eq!(got, ["a", "b"]);
}

#[test]
fn live_pods_of_an_empty_list() {
    assert!(live_pods(&json!({})).is_empty());
    assert!(live_pods(&json!({ "items": [] })).is_empty());
}

#[cfg(test)]
mod tests {
    use std::net::SocketAddr;

    use tape::http::{router, AppState};
    use tape_shared_kernel::TapeJournal;

    use super::{append, replay_all_ids, REPLAY_PAGE};

    /// Starts the HTTP app on a loopback port and returns its base URL.
    async fn start_server() -> String {
        let state = AppState::new(TapeJournal::default(), None, 8 * 1024 * 1024);
        let app = router(state);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr: SocketAddr = listener.local_addr().unwrap();
        tokio::spawn(service_http::serve(
            listener,
            app,
            std::future::pending::<()>(),
        ));
        format!("http://{addr}")
    }

    fn test_id(n: usize) -> String {
        format!("t-{n:04}")
    }

    /// Appends `count` ids `t-0001`, `t-0002`, ... to `topic` and returns them.
    async fn append_ids(
        http: &reqwest::Client,
        base: &str,
        topic: &str,
        count: usize,
    ) -> Vec<String> {
        let mut ids = Vec::with_capacity(count);
        for n in 1..=count {
            let id = test_id(n);
            append(http, base, topic, &id).await;
            ids.push(id);
        }
        ids
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn replay_all_ids_reads_every_page() {
        let base = start_server().await;
        let http = reqwest::Client::new();
        let want = append_ids(&http, &base, "paging", 2_500).await;
        let got = replay_all_ids(&http, &base, "paging").await;
        assert_eq!(got.len(), 2_500);
        assert_eq!(got, want);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn replay_all_ids_handles_an_exact_page() {
        let base = start_server().await;
        let http = reqwest::Client::new();
        let want = append_ids(&http, &base, "exact", REPLAY_PAGE).await;
        let got = replay_all_ids(&http, &base, "exact").await;
        assert_eq!(got, want);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn replay_all_ids_returns_nothing_for_an_empty_topic() {
        let base = start_server().await;
        let http = reqwest::Client::new();
        let got = replay_all_ids(&http, &base, "empty").await;
        assert_eq!(got, Vec::<String>::new());
    }
}

/// The offline proof of the release receipt's 12 fields (tape#293). Each
/// field is printed by one step of a suite as `"receipt_field":"<field>"`.
/// These tests read the suite sources; no cluster runs.
#[cfg(test)]
mod receipt_fields {
    use super::{receipt_evidence, RECEIPT_FIELDS};
    use serde_json::json;

    /// The sources of the four suites and of the submodules of `operator_ha`,
    /// the files that may hold a receipt step.
    fn suite_sources() -> String {
        [
            include_str!("e2e/operator_recovery.rs"),
            include_str!("e2e/operator_ha.rs"),
            include_str!("e2e/operator_ha/drain.rs"),
            include_str!("e2e/operator_ha/leader.rs"),
            include_str!("e2e/operator_ha/raft.rs"),
            include_str!("e2e/operator_ha/watch.rs"),
            include_str!("e2e/operator_restore.rs"),
            include_str!("e2e/operator_upgrade.rs"),
        ]
        .join("\n")
    }

    #[test]
    fn receipt_has_twelve_distinct_fields() {
        assert_eq!(RECEIPT_FIELDS.len(), 12);
        let mut names = RECEIPT_FIELDS.to_vec();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), 12, "duplicate receipt field in RECEIPT_FIELDS");
    }

    #[test]
    fn every_receipt_field_is_proved_exactly_once() {
        let sources = suite_sources();
        for name in RECEIPT_FIELDS {
            let quoted = format!("\"{name}\"");
            let count = sources.matches(&quoted).count();
            assert_eq!(
                count, 1,
                "receipt field {name} must appear exactly once in the suite sources, found {count}"
            );
        }
    }

    #[test]
    #[should_panic(expected = "not_a_field")]
    fn receipt_evidence_refuses_an_unknown_field() {
        receipt_evidence("s", "x", "not_a_field", json!({}));
    }

    #[test]
    fn no_receipt_evidence_names_a_bucket() {
        let sources = suite_sources();
        for call in sources.split("receipt_evidence(").skip(1) {
            let body = call.split(");").next().unwrap_or_default();
            for banned in ["bucket", "\"seed\"", "gs://"] {
                assert!(
                    !body.contains(banned),
                    "a receipt_evidence call names a bucket or seed ({banned}): {body}"
                );
            }
        }
    }
}
