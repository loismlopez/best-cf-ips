# 同类项目：Cloudflare 优选 IP API（IPv4）

复刻 `LancelotRar/best-cf-ips` 的 `best-cf-ip-scanned-top*.txt`。
只用 Python 标准库，无需 Go、无需装包。

## 它到底是怎么做出来的

原仓库里**没有扫描器**，只有一个 star-history workflow，扫描在仓外跑完再 push。
每次提交都是 `top cf ips updated … [skip ci]`，5 个文件全量重写，
top20 ⊂ top50 ⊂ top100 ⊂ top200 ⊂ top400，首行带时间戳。
README 写“每 6 小时更新、按延迟排序”，实测 commit 间隔约 10 小时。

本项目把仓外那一步补齐，分三段：

```
sources.txt（7 个公开优选源）
    ↓ collect.py：拉取 → 正则提 IPv4:port → 去重 → 分流 104.*
candidates_all.txt（104 条，按 IP:port 计；去重 IP 是 102 个）/ no104（89）/ only104（15）  ← 2026-11-18 实测数
    ↓ scan.py：TCP connect 测延迟（默认 3 轮）→ /cdn-cgi/trace 取国家码 → 排序
result.csv（全量：延迟/丢包/速度/colo/国家）
    ↓ 切片
best-cf-ip-scanned-top20/50/100/200/400.txt  ← 格式与原项目一致
```

### 两种“优选”别混了

| 文件 | 做法 | 排序依据 |
| --- | --- | --- |
| `best-cf-ip-collected.txt`（原项目已取消） | 聚合多个公开源，去重 + 标国家 | 上游顺序，无实测 |
| `best-cf-ip-scanned-top*.txt`（本项目复刻） | 实测候选 IP 的延迟 | **延迟升序** |

另外一个常见工具 `XIU2/CloudflareSpeedTest` 默认是另一口径：
先延迟排序，再对前 N 名下载测速，最后**按下载速度排序**。
想复刻 Lancelot 就别用默认：`scan.py` 默认只测延迟、不测下载；
想按速度排，再加 `--speed-test 20 --sort speed`。

### 按下载速度排（日本专测，`-jp-speed` 文件）

`scan.py --input candidates_jp_no104.txt --speed-test 50 --sort speed --out-suffix jp-speed --result-file result-jp-speed.csv`：
对日本候选池（`candidates_jp.txt` 去 104 后）先按延迟取前 50 名，各下 1MB 测速度，
再按速度降序排，出一套 `best-cf-ip-scanned-top{20,50,100,200,400}-jp-speed.txt`
（首行带 `by download speed`）+ `result-jp-speed.csv`。延迟≠速度：延迟最低的不一定下载最快。
文件里的 `#JP` 是候选池归属（日本池），不是 Runner 实测落点——同一 IP 从 Runner 测常落 US，
如地区文件日本第一的 `108.162.198.3`，Runner 测落 SEA、速度 12.79Mbps，从中国测才落 JP；
实测落点见 `result-jp-speed.csv` 的 country 列。不能按实测国家过滤：那样会把 `108.162.198.3`
这类最快的踢掉，剩下只有约 1Mbps 的东京段 IP。
旧的全局 `-speed` 文件已停更、由 workflow 自动删掉，只留日本版。

速度模式只跑在 GitHub Runner 上（美国视角，仅供参考），不走本地——
本地一直开 OpenClash 时 TCP 会被透明接管，延迟假低（实测最快 0.65ms）、
trace 全 N/A，测出的速度也不是直连速度。

### 104 开头段

`过滤 104 开头`有两种意思，结果差很多，`collect.py` 三种都出，你自己选：

- `candidates_all.txt`：104 条（按 IP:port 计，同一 IP 的 443/8443 算两条）
- `candidates_no104.txt`：去掉 104.*，剩 89 条
- `candidates_only104.txt`：只留 104.*，剩 15 条

而原项目 top100 里 104.* 占 78 条。`run.sh` 顶部 `FILTER` 改一行即可切换。

## 部署在 GitHub 上自动运行（默认）

推一次，之后每 6 小时 GitHub Actions 自动跑 `collect.py + scan.py`，
有变化自动提交，不用你家电脑开着。

```bash
git init && git add . && git commit -m "init"
git remote add origin git@github.com:<你>/<仓>.git
git push -u origin main
```

推完去仓库 Actions 页点一次 `update` → `Run workflow` 手动跑一遍，
确认绿了、文件生成了，之后定时任务就接管了。
cron 是 `0 */6 * * *`，在 `.github/workflows/update.yml` 里改。

之后别人就能直接用 raw 链接当优选源，例如：

```
https://raw.githubusercontent.com/<你>/<仓>/main/best-cf-ip-scanned-top100.txt
```

