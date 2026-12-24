<<<<<<< HEAD
# SLM-AL-code-deployment
practice deployment
=======
# metascan: MySQL metadata scanner with SLM enrichment

Scans a **source MySQL** database, uses a **small language model (SLM)** to describe tables and columns and to flag PII, then stores the results in **your catalog MySQL** database. It is built and deployed by **GitHub Actions** to **Kubernetes** as a nightly **CronJob**.

## 1. Architecture

```mermaid
flowchart LR
    subgraph K8s["Kubernetes namespace: metascan"]
        CJ["CronJob metascan<br/>(Python container, runs then exits)"]
        OL["Deployment ollama<br/>SLM qwen2.5:1.5b<br/>+ PVC for model files"]
    end
    SRC[("Source MySQL<br/>(scanned, read-only user)")]
    CAT[("Catalog MySQL<br/>(your metadata DB)")]
    CJ -- "1. read information_schema" --> SRC
    CJ -- "2. prompt per changed table" --> OL
    CJ -- "3. upsert metadata" --> CAT
```

## 2. What happens in one scan run

```mermaid
flowchart TD
    A[Start: CronJob fires at 02:00] --> B[Connect to Ollama, pull model if missing]
    B --> C[Create catalog tables if not exist, insert scan_run row]
    C --> D[List schemas, minus system schemas and filters]
    D --> E[For each table: read columns, keys, FKs, row estimate]
    E --> F{Structure hash changed<br/>or never enriched?}
    F -- no --> G[Update technical metadata only<br/>keep existing AI descriptions]
    F -- yes --> H[Optional: sample 3 distinct values per column]
    H --> I[SLM: table description, domain,<br/>column description, sensitivity]
    I --> J[Rules safety net: regex PII rules<br/>can raise sensitivity, never lower it]
    J --> K[Upsert table, columns, FKs + change log<br/>one transaction per table]
    G --> K
    K --> E
    E -- all done --> L{Any errors?}
    L -- no --> M[Mark unseen tables DROPPED, run = SUCCESS, exit 0]
    L -- yes --> N[run = PARTIAL, exit 2, K8s retries]
```

The structure hash keeps this cheap. The slow SLM call only runs for **new or changed** tables. Unchanged tables just get their row counts and sizes refreshed.

## 3. CI/CD pipeline

```mermaid
flowchart LR
    PR[Pull request] --> T[test<br/>ruff + pytest]
    T --> I[integration<br/>2 MySQL service containers,<br/>scan twice, assert results]
    PUSH[Push to main] --> T
    I -- main only --> B[build<br/>Docker image to GHCR<br/>tag = git SHA + Trivy scan]
    B --> D[deploy<br/>environment: production approval<br/>secret + kustomize apply]
    D -.-> R[optional: run a scan now]
```

## 4. Why Kubernetes CronJob (and not a plain container or Deployment)

| Option | Verdict |
|---|---|
| **K8s CronJob for scanner + Deployment for Ollama** ✅ | The scanner is a batch job: it runs, exits and frees its resources. K8s handles scheduling, retries (`backoffLimit`), timeouts, no overlapping runs (`concurrencyPolicy: Forbid`), secrets and logs. The model stays loaded in one Ollama pod that every run shares. |
| Single container on a VM + cron | Fine for a proof of concept. You handle restarts, secrets and logs yourself. `docker-compose.yml` here works for this. |
| Model inside the scanner image (transformers) | Image grows past 3 GB, slow CI and slow pod start, and the model reloads on every run. Not recommended. |
| K8s Deployment for the scanner | It would sit idle 23 hours a day. Wrong object for batch work. |

If you have no cluster yet, start with `docker compose` on a VM. The same image moves to K8s later unchanged.

## 5. What gets stored in the catalog

| Table | Content |
|---|---|
| `scan_run` | One row per run: status, counts, model used, errors |
| `catalog_table` | schema, table, type, engine, row estimate, size, comment, structure hash, **AI description, AI domain**, first/last seen, soft-delete flag |
| `catalog_column` | type, nullability, default, key, comment, **AI description, sensitivity (NONE/INTERNAL/PII/SENSITIVE), pii_type** |
| `catalog_foreign_key` | relationships between tables |
| `catalog_change_log` | ADDED / CHANGED / DROPPED history per run |

Sample values (when `SAMPLE_VALUES=true`) go **only** to your self-hosted SLM. They are never written to the catalog.

Example query:

```sql
SELECT t.schema_name, t.table_name, c.column_name, c.sensitivity, c.pii_type, c.ai_description
FROM catalog_column c JOIN catalog_table t ON t.id = c.table_id
WHERE c.sensitivity IN ('PII','SENSITIVE') AND t.is_deleted = 0;
```

