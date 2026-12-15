# best-cf-ips 家寬出口整合：設計與可行性審計

日期：2026-12-15
狀態：設計稿，未實施。實施須用戶裁決，commit/push 走用戶之手。

## 1. 目標

路由器上切任何一份 OpenClash（Mihomo）YAML 訂閱，該配置同時帶：

1. best-cf-ips 優選 IP 池：主池 jp-pool（cap 50）+ B 池 jp-pool-b（offset 50），候選總量約 2,300 在背後輪換，面板只顯示入池節點。
2. 家寬出口：home-pool provider，家寬選擇 + AI自動（url-test）兩組，AI 分流走家寬。
3. 原訂閱節點與規則保留，優選池與家寬為外加組，掛進節點選擇。

非目標：通用 base64/URI 訂閱、sing-box JSON、手機客戶端（手機直接拉 app-6f1 訂閱已含家寬節點）。

## 2. 現行基線（審計依據）

- jp-pool-sync v19（27,330 字節，sha256 `182ca5044700e298341f528895be6d72b31ae8340463a66f681663864fe75851`，遠端 main `1135ad1`）：拉 top100-jp + top50-jp-speed，探索 countrymerge/zip 合併 JP 約 2,300、300/小時輪換，HK/CN 註冊地排除、trace JP 優先、收藏 ★/自動 ☆、黑名單、longlived 建議、事務提交與 API 失敗回滾、單實例鎖。
- 配置補丁現行邏輯（`plan_config`）：只補「自動選擇」「節點選擇」兩組為 `use: <provider>`，補 file 型 proxy-providers 段；模板克隆配置內第一個 VLESS 節點，UUID 只在路由器本地讀。
- 覆寫掛載：`/etc/openclash/custom/openclash_custom_overwrite.sh` 在配置生成後、核心啟動前跑 `jp-pool-sync.py --config "$CONFIG_FILE" --cap 50 --no-api`。cron 主池每小時 17 分 cap 50；B 池 cron `18 2,8,14,20`、offset 50、只更新文件池。
- CFAPEX-Home：Worker app-6f1 / app.tamagawa.eu.org，家寬鏈路已真機驗證（HTTPS 出口志願者家寬、學術 NAT 分開標註），池子 GitHub pipeline 每 30 分鐘刷新、每國上限 40（2026-12-15 由 2 小時/20 改，KV 每輪只寫 2 次，96 次/天，遠低於免費 1000 次/天），訂閱 path 帶簽名 26 小時過期，家寬自動 url-test 180 秒（2026-12-15 由 600 改，死節點 3 分鐘內淘汰）、超時 10 秒，AI 分流走家寬（ai-route.py 掛覆寫）。

## 3. 設計

### 3.1 邊界：腳本進倉，秘密與節點不進倉

best-cf-ips 是公開倉。進倉的只有無秘密腳本與文檔：

- `tools/home-pool-sync.py`（新）
- `tools/jp-pool-sync.py`（現行，擴全配置覆蓋）
- README 增家寬一節：安裝、卸載、秘密邊界。

不進倉：訂閱地址、簽名 path、UUID、面板密碼、家寬節點連結、志願者出口 IP 清單。訂閱地址只存路由器本地配置文件（600 權限），腳本運行時讀，永不打印。

### 3.2 home-pool-sync.py

- 輸入：本地配置中的 app-6f1 訂閱 YAML 地址（經本機 SOCKS 代理下載，直連國外站會超時，沿用 openclash-sub-update.py 的代理下載法）。
- 處理：解析訂閱 YAML，抽 JP-學術、JP-家寬、US-家寬節點（按名稱標註分類），保留國旗與學術/家寬標註；節點數異常（為 0 或驟降）判失敗。
- 輸出：原子寫 `/etc/openclash/proxy_provider/home-pool.yaml`；失敗保留舊池、非零退出、寫日誌，絕不清空。
- 配置補丁：給目標 YAML 補 home-pool provider 定義、新建「家寬自動」（url-test，180 秒、超時 10 秒、健康檢查 chatgpt expected-status 排除 403）與「家寬選擇」（select，首項家寬自動）兩組；AI選擇/AI自動歸 ai-route.py，home-pool 不建 AI 組（否則 ai-route 誤判已存在跳過 AI 規則，2026-12-15 實證），掛進「節點選擇」；已有同名組則更新 use，不重複建。
- 刷新：路由器 cron 每小時 :10/:40 只更新家寬源訂閱一份（校驗通過才替換）並緊接 home-pool-sync 抽取，失敗保留舊 provider；跟 pipeline 30 分鐘節奏對齊，簽名 path 26 小時過期在刷新窗口內自動續上；覆寫掛載時只補配置、不拉訂閱（避免啟動慢），provider 文件由 cron 維護。

