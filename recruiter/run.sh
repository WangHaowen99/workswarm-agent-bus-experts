#!/usr/bin/env bash
# Loop Forest 招募官：用 Docker 里的 Maven 构建，再用 JRE 容器跑在 127.0.0.1:18310。
#
#   ./run.sh            构建（含单元测试）并启动
#   ./run.sh build      只构建 target/recruiter.jar
#   ./run.sh start      用已有 jar 启动（先停旧容器）
#   ./run.sh stop | logs | status
#
# 依赖：Docker；agent-solution 0.1.3 的本地 Maven 仓库（默认 ~/.cache/expert-bus/m2，
# 缺失时设 RECRUITER_M2_SOURCE=<ssh 主机>:<仓库路径> 自动拉取；其余缺的构件从 settings.xml 的镜像补）；总线凭据 ../.local/bus/caller.json；
# 模型 ~/.config/expert-bus/models.env（MODEL_BASE_URL、MODEL_API_KEY；模型名默认 deepseek-v4.1-flash，
# 可用 RECRUITER_MODEL_NAME 覆盖）。密钥只经环境变量进容器，不落盘、不进日志。
# 按步骤选人时招募官要回调服务的 rank 接口：服务地址默认 http://127.0.0.1:18300，用 RECRUITER_SERVICE_URL 覆盖。
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
DEMO="$(cd "$HERE/.." && pwd)"
M2="${RECRUITER_M2:-$HOME/.cache/expert-bus/m2}"
NAME="${RECRUITER_CONTAINER:-expert-bus-recruiter}"
PORT="${RECRUITER_PORT:-18310}"
MODELS="${MODELS_ENV:-$HOME/.config/expert-bus/models.env}"
CALLER="${RECRUITER_CALLER_FILE:-$DEMO/.local/bus/caller.json}"
MAVEN_IMAGE="${RECRUITER_MAVEN_IMAGE:-maven:3-eclipse-temurin-21}"
JRE_IMAGE="${RECRUITER_JRE_IMAGE:-eclipse-temurin:21-jre}"

fetch_m2() {
  if [ -d "$M2/com/openjiuwen/agent-core-ext-react-rails/0.1.3" ]; then
    return
  fi
  if [ -z "${RECRUITER_M2_SOURCE:-}" ]; then
    echo "缺少本地 Maven 仓库 $M2（需要 com.openjiuwen:agent-core-ext-react-rails:0.1.3）；" >&2
    echo "设 RECRUITER_M2_SOURCE=<ssh 主机>:<m2 路径> 后重试，或用 RECRUITER_M2 指向已有仓库。" >&2
    exit 1
  fi
  echo "拉取 Maven 仓库：$RECRUITER_M2_SOURCE -> $M2"
  mkdir -p "$M2"
  ssh "${RECRUITER_M2_SOURCE%%:*}" "cd '${RECRUITER_M2_SOURCE#*:}' && tar cf - ." | tar xf - -C "$M2"
}

build() {
  fetch_m2
  docker run --rm -v "$DEMO":/src -v "$M2":/m2 -w /src/recruiter "$MAVEN_IMAGE" \
    mvn -q -B -s settings.xml -Dmaven.repo.local=/m2 -Daether.lrm.enhanced.trackingFilename=_any_repo package
  echo "built $HERE/target/recruiter.jar"
}

stop() {
  docker rm -f "$NAME" >/dev/null 2>&1 || true
}

start() {
  [ -f "$HERE/target/recruiter.jar" ] || { echo "先运行 ./run.sh build" >&2; exit 1; }
  [ -f "$CALLER" ] || { echo "缺少 $CALLER（bus/busctl.py init）" >&2; exit 1; }
  if [ -f "$MODELS" ]; then
    set -a; . "$MODELS"; set +a
  else
    echo "没有 $MODELS：招募官只按规则探索" >&2
  fi
  export MODEL_BASE_URL="${MODEL_BASE_URL:-}" MODEL_API_KEY="${MODEL_API_KEY:-}"
  export MODEL_NAME="${RECRUITER_MODEL_NAME:-deepseek-v4.1-flash}"
  stop
  docker run -d --name "$NAME" -p "127.0.0.1:$PORT:18310" \
    --add-host host.docker.internal:host-gateway \
    -e RECRUITER_BIND=0.0.0.0 -e RECRUITER_PORT=18310 \
    -e RECRUITER_BUS_HOST=host.docker.internal \
    -e EXPERT_BUS_SERVICE="${RECRUITER_SERVICE_URL:-http://127.0.0.1:18300}" \
    -e RECRUITER_CALLER=/run/expert-bus/caller.json -e RECRUITER_TRIALS=/run/expert-bus/trials.json \
    -e MODEL_BASE_URL -e MODEL_API_KEY -e MODEL_NAME \
    -e RECRUITER_RUN_TIMEOUT_S="${RECRUITER_RUN_TIMEOUT_S:-240}" \
    -e RECRUITER_PACE="${RECRUITER_PACE:-1.0}" \
    -e OPENJIUWEN_EXECUTOR_TOOL_CALL_MAX_SIZE=32 -e OPENJIUWEN_EXECUTOR_BACKGROUND_MAX_SIZE=32 \
    -v "$CALLER":/run/expert-bus/caller.json:ro \
    -v "$DEMO/service/trials.json":/run/expert-bus/trials.json:ro \
    -v "$HERE/target/recruiter.jar":/app/recruiter.jar:ro \
    "$JRE_IMAGE" java -XX:+UseSerialGC -Xmx512m -jar /app/recruiter.jar >/dev/null
  for _ in $(seq 1 60); do
    if curl -sf --noproxy '*' "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
      curl -s --noproxy '*' "http://127.0.0.1:$PORT/api/health"; echo
      return
    fi
    sleep 0.5
  done
  echo "招募官没有在 30 秒内就绪：" >&2
  docker logs --tail 40 "$NAME" >&2
  exit 1
}

case "${1:-up}" in
  up) build; start ;;
  build) build ;;
  start) start ;;
  stop) stop ;;
  logs) docker logs -f "$NAME" ;;
  status) curl -s --noproxy '*' "http://127.0.0.1:$PORT/api/health"; echo ;;
  *) echo "usage: $0 [up|build|start|stop|logs|status]" >&2; exit 2 ;;
esac
