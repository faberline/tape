//! The opt-in `spec.backup` children: the backup ServiceAccount and the
//! scheduled `tape backup` CronJob.

use serde_json::{json, Value};
use service_k8s::render::{self, RenderCtx};

use super::super::crd::Tape;
use super::{backup_child, BACKUP_COMPONENT, CLIENT_PORT, PEER_TLS_DEFAULT_CSI_DRIVER};

/// The CSI volume that carries the admin token from a `SecretProviderClass`.
const BACKUP_TOKEN_VOLUME: &str = "tape-backup-token";
/// The directory the token file is mounted in; the file is `token` in it.
const BACKUP_TOKEN_MOUNT_DIR: &str = "/var/run/secrets/tape-backup";

/// A stable, per-instance identity for scheduled backup jobs (lumen's #808
/// pattern, adopted for #2574).
///
/// Rendered even when `spec.backup` is unset. The backup runner writes to a
/// cloud object store, so its ServiceAccount is the binding target for cloud
/// IAM — GKE Workload Identity annotates it, and the GCP acceptance harness
/// already pre-creates `<name>-backup` for exactly that
/// (`acceptance/gcp/scripts/render-manifests.sh`). An
/// identity that blinked in and out with the schedule would drop that binding
/// every time the policy was toggled off, so its lifecycle is deliberately
/// decoupled from the policy's. Like every other child it is owned by the
/// `Tape` CR and garbage collected with it; the cloud annotation is set by a
/// different field manager and survives reconcile.
///
/// It is emitted after the PDB so the workload ServiceAccount stays the first
/// `ServiceAccount` in the render order.
pub(super) fn backup_service_account(cx: &RenderCtx) -> Value {
    json!({
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": cx.meta(&backup_child(cx.name()), BACKUP_COMPONENT),
    })
}

/// The optional scheduled-backup CronJob (#2574): `tape backup` run on the
/// CR's schedule against this instance's own client Service.
///
/// Returns `None` when `spec.backup` is unset, which is the default — a CR
/// that declares no backup renders exactly the object set it rendered before
/// this field existed.
///
/// The container reuses the instance's image so the backup runner tracks the
/// CR rather than drifting from it, which is the whole reason to render this
/// instead of hand-authoring a CronJob alongside. It runs under the dedicated
/// [`backup_service_account`], not the serving one: only this pod needs cloud
/// object-store credentials.
///
/// Auth: `/admin/backup` requires `admin` on `*`. The token comes from one of
/// two sources. When `adminTokenSecret` is set it is projected as
/// `TAPE_BACKUP_TOKEN`, the env var `tape backup --token` already falls back
/// to. When `adminTokenSecretProviderClass` is set the token is read from a
/// read-only Secrets Store CSI volume (file `token`) through
/// `TAPE_BACKUP_TOKEN_FILE`. Setting both renders no token; the CRD rejects
/// that. An instance running `auth: required` without either source is
/// rejected at `kubectl apply` by the `BACKUP_NEEDS_ADMIN_TOKEN_RULE` CEL
/// validation rule, as `auth: disabled` instances legitimately need no token.
pub(super) fn backup_cron_job(tape: &Tape, cx: &RenderCtx) -> Option<Value> {
    let backup = tape.spec.backup.as_ref()?;
    let cron_name = backup_child(cx.name());

    let mut args = vec![
        "backup".to_string(),
        "--url".to_string(),
        format!(
            "http://{}.{}.svc.cluster.local:{CLIENT_PORT}",
            cx.name(),
            cx.ns()
        ),
        "--dest".to_string(),
        backup.destination.clone(),
    ];
    if let Some(seconds) = backup.retention_secs {
        args.extend(["--retention-secs".to_string(), seconds.to_string()]);
    }

    let (env, volumes, volume_mounts) = match (
        &backup.admin_token_secret,
        &backup.admin_token_secret_provider_class,
    ) {
        (Some(secret), None) => (
            vec![json!({
                "name": "TAPE_BACKUP_TOKEN",
                "valueFrom": { "secretKeyRef": { "name": secret, "key": "token" } },
            })],
            vec![],
            vec![],
        ),
        (None, Some(class)) => {
            let driver = tape
                .spec
                .tokens_secret_csi_driver
                .as_deref()
                .unwrap_or(PEER_TLS_DEFAULT_CSI_DRIVER);
            (
                vec![json!({
                    "name": "TAPE_BACKUP_TOKEN_FILE",
                    "value": format!("{BACKUP_TOKEN_MOUNT_DIR}/token"),
                })],
                vec![json!({
                    "name": BACKUP_TOKEN_VOLUME,
                    "csi": {
                        "driver": driver,
                        "readOnly": true,
                        "volumeAttributes": { "secretProviderClass": class },
                    },
                })],
                vec![json!({
                    "name": BACKUP_TOKEN_VOLUME,
                    "mountPath": BACKUP_TOKEN_MOUNT_DIR,
                    "readOnly": true,
                })],
            )
        }
        // Both sources, or neither: the CRD rejects both, and the render never
        // guesses between them.
        _ => (vec![], vec![], vec![]),
    };

    let mut cron = render::cron_job(render::CronJob {
        cx,
        name: &cron_name,
        component: BACKUP_COMPONENT,
        schedule: &backup.schedule,
        image: &tape.spec.cluster.image,
        image_pull_policy: tape
            .spec
            .cluster
            .image_pull_policy
            .as_deref()
            .unwrap_or("IfNotPresent"),
        command: vec!["tape".to_string()],
        args,
        env,
        env_from: vec![],
        volumes,
        volume_mounts,
        service_account_name: Some(&cron_name),
        cpu: "100m",
        memory: "128Mi",
        successful_jobs_history_limit: 3,
        failed_jobs_history_limit: 3,
    });
    // The backup pod lands on the same nodes as the serving pods: on a
    // tainted, dedicated pool it would otherwise stay Pending forever.
    super::apply_pod_placement(
        &mut cron["spec"]["jobTemplate"]["spec"]["template"]["spec"],
        tape,
    );
    Some(cron)
}

