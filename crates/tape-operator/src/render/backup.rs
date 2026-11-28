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
