# muse-probe — 2026-12-12 真機驗證素材

對 **muse-code 1.4.28**(binary build `6e0a20b82fdab9e08ea5fa21cb894d1ef1d7e14c`,
echo provider,未登入)跑的 live probes 與 schema dump 殘留物。裁決結論見
`docs/MUSE_PROVIDER_SPEC.md` §5。

## 內容

- `msp_probe.py` — probe driver:spawn `muse serve`,逐 frame 記錄 tx/rx 成 NDJSON fixture
  (每行 `{dir: tx|rx, ts, frame}`)。
- `q3_overlap.py` — Q3 併發補測 driver:兩個 session 同一條連線、turn/start 不等前者完成,
  驗證 concurrent foreground turns(產出 q3overlap fixture)。
- `fixtures/*.ndjson` — live wire 捕捉:
  - `basic-*` — handshake(含缺 clientInfo 的 -32602)+ 單 turn 事件流
  - `bigframe-*` — 大 frame 實測(最大 rx frame 67,696 bytes > 64 KiB,證明 _stream_limit hook 必要)
  - `multi-*` — 兩 session 一連線(循序 turns)
  - `approval-*` — approvalMode onRequest(echo 開不出真 approval,無 approval/request frame)
  - `q3overlap-*` — 跨 session 併發 foreground turns,13 次 A/B 交錯,零協定錯誤
- `schema-stable.manifest.json` / `schema-exp.manifest.json` — 兩份 schema dump 的 manifest。

## 完整 schema dump(未入庫,可重生)

完整的 `msp.schema.json`(stable ~數 MB、experimental 更大)不入庫,隨時可重生:

```
muse schema generate-json-schema --out DIR                  # stable
muse schema generate-json-schema --out DIR --experimental   # experimental
```

重生後以 fingerprint 驗明正身(initialize result 的 schema.fingerprint 應一致):

- stable:    `sha256:ae5eb5f0dea7d3019da71f157f9e703120d4d43648fdd367bef9d15218e21ed5`
- experimental:`sha256:1ba3f8029685a56a7c39c2154bc03a19806cf2849b9bf3896c0257baaf134ba4`
- binary build:`6e0a20b82fdab9e08ea5fa21cb894d1ef1d7e14c`(muse-code 1.4.28)