#[cfg(test)]
mod tests {
    use serde_json::Value;
    use service_backup::ScheduledBackupPolicy;
    use service_k8s::ClusterSpec;

    use super::{BACKUP_TOKEN_MOUNT_DIR, BACKUP_TOKEN_VOLUME};
    use crate::{AuthMode, LogFormat, Tape, TapeBackupSpec, TapeSpec};

    /// A `Tape` with `spec.backup` set. The token sources and the optional
    /// `tokensSecretCsiDriver` are passed in; the rest is fixed.
    fn tape(secret: Option<&str>, class: Option<&str>, csi_driver: Option<&str>) -> Tape {
        Tape::new(
            "tape",
            TapeSpec {
                cluster: ClusterSpec {
                    image: "tape:test".into(),
                    image_pull_policy: None,
                    shard_count: 1,
                    replicas_per_shard: 3,
                    voter_count: 3,
                    resources: Default::default(),
                },
                storage: "10Gi".into(),
                storage_class: None,
                grace_secs: 10,
                log_level: None,
                log_format: LogFormat::default(),
                auth: AuthMode::default(),
                tokens_secret: None,
                tokens_secret_provider_class: None,
                tokens_secret_csi_driver: csi_driver.map(Into::into),
                bootstrap_seed_uri: None,
                body_limit_bytes: None,
                topics: None,
                observability: false,
                backup: Some(TapeBackupSpec {
                    policy: ScheduledBackupPolicy {
                        schedule: "0 * * * *".into(),
                        destination: "gs://tape-backups/orders".into(),
                        retention_secs: None,
                    },
                    admin_token_secret: secret.map(Into::into),
                    admin_token_secret_provider_class: class.map(Into::into),
                }),
                peer_tls: None,
                service_account_name: None,
                image_pull_secrets: Vec::new(),
                placement: None,
            },
        )
    }

