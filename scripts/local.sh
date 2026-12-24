#!/usr/bin/env bash
# Local Docker Desktop Kubernetes helper.
#   ./scripts/local.sh deploy   build image, load it into the cluster nodes, apply k8s/local
#   ./scripts/local.sh scan     run a scan now; when done the pod is deleted and its record shown
#   ./scripts/local.sh scan-remote [FILE...]  scan other MySQL servers once (details from files or asked)
#   ./scripts/local.sh sources  every scanned source in the catalog
#   ./scripts/local.sh runs [N] last N scan runs stored in the catalog
#   ./scripts/local.sh logs [ID] full log of a scan run (default: latest)
#   ./scripts/local.sh query    show what is in the catalog
#   ./scripts/local.sh monitor  live usage of nodes and pods (Ctrl+C to stop)
#   ./scripts/local.sh down     delete everything (namespace metascan, incl. catalog data)
set -euo pipefail
cd "$(dirname "$0")/.."
NS=metascan

deploy() {
  [[ -f k8s/local/source.env ]] || cp k8s/local/source.env.example k8s/local/source.env
  docker build -q -t metascan:local .
  # Docker Desktop's multi-node cluster has its own image store: import the image into each node
  for node in $(kubectl get nodes -o name | cut -d/ -f2); do
    docker save metascan:local | docker exec -i "$node" ctr -n k8s.io images import - >/dev/null
  done
  kubectl apply -k k8s/local
  kubectl -n $NS rollout status deploy/catalog-mysql --timeout=300s
  kubectl -n $NS rollout status deploy/ollama --timeout=300s
}

catalog_sql() {
  kubectl -n $NS exec -i deploy/catalog-mysql -- mysql -umetascan -pmetascanpw metadata_catalog -t 2>/dev/null
}

scan() {
  local job="metascan-manual-$(date +%s)"
  kubectl -n $NS create job "$job" --from=cronjob/metascan
  echo "waiting for the scan to finish (the pod is deleted automatically when it is done)..."
  kubectl -n $NS wait --for=delete "job/$job" --timeout=3600s >/dev/null 2>&1 || true
  echo "pod deleted; the run is recorded in the catalog:"
  runs 1
  logs
}

