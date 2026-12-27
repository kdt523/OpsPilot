# 009: Observability, cloud and CI choices (Phase 6)

**Status:** accepted

- **Langfuse over OTLP, without its SDK.** Langfuse Cloud shut down its own ingestion API in November
  2026 in favour of OTLP. `app/tracing.py` builds one OTLP/JSON request from the audit trail when an
  incident ends. Settings are a project id and a secret key instead of the spec's public key.
  Prompt text is never sent; tool arguments and redacted output only with
  `OPSPILOT_LANGFUSE_LOG_CONTENT=true`. It has been tested against a fake server only.
- **OpsPilot has its own alerts** (`opspilot-rules.yaml`). They carry `namespace: opspilot`, which is
  not a target namespace, so the agent never tries to repair itself.
- **The node runs two scripts.** cloud-init installs a small stable `deploy.sh` that accepts only a
  commit on `main`, checks it out and runs `deploy/cloud/deploy.sh` *from that commit*. Deploy logic is
  versioned with the code, and the instance is never replaced to change it.
- **The kubeconfig on the node is mode 600**, not 644 as in the spec: deploys run as root.
- **Pods cannot use the instance role**: the IMDS hop limit is 1.
- **`deploy.yml` skips the deploy job until `AWS_DEPLOY_ROLE_ARN` is set**, and `eval.yml` skips with a
  notice without a `GEMINI_API_KEY` secret. A missing cloud account does not turn CI red.
- **`deploy.yml` checks that the CI run was a `push`.** `workflow_run` also fires for forks whose
  branch is called `main`.
- **pillow is overridden to 13.** fastembed caps it below the release with the security fixes, but
  uses it only for image models. The runbook search tests run the real text model on it.
- **Scanners in CI run as containers pinned by digest**, not as third-party actions on a moving tag.
- **Nothing has been applied to AWS.** Terraform is formatted, validated and its cloud-init rendered
  and syntax-checked. The first `terraform apply` is a manual step (`deploy/terraform/README.md`).