注意：排名是 GitHub Runner 那条线路（Azure 机房）测出的，
不是你家宽带的排名。这是部署在 GitHub 上自动运行的代价。

## 本地跑（只用来调试，不参与定时）

```bash
chmod +x run.sh
./run.sh                 # 默认 FILTER=all
FILTER=no104 ./run.sh    # 去掉 104.* 再测
```

输出：`result.csv` + `best-cf-ip-scanned-top20.txt` 等。
只想要前 20 名做下载测速复核：

```bash
python3 scan.py --input candidates_all.txt --speed-test 20 --sort speed
```

本地开 OpenClash 时上面这条别跑，测出来不准（见“按下载速度排”一节）；
`run_local.sh` 里的速度测试同样只在直连时有效。

本地别和 Actions 同时推同一批文件，会打架。定时只走 Actions。

## 接到 CFPilot / edgetunnel / cfnew

- CFPilot 桌面“优选 → 手动优选上传”：把 `best-cf-ip-scanned-top100.txt` 的内容粘进去回填。
- edgetunnel 自定义订阅汇聚 / cfnew 优选 IP 来源 URL：直接填上面那条 raw 链接。
- 只取前 20/50 就够用，多选重复，没必要全量都填。

## 坑

- 延迟极低（<1ms）= 走了代理，先关代理再测，否则排名全是假的。
- 并发别太高，HTTPing 本质是扫描行为，并发过高会被运营商/CF 临时限流，
  表现为后半程可用 IP 越来越少，停一会儿又恢复。
- 源会变：`sources.txt` 里的地址失效、内容格式变了，`collect.py` 会打印 `FAIL`，
  不杀整批，但总数会掉，跑完看一眼计数。
- 国家码来自 `/cdn-cgi/trace` 的 `loc=`，是 IP 实际落到的机房国家，
  同一个 IP 不同运营商解析出的国家可能不同，这是 Cloudflare anycast 的正常现象。
- trace 失败的 IP 记 `N/A`，只留在 `result.csv` 里备查，不进 top 文件。
  首跑 72 条里就有 7 条 N/A，全是最慢的 141–199ms 那批。

## 路由器优选池 + 家宽出口（tools/）

`tools/jp-pool-sync.py` 把本仓优选 IP 同步成 OpenClash/Mihomo 的 jp-pool provider（收藏、黑名单、活反馈轮换、探索扩源）；`tools/home-pool-sync.py` 把本地 CFAPEX-Home 订阅 YAML 里的家宽/学术节点抽成本地 home-pool provider，并给任意 OpenClash YAML 配置补家宽自动/家宽选择组（AI选择归 ai-route）。两者挂 OpenClash 自定义覆写后，切任何 YAML 订阅都带优选池与家宽出口。设计与审计见 `docs/home-exit-integration.md`。

秘密边界：脚本无秘密可公开；订阅地址、签名 path、UUID、家宽节点只在路由器本地文件间移动，永不进仓、永不打印。

安装（路由器 SSH）：

```sh
cp tools/jp-pool-sync.py tools/home-pool-sync.py /etc/openclash/
chmod +x /etc/openclash/jp-pool-sync.py /etc/openclash/home-pool-sync.py
python3 /etc/openclash/home-pool-sync.py
# cron: 主池每小时 17 分；家宽源订阅每小时 :10/:40 更新后抽取（pipeline 30 分钟刷池、每国上限 40，家宽自动 180 秒测速）
echo '17 * * * * python3 /etc/openclash/jp-pool-sync.py --cap 50 >>/tmp/jp-pool-sync.log 2>&1' >> /etc/crontabs/root
echo '10,40 * * * * python3 /etc/openclash/openclash-sub-update.py --apply --only <家宽源订阅名> >>/tmp/home-refresh.log 2>&1 && python3 /etc/openclash/home-pool-sync.py --source /etc/openclash/config/<家宽源订阅名>.yaml >>/tmp/home-refresh.log 2>&1' >> /etc/crontabs/root
# 覆写挂载：在 openclash_custom_overwrite.sh 的 exit 0 前加三行
# python3 /etc/openclash/jp-pool-sync.py --config "$CONFIG_FILE" --cap 50 --no-api >>/tmp/jp-pool-sync.log 2>&1
# python3 /etc/openclash/home-pool-sync.py --patch-only --config "$CONFIG_FILE" >>/tmp/home-pool-sync.log 2>&1
```

卸载（路由器 SSH）：删 cron 两行、删覆写挂载两行、删 `/etc/openclash/jp-pool-sync.py`、`/etc/openclash/home-pool-sync.py` 与 provider 文件 `jp-pool.yaml`、`home-pool.yaml`，LuCI 重启 OpenClash 即恢复原订阅配置。