# ./scripts/local.sh scan-remote                     ask for everything on the command line
# ./scripts/local.sh scan-remote sources/hr-prod.env  read the details from a file
# ./scripts/local.sh scan-remote sources/*.env        scan several databases, one after another
#
# File format (same keys as everywhere else; see sources/example.env):
#   SOURCE_NAME=hr-prod          optional, defaults to the file name (hr-prod.env -> hr-prod)
#   SOURCE_DB_HOST=192.168.1.50
#   SOURCE_DB_PORT=3306          optional, default 3306
#   SOURCE_DB_USER=metascan_ro
#   SOURCE_DB_PASSWORD=...       optional: leave it out to be asked (hidden) instead
#   INCLUDE_SCHEMAS=hr_db        optional, empty = all schemas
# Anything missing from the file is asked for. The password lives only in a temporary
# Kubernetes Secret that is deleted together with the scan pod.
scan_remote() {
  if [[ $# -eq 0 ]]; then
    scan_one ""
    return
  fi
  local f failed=()
  for f in "$@"; do
    echo "===== $f"
    scan_one "$f" || failed+=("$f")
    echo
  done
  if [[ ${#failed[@]} -gt 0 ]]; then
    echo "failed: ${failed[*]}" >&2
    return 1
  fi
}

# read KEY=VALUE lines without executing the file (never `source` a file with passwords in it)
read_env_file() {
  local file="$1" line key val
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line#"${line%%[![:space:]]*}"}"                 # trim leading spaces
    [[ -z "$line" || "$line" == \#* || "$line" != *=* ]] && continue
    key="${line%%=*}"; key="${key%"${key##*[![:space:]]}"}"
    val="${line#*=}";  val="${val#"${val%%[![:space:]]*}"}"; val="${val%"${val##*[![:space:]]}"}"
    if [[ "$val" == \"*\" || "$val" == \'*\' ]]; then val="${val:1:${#val}-2}"; fi
    case "$key" in
      SOURCE_NAME)        name="$val" ;;
      SOURCE_DB_HOST)     host="$val" ;;
      SOURCE_DB_PORT)     port="$val" ;;
      SOURCE_DB_USER)     user="$val" ;;
      SOURCE_DB_PASSWORD) pass="$val" ;;
      INCLUDE_SCHEMAS)    schemas="$val" ;;
      *) echo "  warning: unknown key '$key' in $file (ignored)" >&2 ;;
    esac
  done < "$file"
}

scan_one() {
  local file="$1" name="" host="" port="" user="" pass="" schemas="" schemas_set=""
  if [[ -n "$file" ]]; then
    [[ -f "$file" ]] || { echo "file not found: $file" >&2; return 1; }
    if [[ "$(stat -f '%Lp' "$file" 2>/dev/null || stat -c '%a' "$file")" != 600 ]] && grep -q '^[[:space:]]*SOURCE_DB_PASSWORD=' "$file"; then
      echo "  tip: this file holds a password; protect it with: chmod 600 $file" >&2
    fi
    read_env_file "$file"
    grep -q '^[[:space:]]*INCLUDE_SCHEMAS=' "$file" && schemas_set=1
    [[ -n "$name" ]] || { name="$(basename "$file")"; name="${name%.env}"; }
  fi

  # ask only for what the file did not provide
  [[ -n "$name" ]] || read -rp "Source name (label in the catalog, e.g. hr-prod): " name
  [[ -n "$host" ]] || read -rp "MySQL host or IP: " host
  if [[ -z "$port" ]]; then
    if [[ -n "$file" ]]; then port=3306; else read -rp "Port [3306]: " port; port="${port:-3306}"; fi
  fi
  [[ -n "$user" ]] || read -rp "User: " user
  if [[ -z "$pass" ]]; then read -rsp "Password for $user@$host (hidden): " pass; echo; fi
  if [[ -z "$file" && -z "$schemas_set" ]]; then
    read -rp "Schemas to scan, comma separated (empty = all): " schemas
  fi

  [[ -n "$host" && -n "$user" ]] || { echo "host and user are required" >&2; return 1; }
  [[ "$name" =~ ^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$ ]] \
    || { echo "source name '$name': use lowercase letters, digits and '-' (e.g. hr-prod)" >&2; return 1; }
  [[ "$port" =~ ^[0-9]+$ ]] || { echo "port must be a number" >&2; return 1; }
  if [[ "$name" == "$(kubectl -n $NS get cm metascan-config -o jsonpath='{.data.SOURCE_NAME}')" ]]; then
    echo "'$name' is the scheduled source's name; pick a different one (scans would mark its tables dropped)" >&2
    return 1
  fi

  echo "checking that the cluster can reach $host:$port ..."
  if ! kubectl -n $NS run "netcheck-$RANDOM" --rm -i --quiet --restart=Never \
       --image=metascan:local --image-pull-policy=Never --env="H=$host" --env="P=$port" \
       --command -- python -c '
import os, socket, sys
try:
    socket.create_connection((os.environ["H"], int(os.environ["P"])), timeout=5).close(); print("  reachable")
except Exception as e:
    print("  NOT reachable:", e); sys.exit(1)' 2>/dev/null </dev/null; then
    echo "fix network/firewall first (see README: scanning a remote database)" >&2
    return 1
  fi

  local id job secret
  id="$(date +%s)"; job="metascan-$name-$id"; secret="metascan-src-$name-$id"

  # temporary secret: later envFrom entries override earlier ones, so these replace the defaults
  kubectl -n $NS create secret generic "$secret" --from-env-file=<(printf '%s\n' \
    "SOURCE_NAME=$name" "SOURCE_DB_HOST=$host" "SOURCE_DB_PORT=$port" \
    "SOURCE_DB_USER=$user" "SOURCE_DB_PASSWORD=$pass" "INCLUDE_SCHEMAS=$schemas") >/dev/null || return 1
  pass=""

  if ! kubectl -n $NS create job "$job" --from=cronjob/metascan --dry-run=client -o json \
    | SECRET="$secret" python3 -c '
import json, os, sys
job = json.load(sys.stdin)
job["spec"]["template"]["spec"]["containers"][0]["envFrom"].append({"secretRef": {"name": os.environ["SECRET"]}})
json.dump(job, sys.stdout)' \
    | kubectl create -f - >/dev/null; then
    kubectl -n $NS delete secret "$secret" >/dev/null
    return 1
  fi

  # tie the secret to the job: Kubernetes deletes it automatically when the job is deleted
  local uid; uid="$(kubectl -n $NS get job "$job" -o jsonpath='{.metadata.uid}')"
  kubectl -n $NS patch secret "$secret" --type=merge -p \
    "{\"metadata\":{\"ownerReferences\":[{\"apiVersion\":\"batch/v1\",\"kind\":\"Job\",\"name\":\"$job\",\"uid\":\"$uid\"}]}}" >/dev/null

  echo "scan '$name' started (job $job); waiting for it to finish..."
  kubectl -n $NS wait --for=delete "job/$job" --timeout=3600s >/dev/null 2>&1 || true
  echo "pod and temporary secret deleted; the run is recorded in the catalog:"
  runs 1
  logs
  [[ "$(catalog_sql <<<"SELECT status FROM scan_run WHERE source_name='$name' ORDER BY id DESC LIMIT 1" | grep -c SUCCESS)" -gt 0 ]]
}

# ./scripts/local.sh sources     every source in the catalog with its table count
sources() {
  catalog_sql <<'SQL'
SELECT source_name, COUNT(*) AS tables_now, MAX(last_seen_at) AS last_scanned
FROM catalog_table WHERE is_deleted = 0 GROUP BY source_name ORDER BY source_name;
SQL
}

# ./scripts/local.sh runs [N]    last N scan runs (default 10)
runs() {
  catalog_sql <<SQL
SELECT id, source_name, status, started_at, TIMESTAMPDIFF(SECOND, started_at, finished_at) AS secs,
       tables_scanned, tables_changed, tables_enriched, slm_model, LEFT(error_message, 80) AS error
FROM scan_run ORDER BY id DESC LIMIT ${1:-10};
SQL
}

# ./scripts/local.sh logs [RUN_ID]   full log of one run (default: the latest)
logs() {
  local run="${1:-(SELECT MAX(id) FROM scan_run)}"
  catalog_sql <<SQL
SELECT logged_at, level, LEFT(message, 150) AS message FROM scan_log WHERE run_id = $run ORDER BY id;
SQL
}

query() {
  catalog_sql <<'SQL'
SELECT id, source_name, status, schemas_scanned, tables_scanned, tables_changed, tables_enriched, slm_model, started_at FROM scan_run ORDER BY id DESC LIMIT 5;
SELECT source_name, schema_name, table_name, row_estimate, ai_domain, LEFT(ai_description, 90) AS ai_description FROM catalog_table WHERE is_deleted = 0;
SELECT t.source_name, t.table_name, c.column_name, c.sensitivity, c.pii_type, LEFT(c.ai_description, 60) AS ai_description
FROM catalog_column c JOIN catalog_table t ON t.id = c.table_id
WHERE c.sensitivity <> 'NONE' ORDER BY t.table_name, c.ordinal_position;
SQL
}

monitor() {
  # live view of nodes, pods and resource usage; Ctrl+C to stop
  set +e   # keep refreshing even if one command fails (e.g. metrics not ready yet)
  local every="${1:-2}"
  while true; do
    local out
    out="$(
      date '+%H:%M:%S  (refresh every '"$every"'s, Ctrl+C to stop)'
      echo; echo "== NODES";       kubectl top nodes 2>&1
      echo; echo "== PODS";        kubectl -n $NS get pods -o wide 2>&1
      echo; echo "== POD USAGE";   kubectl -n $NS top pods --containers 2>&1
      echo; echo "== MODEL IN MEMORY"; kubectl -n $NS exec deploy/ollama -- ollama ps 2>&1
    )"
    clear; echo "$out"
    sleep "$every"
  done
}

down() { kubectl delete namespace $NS; }

help() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

cmd="${1:-help}"; shift || true
fn="${cmd//-/_}"
if [[ "$(type -t "$fn" 2>/dev/null)" != function ]] || [[ "$fn" == _* ]]; then
  if [[ -f "$cmd" ]]; then
    echo "'$cmd' is a file, not a command. To scan the database it describes, run:" >&2
    echo "  $0 scan-remote $cmd" >&2
  else
    echo "unknown command: $cmd" >&2; echo >&2; help >&2
  fi
  exit 1
fi
"$fn" "$@"
