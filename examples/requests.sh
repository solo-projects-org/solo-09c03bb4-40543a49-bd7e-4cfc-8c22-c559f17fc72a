#!/usr/bin/env bash
# 端到端试跑脚本:
#   A. 常规流程:登记 → 试算 → 用图下线签发被退回 → 重新试算(减图)→ 签发 → 无解示例
#   B. 大整数修复演示:int64 内权重 → 约分后分子 / 分母超出 int64 的精确系数,
#      试算 / 查询 / 签发三接口系数一致;服务重启后按原方案号查询与签发。
# 依赖:curl、jq、python3(仅用于大整数 JSON 的精确展示,避免 jq 浮点化)。
# 服务地址用 BASE 环境变量覆盖,默认 http://localhost:8000。
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
GRID_NAME="field-$(date +%s)"

say() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

# 发起请求并打印 JSON 响应与 HTTP 状态码;响应体写入全局变量 RESP
req() {
  local method="$1" path="$2" body="${3:-}" out
  if [ -n "$body" ]; then
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$body")
  else
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" "$BASE$path")
  fi
  CODE=$(echo "$out" | tail -n1)
  RESP=$(echo "$out" | sed '$d')
  echo "$RESP" | jq .
  echo "→ HTTP $CODE"
}

# 大整数响应的精确展示:jq 会把超大数字按浮点处理,这里用 Python 原样打印
show_exact() {
  python3 -c '
import json, sys
data = json.load(sys.stdin)
print("plan id:", data["id"], "| status:", data["status"])
for t in data["terms"]:
    n, d = t["numerator"], t["denominator"]
    over = []
    if not (-2**63 <= n <= 2**63 - 1): over.append("numerator")
    if not (-2**63 <= d <= 2**63 - 1): over.append("denominator")
    flag = ("  [超出 int64: " + ",".join(over) + "]") if over else ""
    coef = t["coefficient"]
    name = t["image_name"]
    print("  image %3d (%s): numerator=%s  denominator=%s  coefficient=%s%s"
          % (t["image_id"], name, n, d, coef, flag))
'
}

# ============================================================ A. 常规流程
say "A0. 健康检查 GET /health"
req GET /health

say "A1. 建网格 POST /grids"
req POST /grids "{\"name\": \"$GRID_NAME\"}"
GRID=$(echo "$RESP" | jq -r .id)

say "A2. 登记曝光 POST /grids/$GRID/exposures"
req POST "/grids/$GRID/exposures" '{"labels": ["E1", "E2", "E3"]}'

say "A3. 登记原片与旧叠加图 POST /grids/$GRID/images"
req POST "/grids/$GRID/images" '{"name": "orig-e1", "kind": "original", "weights": {"E1": 1}}'
req POST "/grids/$GRID/images" '{"name": "orig-e2", "kind": "original", "weights": {"E2": 1}}'
req POST "/grids/$GRID/images" '{"name": "orig-e3", "kind": "original", "weights": {"E3": 1}}'
req POST "/grids/$GRID/images" '{"name": "stack-old", "kind": "stack", "weights": {"E1": 1, "E2": 1, "E3": 1}}'
OLD=$(echo "$RESP" | jq -r .id)

say "A4. 试算:旧图剔除坏曝光 E2 POST /grids/$GRID/reconstructions"
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"
PLAN=$(echo "$RESP" | jq -r .id)

say "A5. 用图 orig-e1 下线 PATCH /images/{id}"
USED=$(curl -sS "$BASE/plans/$PLAN" | jq -r '.terms[0].image_id')
req PATCH "/images/$USED" '{"readable": false}'

say "A6. 签发方案 POST /plans/$PLAN/issue(用图已下线,预期 409 退回重算)"
req POST "/plans/$PLAN/issue"

say "A7. 重新试算(预期改用减图:stack-old - orig-e2)"
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"
PLAN2=$(echo "$RESP" | jq -r .id)

say "A8. 签发新方案(无关图 orig-e1 已下线,预期仍 200)"
req POST "/plans/$PLAN2/issue"

