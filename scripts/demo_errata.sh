#!/usr/bin/env bash
# 勘误确认端到端剧本（对运行中的版房服务）。
#
# 用法：
#   BASE=http://localhost:8000 bash scripts/demo_errata.sh
#
# 默认针对 Docker Compose 起的 print_complete 服务：退样时版已拆，
# 勘误只更新正文/需字，重印按新稿领字。剧本依次演示：
#   前笔变长后后笔仍按原坐标定位、空白区间删除、区间重叠冲突拒收、
#   /runs 各印次开印正文快照、重印按新稿开新印次。
#
# 若另起了 RETURN_SORTS_ON=inspection_pass 的服务（如本地 8011），
# 可设 INSPECT_BASE 追加“留版页差额领还 + 缺字整笔退回”现场：
#   INSPECT_BASE=http://localhost:8011 bash scripts/demo_errata.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
INSPECT_BASE="${INSPECT_BASE:-}"

j() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }
say() { printf '\n==== %s ====\n' "$*"; }

# show_post URL JSON：打印 HTTP 状态码并美化 JSON 响应（4xx 也照常展示，不因 set -e 中断）
show_post() {
  local url="$1" payload="$2" resp code body
  resp=$(curl -sS -w $'\n__HTTP__%{http_code}' -X POST "$url" \
    -H 'Content-Type: application/json' -d "$payload")
  code="${resp##*__HTTP__}"
  body="${resp%$'\n'__HTTP__*}"
  echo "HTTP_STATUS=$code"
  printf '%s' "$body" | j
}

say "0. 清场（BASE=$BASE）"
curl -sS -X POST "$BASE/admin/reset" | j; echo

say "1. 登记活字与页 e1；正文「原 文甲乙」的 Unicode 下标：0=原 1=空格 2=文 3=甲 4=乙（长度 5）"
curl -sS -X POST "$BASE/sorts" -H 'Content-Type: application/json' \
  -d '{"sorts":{"原":3,"文":3,"甲":3,"乙":3}}' | j; echo
curl -sS -X POST "$BASE/pages" -H 'Content-Type: application/json' \
  -d '{"page_id":"e1","body":"原 文甲乙"}' | j; echo

say "2. e1 锁版开第 1 印次 -> 报印成（默认策略拆版归字）-> 抽检退样"
curl -sS -X POST "$BASE/pages/e1/lock" | j; echo
curl -sS -X POST "$BASE/pages/e1/printed" -H 'Content-Type: application/json' \
  -d '{"run_no":1}' | j; echo
curl -sS -X POST "$BASE/pages/e1/inspection" -H 'Content-Type: application/json' \
  -d '{"run_no":1,"ok":false,"reason":"甲字有误，需勘误"}' | j; echo

say "3. GET /errata/current —— 唯一可受理勘误的校样"
curl -sS "$BASE/errata/current" | j; echo

say "4. 勘误①：原坐标 [3,4) 是「甲」，替换为「甲甲」（本笔后正文变长）"
curl -sS -X POST "$BASE/errata" -H 'Content-Type: application/json' \
  -d '{"page_id":"e1","run_no":1,"start":3,"end":4,"replacement":"甲甲"}' | j; echo

say "5. 勘误②：仍按【原实印坐标】[4,5) 命中「乙」->「乙乙乙」（不随前笔平移）"
curl -sS -X POST "$BASE/errata" -H 'Content-Type: application/json' \
  -d '{"page_id":"e1","run_no":1,"start":4,"end":5,"replacement":"乙乙乙"}' | j; echo

say "6. 勘误③：区间 [1,2) 落在空白字符上，替换为空串（删空白；空白仍不占字）"
curl -sS -X POST "$BASE/errata" -H 'Content-Type: application/json' \
  -d '{"page_id":"e1","run_no":1,"start":1,"end":2,"replacement":""}' | j; echo

say "7. 冲突尝试：[3,5) 与已确认的 [3,4)/[4,5) 重叠 -> 409 并指出冲突笔"
show_post "$BASE/errata" \
  '{"page_id":"e1","run_no":1,"start":3,"end":5,"replacement":"冲突段"}'
echo
echo "--- 已确认勘误仍为 3 笔（冲突笔不落记录）---"
curl -sS "$BASE/errata?page_id=e1" | j; echo

