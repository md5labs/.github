#!/usr/bin/env bash
set -euo pipefail

if [[ -z "$SPEC_COMMAND" ]]; then
  echo "::error::验收清单里有 [spec] 条目，但调用方没配 spec-command。"
  exit 1
fi
if [[ -n "$POSTGRES_IMAGE" && ! "$POSTGRES_IMAGE" =~ ^postgres:[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]]; then
  echo "::error::postgres-image 必须指定官方 postgres 镜像的标签。"
  exit 1
fi

tool_dir=$(dirname -- "${BASH_SOURCE[0]}")
image=$(docker build --quiet - < "$tool_dir/spec_sandbox.Dockerfile")
network= sandbox= postgres=
cleanup() {
  if [[ -n "$sandbox" ]]; then docker rm -fv "$sandbox" >/dev/null || true; fi
  if [[ -n "$postgres" ]]; then docker rm -fv "$postgres" >/dev/null || true; fi
  if [[ -n "$network" ]]; then docker network rm "$network" >/dev/null || true; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

network=$(docker network create "pr-evidence-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}")
db_env=()
if [[ -n "$POSTGRES_IMAGE" ]]; then
  postgres=$(docker run -d --network "$network" --network-alias postgres \
    --security-opt no-new-privileges --memory 1g --pids-limit 256 \
    -e POSTGRES_USER=acceptance -e POSTGRES_PASSWORD=acceptance -e POSTGRES_DB=acceptance \
    "docker.io/library/$POSTGRES_IMAGE" -c max_connections=200)
  for _ in {1..60}; do
    docker exec "$postgres" pg_isready -U acceptance -d acceptance -h 127.0.0.1 >/dev/null 2>&1 && break
    sleep 1
  done
  docker exec "$postgres" pg_isready -U acceptance -d acceptance -h 127.0.0.1
  db_env=(--env ACCEPTANCE_PG_URL=postgresql://acceptance:acceptance@postgres:5432/acceptance)
fi

tool_mounts=()
sandbox_path=/usr/local/bin:/usr/bin:/bin
if [[ "$SETUP_GO" == true ]]; then
  tool_mounts+=(--mount "type=bind,src=$(go env GOROOT),dst=/opt/go,readonly")
  sandbox_path="/opt/go/bin:$sandbox_path"
fi
if [[ "$SETUP_NODE" == true ]]; then
  node_root=$(dirname -- "$(dirname -- "$(command -v node)")")
  tool_mounts+=(--mount "type=bind,src=$node_root,dst=/opt/node,readonly")
  sandbox_path="/opt/node/bin:$sandbox_path"
fi
if [[ "$SETUP_UV" == true ]]; then
  tool_mounts+=(--mount "type=bind,src=$(command -v uv),dst=/usr/local/bin/uv,readonly"
    --mount "type=bind,src=$(command -v uvx),dst=/usr/local/bin/uvx,readonly")
fi

SPEC_IDS=$(tr '\n' ' ' < "$RUNNER_TEMP/spec-ids.txt")
export SPEC_IDS
sandbox=$(docker create --network "$network" \
  --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges \
  --memory 4g --pids-limit 512 --log-driver local --log-opt max-size=1m --log-opt max-file=1 \
  --mount "type=bind,src=$GITHUB_WORKSPACE/source,dst=/source,readonly" \
  "${tool_mounts[@]}" "${db_env[@]}" \
  --env SPEC_COMMAND --env SPEC_IDS --env "PATH=$sandbox_path" --env JUNIT_DIR=/junit \
  "$image" /bin/bash -ec '
    cp -R -- /source/. .
    exec bash -f -c "$SPEC_COMMAND"
  ')
docker start "$sandbox" >/dev/null
exit_code=$(docker wait "$sandbox")
if [[ "$exit_code" != 0 ]]; then
  echo "::error::容器内 spec 命令未成功（退出码 $exit_code）。"
  exit 1
fi

# 只在宿主读报告字节，不把容器的目录或归档解到宿主文件系统。
docker cp "$sandbox:/junit/." - |
  python3 -I "$tool_dir/pr_evidence.py" verify --ids "$RUNNER_TEMP/spec-ids.txt" --junit-tar
