# kube-image-updater

Kubernetes workload images can keep using the same tag even after the registry publishes a newer build. This tool checks the registry digest for each workload image and, when requested, patches the workload to a digest-pinned image so Kubernetes rolls out the new version.

## Features

- Scans `Deployment`, `StatefulSet`, `DaemonSet`, and `CronJob`
- Supports dry-run and apply modes
- Reads `imagePullSecrets` from the pod spec and service account for private registries
- Patches images as `image:tag@sha256:...` so the pod template actually changes

## Requirements

- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/)
- Access to a Kubernetes cluster through kubeconfig or in-cluster config

## Install

```bash
uv sync
```

## Usage

Dry-run:

```bash
uv run kube-image-updater --namespace default
```

Apply updates:

```bash
uv run kube-image-updater --namespace default --apply
```

Check only selected kinds or workloads:

```bash
uv run kube-image-updater --namespace default --kind deployment --workload web --workload api
```

Use a specific kubeconfig:

```bash
uv run kube-image-updater --kubeconfig ./kubeconfig.yaml --context my-cluster --apply
```

## Notes

- Images already pinned only by digest, like `repo/app@sha256:...`, are skipped because they are immutable.
- The updater tracks tag-based images by converting them to `repo/app:tag@sha256:...` during patching.
- Registry comparison uses the registry manifest digest. For multi-architecture images, the digest may be an image index digest.