    /// The pod template of the rendered backup CronJob.
    fn pod_of(tape: &Tape) -> Value {
        let objs = crate::render::render(tape).unwrap();
        let cron = objs
            .into_iter()
            .find(|o| o["kind"] == "CronJob")
            .expect("render output has a CronJob");
        cron["spec"]["jobTemplate"]["spec"]["template"]["spec"].clone()
    }

    fn env_of(pod: &Value) -> Vec<Value> {
        pod["containers"][0]["env"]
            .as_array()
            .cloned()
            .unwrap_or_default()
    }

    fn env_named(pod: &Value, name: &str) -> Option<Value> {
        env_of(pod).into_iter().find(|e| e["name"] == name)
    }

    fn token_volume(pod: &Value) -> Option<Value> {
        pod["volumes"]
            .as_array()?
            .iter()
            .find(|v| v["name"] == BACKUP_TOKEN_VOLUME)
            .cloned()
    }

    fn token_mount(pod: &Value) -> Option<Value> {
        pod["containers"][0]["volumeMounts"]
            .as_array()?
            .iter()
            .find(|m| m["name"] == BACKUP_TOKEN_VOLUME)
            .cloned()
    }

    #[test]
    fn admin_token_secret_renders_env_and_no_csi_volume() {
        let pod = pod_of(&tape(Some("tape-backup-token"), None, None));

        let env = env_named(&pod, "TAPE_BACKUP_TOKEN").expect("TAPE_BACKUP_TOKEN is set");
        assert_eq!(
            env["valueFrom"]["secretKeyRef"]["name"],
            "tape-backup-token"
        );
        assert_eq!(env["valueFrom"]["secretKeyRef"]["key"], "token");
        assert!(env_named(&pod, "TAPE_BACKUP_TOKEN_FILE").is_none());
        assert!(token_volume(&pod).is_none());
        assert!(token_mount(&pod).is_none());
    }

    #[test]
    fn provider_class_renders_csi_volume_mount_and_file_env() {
        let pod = pod_of(&tape(None, Some("tape-backup-spc"), None));

        let volume = token_volume(&pod).expect("token volume is rendered");
        assert_eq!(volume["csi"]["driver"], "secrets-store.csi.k8s.io");
        assert_eq!(volume["csi"]["readOnly"], true);
        assert_eq!(
            volume["csi"]["volumeAttributes"]["secretProviderClass"],
            "tape-backup-spc"
        );

        let mount = token_mount(&pod).expect("token mount is rendered");
        assert_eq!(mount["mountPath"], BACKUP_TOKEN_MOUNT_DIR);
        assert_eq!(mount["readOnly"], true);

        let file = env_named(&pod, "TAPE_BACKUP_TOKEN_FILE").expect("token file env is set");
        assert_eq!(file["value"], "/var/run/secrets/tape-backup/token");
        assert!(env_named(&pod, "TAPE_BACKUP_TOKEN").is_none());
    }

    #[test]
    fn provider_class_uses_tokens_secret_csi_driver_when_set() {
        let pod = pod_of(&tape(
            None,
            Some("tape-backup-spc"),
            Some("secrets-store-gke.csi.k8s.io"),
        ));

        let volume = token_volume(&pod).expect("token volume is rendered");
        assert_eq!(volume["csi"]["driver"], "secrets-store-gke.csi.k8s.io");
    }

    #[test]
    fn both_token_sources_render_no_token() {
        let pod = pod_of(&tape(
            Some("tape-backup-token"),
            Some("tape-backup-spc"),
            None,
        ));

        assert!(env_named(&pod, "TAPE_BACKUP_TOKEN").is_none());
        assert!(env_named(&pod, "TAPE_BACKUP_TOKEN_FILE").is_none());
        assert!(token_volume(&pod).is_none());
        assert!(token_mount(&pod).is_none());
    }

    #[test]
    fn no_token_source_renders_no_token() {
        let pod = pod_of(&tape(None, None, None));

        assert!(env_named(&pod, "TAPE_BACKUP_TOKEN").is_none());
        assert!(env_named(&pod, "TAPE_BACKUP_TOKEN_FILE").is_none());
        assert!(token_volume(&pod).is_none());
        assert!(token_mount(&pod).is_none());
    }
}