say "8. GET /runs?page_id=e1 —— 第 1 印次 body 定格为开印时原始正文「原 文甲乙」"
curl -sS "$BASE/runs?page_id=e1" | j; echo

say "9. 请印重印：拆版页按新稿（原文甲甲乙乙乙）重新领字，开第 2 印次"
curl -sS -X POST "$BASE/pages/e1/reprint" | j; echo
echo "--- 第 2 印次开印正文快照即勘误合成稿 ---"
curl -sS "$BASE/runs?page_id=e1" | j; echo

if [ -n "$INSPECT_BASE" ]; then
  say "10. 留版策略服务 $INSPECT_BASE：清场后演示留版页差额领还"
  curl -sS -X POST "$INSPECT_BASE/admin/reset" | j; echo
  curl -sS -X POST "$INSPECT_BASE/sorts" -H 'Content-Type: application/json' \
    -d '{"sorts":{"甲":5,"乙":2}}' | j; echo
  curl -sS -X POST "$INSPECT_BASE/pages" -H 'Content-Type: application/json' \
    -d '{"page_id":"r1","body":"甲甲乙"}' | j; echo
  curl -sS -X POST "$INSPECT_BASE/pages/r1/lock" | j; echo
  curl -sS -X POST "$INSPECT_BASE/pages/r1/printed" -H 'Content-Type: application/json' \
    -d '{"run_no":1}' >/dev/null
  curl -sS -X POST "$INSPECT_BASE/pages/r1/inspection" -H 'Content-Type: application/json' \
    -d '{"run_no":1,"ok":false,"reason":"留版改稿"}' | j; echo

  echo "--- 勘误① [2,3) 乙->乙乙：现版乙 1、改后需 2，本次实领乙 1 枚 ---"
  curl -sS -X POST "$INSPECT_BASE/errata" -H 'Content-Type: application/json' \
    -d '{"page_id":"r1","run_no":1,"start":2,"end":3,"replacement":"乙乙"}' | j; echo
  echo "--- 勘误② [0,1) 甲->空：现版甲 2、改后需 1，本次实还甲 1 枚 ---"
  curl -sS -X POST "$INSPECT_BASE/errata" -H 'Content-Type: application/json' \
    -d '{"page_id":"r1","run_no":1,"start":0,"end":1,"replacement":""}' | j; echo

  say "11. 留版缺字整笔退回：新页 r2 用新字「丁」仅 1 枚且锁版占尽，[0,1) 丁->丁丁 需补 1 枚"
  curl -sS -X POST "$INSPECT_BASE/sorts" -H 'Content-Type: application/json' \
    -d '{"sorts":{"丁":1}}' | j; echo
  curl -sS -X POST "$INSPECT_BASE/pages" -H 'Content-Type: application/json' \
    -d '{"page_id":"r2","body":"丁"}' | j; echo
  curl -sS -X POST "$INSPECT_BASE/pages/r2/lock" | j; echo
  curl -sS -X POST "$INSPECT_BASE/pages/r2/printed" -H 'Content-Type: application/json' \
    -d '{"run_no":1}' >/dev/null
  curl -sS -X POST "$INSPECT_BASE/pages/r2/inspection" -H 'Content-Type: application/json' \
    -d '{"run_no":1,"ok":false,"reason":"缺字演练"}' >/dev/null
  echo "--- 缺字响应（HTTP 409 errata_shortage + shortages）---"
  show_post "$INSPECT_BASE/errata" \
    '{"page_id":"r2","run_no":1,"start":0,"end":1,"replacement":"丁丁"}'
  echo
  echo "--- 退回后 r2 勘误记录为空、正文仍为「丁」、库存丁 held=1 ---"
  curl -sS "$INSPECT_BASE/errata?page_id=r2" | j; echo
  curl -sS "$INSPECT_BASE/status" | python3 -c 'import sys,json; s=json.load(sys.stdin); print(json.dumps({"inventory":s["inventory"],"pages":[{"page_id":p["page_id"],"body":p["body"],"needs":p["needs"],"locked":p["locked"],"errata_count":p["errata_count"]} for p in s["pages"]]}, ensure_ascii=False, indent=2))'
fi

say "收尾. BASE=$BASE 总览（库存/页当前稿/勘误数/印次）"
curl -sS "$BASE/status" | j
echo
echo "演示完成。可打开 $BASE/docs 在 Swagger UI 上逐笔复现（勘误接口在「勘误」分组）。"