## 6. Run locally

**On Docker Desktop Kubernetes** (same manifests as production, plus the `k8s/local` overlay). This runs the catalog MySQL and Ollama in the cluster. The scanner reaches your own source MySQL container through `host.docker.internal:<published port>`.

```bash
cp k8s/local/source.env.example k8s/local/source.env   # set your source DB port, user, password
./scripts/local.sh deploy   # build image, load it into the nodes, kubectl apply -k k8s/local
./scripts/local.sh scan     # run a scan now and follow the logs
./scripts/local.sh query    # see what landed in the catalog
```

After you edit `source.env`, run `deploy` again. Kustomize creates a new Secret, and the CronJob picks it up.

**Scanning a remote database** (another machine) with credentials typed by hand:

```bash
./scripts/local.sh scan-remote                        # asks: source name, host/IP, port, user, password (hidden), schemas
./scripts/local.sh scan-remote sources/hr-prod.env    # or read the details from a file
./scripts/local.sh scan-remote sources/*.env          # scan several databases, one after another
./scripts/local.sh sources                            # every source in the catalog
```

To create a file, copy [sources/example.env](sources/example.env), e.g. `cp sources/example.env sources/hr-prod.env && chmod 600 sources/hr-prod.env`, and fill it in. Leave `SOURCE_DB_PASSWORD` out to be asked for it, hidden, at scan time. Real files in `sources/` are git-ignored and never copied into the Docker image.

The password is never saved to disk. It is held in a temporary Kubernetes Secret, which is deleted together with the scan pod. Give each database its own source name.

The remote server must:

- accept remote connections (`bind-address = 0.0.0.0` in `my.cnf`),
- have its firewall open on the MySQL port for your laptop's IP,
- have a read-only user that is allowed from your host:
  `CREATE USER 'metascan_ro'@'%' IDENTIFIED BY '...'; GRANT SELECT, SHOW VIEW ON *.* TO 'metascan_ro'@'%';`

**Full stack with Docker Compose** (sample source DB, catalog DB, Ollama, scanner):

```bash
docker compose up --build scanner     # first run downloads the ~1 GB model
mysql -h127.0.0.1 -P3308 -umetascan -pmetascanpw metadata_catalog -e "SELECT * FROM catalog_table\G"
```

**Python venv only** (you provide the DBs and Ollama):

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env    # edit values
set -a && source .env && set +a
PYTHONPATH=src python -m metascan
pytest -q
```

## 7. Set up the deployment

1. **Create a read-only user on the source DB:**
   ```sql
   CREATE USER 'metascan_ro'@'%' IDENTIFIED BY '...';
   GRANT SELECT, SHOW VIEW ON *.* TO 'metascan_ro'@'%';   -- or per schema
   ```
2. **Create the catalog DB and user:**
   ```sql
   CREATE DATABASE metadata_catalog;
   CREATE USER 'metascan'@'%' IDENTIFIED BY '...';
   GRANT ALL ON metadata_catalog.* TO 'metascan'@'%';
   ```
   The tables are created automatically on the first run.
3. **In GitHub, go to Settings > Environments > `production`.** Add required reviewers, then add these secrets:
   `KUBE_CONFIG` (base64 of the kubeconfig: `base64 -i ~/.kube/config`), `SOURCE_DB_HOST`, `SOURCE_DB_USER`, `SOURCE_DB_PASSWORD`, `CATALOG_DB_HOST`, `CATALOG_DB_USER`, `CATALOG_DB_PASSWORD`.
4. **Adjust `k8s/base/configmap.yaml`** (`SOURCE_NAME`, schema filters, model) and the schedule in `k8s/base/cronjob.yaml`.
5. **If the GHCR package is private**, add an `imagePullSecret` to the CronJob, or make the package visible to the cluster.
6. **Push to `main`.** The pipeline tests, builds, scans and deploys. To scan right away: Actions > ci-cd > Run workflow > `run_scan_now`.

**To scan several source databases**, copy the CronJob with a different `SOURCE_NAME` and secret. They all share the same Ollama and catalog.

## 8. Production hardening (next steps)

- Use External Secrets Operator or Sealed Secrets instead of creating secrets from CI.
- Use OIDC cluster auth (EKS/AKS/GKE) instead of a static kubeconfig secret.
- Add a NetworkPolicy so only the scanner pod can reach Ollama, and egress only to the two DBs.
- Set `SOURCE_DB_SSL_CA` / `CATALOG_DB_SSL_CA` for TLS to managed MySQL (RDS / Azure / Cloud SQL).
- Alert on failed Jobs (kube-state-metrics `kube_job_status_failed`) or on `scan_run.status <> 'SUCCESS'`.
>>>>>>> e83e03c (Initial commit)
