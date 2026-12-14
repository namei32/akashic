#!/usr/bin/env bash
set -euo pipefail

CONFIG="${AKASHIC_CONFIG:?AKASHIC_CONFIG is required}"
WORKSPACE="${AKASHIC_WORKSPACE:?AKASHIC_WORKSPACE is required}"
PLUGIN_HOME="${AKASHIC_PLUGIN_HOME:?AKASHIC_PLUGIN_HOME is required}"
EXPECTED_COMMIT="${AKASHIC_RUNTIME_COMMIT:?AKASHIC_RUNTIME_COMMIT is required}"
EXPECTED_TREE="${AKASHIC_RUNTIME_TREE:?AKASHIC_RUNTIME_TREE is required}"

case "$CONFIG" in
    /*) ;;
    *) echo "AKASHIC_CONFIG 必须是绝对路径" >&2; exit 2 ;;
esac
case "$WORKSPACE" in
    /*) ;;
    *) echo "AKASHIC_WORKSPACE 必须是绝对路径" >&2; exit 2 ;;
esac
case "$PLUGIN_HOME" in
    /*) ;;
    *) echo "AKASHIC_PLUGIN_HOME 必须是绝对路径" >&2; exit 2 ;;
esac

test -r "$CONFIG"
test -r /opt/akashic/runtime-info.json

RUNTIME_CHECK_ARGS=(
    --runtime-info /opt/akashic/runtime-info.json
    --expected-commit "$EXPECTED_COMMIT"
    --expected-tree "$EXPECTED_TREE"
)

if [[ "${1:-}" == "publish" ]]; then
    shift
    exec /opt/venv/bin/python /opt/akashic/source/scripts/install_plugin_distribution.py \
        "${RUNTIME_CHECK_ARGS[@]}" \
        --distribution /opt/akashic/distribution \
        --bundle /opt/akashic/distribution/bundles/"${AKASHIC_PLUGIN_BUNDLE:-base}".toml \
        --workspace "$WORKSPACE" --plugins-home "$PLUGIN_HOME" --config "$CONFIG" \
        --publish "$@"
fi

mkdir -p "$WORKSPACE" "$PLUGIN_HOME"

# 首次激活由宿主侧先联网取好 extra 包与 wheel（--extra-inputs），在服务启动之前用本子命令离线装好并提交选择；
# 这样随后的正常启动选择已提交，不联网，健康检查期限与下载耗时无关。
if [[ "${1:-}" == "ensure" ]]; then
    shift
    exec /opt/venv/bin/python /opt/akashic/source/scripts/install_plugin_distribution.py \
        "${RUNTIME_CHECK_ARGS[@]}" \
        --distribution /opt/akashic/distribution \
        --bundle /opt/akashic/distribution/bundles/"${AKASHIC_PLUGIN_BUNDLE:-base}".toml \
        --workspace "$WORKSPACE" --plugins-home "$PLUGIN_HOME" --config "$CONFIG" \
        --ensure-bundle --receipt "$WORKSPACE/runtime/distribution-install.json" "$@"
fi

command="${1:-gateway}"
shift || true

# 单次 Python 预检内完成 runtime-info 校验、选择提交态判断与 ensure-bundle 迁移；
# 仅 gateway 正常启动把绑定 PID 与状态摘要的一次性迁移凭据交给 exec 后的 main.py，避免重复跑 Yoyo。
migration_receipt_args=()
migration_receipt=""
unset AKASHIC_STARTUP_MIGRATION_RECEIPT
if [[ "$command" == "gateway" ]]; then
    migration_receipt="/tmp/.akashic-preflight-migration-$$.json"
    migration_receipt_args=(--migration-receipt "$migration_receipt")
fi

/opt/venv/bin/python /opt/akashic/source/scripts/install_plugin_distribution.py \
    "${RUNTIME_CHECK_ARGS[@]}" \
    --distribution /opt/akashic/distribution \
    --bundle /opt/akashic/distribution/bundles/"${AKASHIC_PLUGIN_BUNDLE:-base}".toml \
    --workspace "$WORKSPACE" \
    --plugins-home "$PLUGIN_HOME" \
    --config "$CONFIG" \
    --ensure-bundle \
    --auto-extra-repo "${AKASHIC_EXTRA_REPO:-https://github.com/namei32/akashic-plugins.git}" \
    --receipt "$WORKSPACE/runtime/distribution-install.json" \
    "${migration_receipt_args[@]}"

export AKASHIC_DOCKER_RUNTIME=1
if [[ -n "$migration_receipt" ]]; then
    export AKASHIC_STARTUP_MIGRATION_RECEIPT="$migration_receipt"
fi
exec /opt/venv/bin/python /opt/akashic/source/main.py \
    "$command" \
    --config "$CONFIG" \
    --workspace "$WORKSPACE" \
    "$@"
