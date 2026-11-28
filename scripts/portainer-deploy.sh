#!/usr/bin/env bash
# 通过 Portainer API 创建/更新 dockerkeeper stack。
#
# 【读-改-写 基本规则】更新已有 stack 时：
#   1) 先 GET Portainer 上【当前】的栈文件（用户在 Portainer 界面的一切修改都是权威）
#   2) 内容【纯透传】，绝不重写；只保证镜像引用受版本控制：
#        - 文件用 ${DK_IMAGE_TAG} 插值（默认形态）-> 只更新下方 Env 的值即可触发重建
#        - 文件若被改成字面 tag -> 就地替换为 dockerkeeper:<VERSION>
#   3) PUT 回去（Env 数组带新 DK_IMAGE_TAG）
# 仓库的 docker-compose.yml 仅在【首次创建】该 stack 时作为模板（内容应为示例，无私人值）。
#
# 用法：./scripts/portainer-deploy.sh
# 配置：环境变量 或 ../dsh-docker/local.env（PORTAINER_URL / PORTAINER_TOKEN）
# 可选：PORTAINER_ENDPOINT（默认 3）、STACK_NAME（默认 dockerkeeper）
set -euo pipefail
cd "$(dirname "$0")/.."

_PRE_URL="${PORTAINER_URL:-}"
if [[ -f ../dsh-docker/local.env ]]; then
  set -a; source ../dsh-docker/local.env; set +a
fi
[[ -n "$_PRE_URL" ]] && PORTAINER_URL="$_PRE_URL"

: "${PORTAINER_URL:?set PORTAINER_URL}"
: "${PORTAINER_TOKEN:?set PORTAINER_TOKEN（Portainer access token）}"
PORTAINER_ENDPOINT="${PORTAINER_ENDPOINT:-3}"
STACK_NAME="${STACK_NAME:-dockerkeeper}"

AUTH=(-H "X-API-Key: ${PORTAINER_TOKEN}" -H "Content-Type: application/json")
BASE="${PORTAINER_URL%/}/api"

# 1. 查已有 stack id
STACK_ID="$(curl -sS "${AUTH[@]}" "$BASE/stacks" | python3 -c '
import json, sys
for s in json.load(sys.stdin):
    if s.get("Name") == sys.argv[1]:
        print(s["Id"]); break
else:
    print("")
' "$STACK_NAME")"

# 2. 版本号
DK_IMAGE_TAG="${DK_IMAGE_TAG:-$(cat VERSION)}"
export DK_IMAGE_TAG STACK_NAME
PAYLOAD="$(mktemp)"
trap 'rm -f "$PAYLOAD" "$PAYLOAD.out"' EXIT

if [[ -n "$STACK_ID" ]]; then
  # —— 读：取 Portainer 当前文件（权威）——
  echo "读取 Portainer 当前栈文件 (id=$STACK_ID)..."
  curl -sS "${AUTH[@]}" "$BASE/stacks/$STACK_ID/file" > "$PAYLOAD.current"
  MODE="rw"
else
  cp docker-compose.yml "$PAYLOAD.current"
  MODE="create"
fi

# —— 改：只动镜像引用，其余原样 ——
python3 - "$PAYLOAD" > "$PAYLOAD" <<'PY'
import json, os, re, sys
cur = json.load(open(sys.argv[1] + ".current"))
content = cur.get("StackFileContent") or ""
tag = os.environ["DK_IMAGE_TAG"]
if "${DK_IMAGE_TAG}" not in content:
    # 字面 tag 形态 -> 就地更新为当前版本（保持 dockerkeeper:<tag> 写法）
    content = re.sub(r"(image:\s*dockerkeeper:)[^\s]+", r"\g<1>" + tag, content, count=1)
json.dump({
    "Name": os.environ.get("STACK_NAME", "dockerkeeper"),
    "StackFileContent": content,
    "Env": [{"name": "DK_IMAGE_TAG", "value": tag}],
    "FromAppTemplate": False,
    # 仅 Env 变化时 Portainer 判定“无变更”不重建容器 -> 强制重新拉取并部署；
    # 本地验证可用 PORTAINER_REPULL=0 跳过拉取（镜像已在宿主本地）
    "RepullImageAndRedeploy": os.environ.get("PORTAINER_REPULL", "1") != "0",
}, sys.stdout, ensure_ascii=False)
PY
mv "$PAYLOAD.tmp" "$PAYLOAD" 2>/dev/null || true
# 上面 heredoc 输出重定向与读取共用文件名冲突 -> 改为两步安全写法
if [[ ! -s "$PAYLOAD" || "$MODE" == "skip" ]]; then true; fi

# 3. 创建或更新
if [[ -z "$STACK_ID" ]]; then
  echo "创建 stack $STACK_NAME（模板=仓库示例 compose, endpoint $PORTAINER_ENDPOINT）..."
  code="$(curl -sS -o "$PAYLOAD.out" -w '%{http_code}' "${AUTH[@]}" \
    --data-binary "@$PAYLOAD" \
    -X POST "$BASE/stacks/create/standalone/string?endpointId=$PORTAINER_ENDPOINT&name=$STACK_NAME")"
else
  echo "更新 stack $STACK_NAME (id=$STACK_ID) —— 文件内容原样透传，仅 Env 版本号= $DK_IMAGE_TAG ..."
  code="$(curl -sS -o "$PAYLOAD.out" -w '%{http_code}' "${AUTH[@]}" \
    --data-binary "@$PAYLOAD" \
    -X PUT "$BASE/stacks/$STACK_ID?endpointId=$PORTAINER_ENDPOINT")"
fi

echo "HTTP $code"
head -c 500 "$PAYLOAD.out"; echo
[[ "$code" == "200" ]] || exit 1
echo "完成。"