### 3.3 jp-pool 全配置覆蓋

- 覆寫掛載改為對 `$CONFIG_FILE` 依次跑：jp-pool 主池 cap 50、jp-pool-b offset 50、home-pool 配置補丁、ai-route.py。任一步失敗不阻斷核心啟動，舊 provider 文件保留。
- 「節點選擇」重寫時必須保留家寬選擇、AI選擇等外加組（2026-12-15 已在路由器修過一次保留家寬選擇，整合時把該修法收回倉內腳本，消除路由器與倉內分叉）。
- B 池組名獨立（如「自動選擇B」），不與主池「自動選擇」撞名；兩池 provider 名 jp-pool / jp-pool-b 不變。

### 3.4 模板前提

優選池克隆配置內第一個 VLESS 節點作模板。純 SS/Trojan 配置無 VLESS 模板：優選池跳過並日誌告警，家寬組照常加。模板漂移（UUID/WS path 變）時下一輪同步自動跟隨新模板。

## 4. 可行性審計

### 4.1 可行，依據

- provider + 策略組補丁已在 jp-pool 上真機運行多日，覆寫掛載解決訂閱再生沖補丁；home-pool 是同一機制的第二個 provider，無新技術風險。
- 家寬訂閱 YAML 已含完整節點定義，抽節點寫 provider 是文本搬運，不需要新協議實現；SSTP 撥號仍在 Worker 側，路由器不新增撥號邏輯。
- 簽名過期有 26 小時窗口，2 小時刷新冗餘充足；pipeline 漏跑時舊池保留，家寬組不消失。

### 4.2 風險與對策

| 風險 | 對策 |
|---|---|
| 訂閱地址泄漏進公開倉 | 地址只存路由器本地 600 文件；腳本與文檔不含地址；入倉前 grep 守門（簽名 path、UUID 形態串零命中才推） |
| 覆寫掛載跑太久拖慢啟動 | 覆寫只補配置不拉訂閱；jp-pool 同步約 1 分鐘為現行已知行為，B 池與 home 補丁為本地文本操作，增量秒級 |
| 組名衝突（訂閱自帶家寬選擇/AI自動） | 同名組更新 use 不重建；補丁前備份 `.bak-homepool`；舊節點名在組外被引用則中止補丁（沿用 jp-pool 守門） |
| 訂閱 YAML 結構漂移 | 解析失敗保留舊池 + 日誌；節點數門檻守門，不寫空池 |
| 路由器腳本與倉內分叉 | 整合第一步先把路由器現行 jp-pool-sync（含國旗前綴、保留家寬選擇修法）回讀入倉，再在其上擴；VM 影子 v19 已落後路由器，不得以影子為準 |
| API 重載配置斷接管 | 沿用鐵律：配置補丁後只提示 LuCI 重啟，provider 更新走 PUT /providers，不 API 重載配置 |
| 家寬健康檢查打爆志願者 | 家寬自動 180 秒、lazy、超時 10 秒；志願者節點失效快，180 秒是淘汰速度與負擔的平衡 |

### 4.3 未驗證項（實施時逐項真機驗）

1. 非 app-6f1 的第三方 YAML 配置上三池同時補丁、切換後組齊全。
2. 純 SS/Trojan 配置優選池跳過、家寬組正常。
3. 訂閱地址失效時舊 home-pool 保留、面板家寬組不消失。
4. 覆寫總耗時實測。

## 5. 實施順序（裁決後）

1. 路由器現行 jp-pool-sync 回讀入倉，消除分叉。
2. home-pool-sync.py 寫入倉 + 路由器本地配置 + cron，單配置真機驗。
3. 覆寫掛載擴三池 + ai-route，切兩份不同訂閱驗全配置覆蓋。
4. README 家寬節（安裝/卸載/秘密邊界），入倉 push 走用戶之手。

## 6. 結論

技術可行，無需新協議或新服務，全部復用已真機驗證的 provider 補丁、覆寫掛載、代理下載三件套。主要工作量在組名衝突守門與路由器/倉內分叉收斂，風險可控。
