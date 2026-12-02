#!/bin/bash
# 自武装盯盘线：轮询线上版本，升到 v2.0.14 后立即把 159311 的
# alert_below=1.20 写进线上配置（PUT /api/config），并验证。
# 用途：线上服务器 auto-deploy 今晚延迟，代码部署后配置仍需远程写入。
set -u
BASE="http://175.178.156.176:8000"
LOG=/tmp/arm_alertline.log
echo "$(date '+%H:%M:%S') 启动自武装盯视线巡检" >> "$LOG"

for i in $(seq 1 720); do
  v=$(curl -s --max-time 10 "$BASE/api/version" 2>/dev/null | python3 -c "import json,sys; print((json.load(sys.stdin).get('data') or {}).get('label',''))" 2>/dev/null)
  if echo "$v" | grep -qE "2\.0\.1[4-9]|2\.0\.[2-9]"; then
    echo "$(date '+%H:%M:%S') 线上已部署: $v，开始写配置" >> "$LOG"
    curl -s --max-time 15 "$BASE/api/config" | python3 -c "
import json, sys
d = json.load(sys.stdin)
cfg = d.get('data') or d
for it in cfg['etf']['pool']:
    if it['code'] == '159311':
        it['alert_below'] = 1.2
        it['alert_below_note'] = '减半纪律线：跌破1.20先减一半仓位（12-01买入1.247，12-02执行）；不破继续持有'
print(json.dumps(cfg, ensure_ascii=False))
" > /tmp/online_cfg.json
    code=$(curl -s -o /tmp/arm_resp.json -w "%{http_code}" --max-time 20 -X PUT "$BASE/api/config" \
      -H "Content-Type: application/json" --data-binary @/tmp/online_cfg.json)
    echo "$(date '+%H:%M:%S') PUT /api/config -> $code" >> "$LOG"
    if [ "$code" = "200" ]; then
      ok=$(curl -s --max-time 15 "$BASE/api/config" | python3 -c "
import json, sys
cfg = (json.load(sys.stdin).get('data') or {})
it = next((x for x in cfg['etf']['pool'] if x['code']=='159311'), {})
print(it.get('alert_below'))
")
      echo "$(date '+%H:%M:%S') 验证线上 159311 alert_below = $ok" >> "$LOG"
      if [ "$ok" = "1.2" ]; then
        echo "$(date '+%H:%M:%S') ✅ 盯盘线已在线上生效（159311 跌破 1.20 预警减半）" >> "$LOG"
        exit 0
      fi
    fi
    echo "$(date '+%H:%M:%S') ⚠️ 写入或验证失败，10 分钟后重试" >> "$LOG"
  fi
  sleep 60
done
echo "$(date '+%H:%M:%S') ❌ 12 小时内未等到 v2.0.14 部署" >> "$LOG"