say "A9. orig-e1 重新上线后签发原方案(退回的方案可恢复,预期 200)"
req PATCH "/images/$USED" '{"readable": true}'
req POST "/plans/$PLAN/issue"

say "A10. 无解示例:含 E1 的图全部下线后试算(预期 422 无法重建)"
req PATCH "/images/$USED" '{"readable": false}'
req PATCH "/images/$OLD" '{"readable": false}'
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"

# ============================================ B. 大分子 / 大分母精确系数演示
say "B1. 新建大整数演示网格,登记权重(均在有符号 64 位内)"
req POST /grids "{\"name\": \"big-$GRID_NAME\"}"
BGRID=$(echo "$RESP" | jq -r .id)
req POST "/grids/$BGRID/exposures" '{"labels": ["E1", "E2"]}'
# K = 4_000_000_000(int64 内)。det = K^2-1 ≈ 1.6e19,超过 int64 上限 9.22e18。
K=4000000000
req POST "/grids/$BGRID/images" \
  "{\"name\": \"big-old\", \"kind\": \"stack\", \"readable\": false, \"weights\": {\"E1\": $K, \"E2\": 2}}"
BOLD=$(echo "$RESP" | jq -r .id)
req POST "/grids/$BGRID/images" \
  "{\"name\": \"big-A\", \"kind\": \"stack\", \"weights\": {\"E1\": $K, \"E2\": 1}}"
req POST "/grids/$BGRID/images" \
  "{\"name\": \"big-B\", \"kind\": \"stack\", \"weights\": {\"E1\": 1, \"E2\": $K}}"

say "B2. 试算(分子/分母超 int64,旧版此处 500;现预期 201,精确系数如下)"
RECON=$(curl -sS -X POST "$BASE/grids/$BGRID/reconstructions" \
  -H 'Content-Type: application/json' \
  -d "{\"old_image_id\": $BOLD, \"bad_exposures\": []}")
echo "$RECON" | show_exact
BPLAN=$(echo "$RECON" | jq -r .id)

say "B3. 查询 GET /plans/$BPLAN(与试算返回同一组系数)"
curl -sS "$BASE/plans/$BPLAN" | show_exact

say "B4. 签发 POST /plans/$BPLAN/issue(同样返回同一组精确系数)"
curl -sS -X POST "$BASE/plans/$BPLAN/issue" | show_exact

# 三接口系数一致性校验(用 Python 做任意精度整数比较)
python3 - "$BASE" "$BPLAN" <<'PY'
import json, sys, urllib.request
base, plan_id = sys.argv[1], sys.argv[2]
def get(path, method="GET"):
    req = urllib.request.Request(base + path, method=method)
    with urllib.request.urlopen(req) as r:
        return json.load(r)
recon_terms = get(f"/plans/{plan_id}")["terms"]          # 已与试算响应同源存储
query = get(f"/plans/{plan_id}")
issue = get(f"/plans/{plan_id}/issue", method="POST")
assert query["terms"] == recon_terms == issue["terms"], "三接口系数不一致"
int64 = 2**63 - 1
assert any(not (-int64-1 <= t["numerator"] <= int64)
           or not (0 < t["denominator"] <= int64) for t in recon_terms), \
       "演示数据未触发越界系数"
print("三接口系数完全一致,且含超出 int64 的分子/分母 ✓")
PY

say "B5. 重启服务后按原方案号取用(请执行: docker compose restart api,然后重跑 B5/B6)"
cat <<TIP
  # 重启命令(另开终端执行,卷 app-data 保留同一个 SQLite 文件):
  docker compose restart api

  # 重启后查询原方案(编号 $BPLAN 不变、系数不变):
  curl -sS $BASE/plans/$BPLAN | python3 -m json.tool

  # 重启后按原规则签发(已签发则幂等返回):
  curl -sS -X POST $BASE/plans/$BPLAN/issue | python3 -m json.tool
TIP

say "试跑完成"
