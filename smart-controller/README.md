# smart 出站

在仓库根目录用 Go 1.26.11 或更高版本构建，另开一个终端运行 Python 3.11+ 控制器。无需 pip。示例的 `a`、`b` 都直连，便于检查日志和断连回退；部署时用实际节点替换它们。

```sh
python3 smart-controller/controller.py --listen tcp://127.0.0.1:9909
```

```sh
go build -o ./sing-box ./cmd/sing-box
./sing-box check -c smart-controller/config.example.json
./sing-box run -c smart-controller/config.example.json
```

在第三个终端运行 `curl --proxy socks5h://127.0.0.1:1080 https://example.org/`。停止控制器后再请求，日志应显示 `outbound/direct[a]`。重启后客户端按 250 ms 到 30 s 指数退避自动重连。

遥测包含目标域名或 IP。TCP 无认证、无加密，限可信回环地址或受保护的隧道。单机可将 `--listen` 和 `controller_addr` 同时改为 `unix:///run/user/1000/smart.sock`，父目录须已存在且只允许当前用户访问。一个控制器实例只用于同一组节点，所有客户端共享按 tag 学习的窗口。

## 选路和协议

`fallback_outbound` 默认取首个候选，必须在 `outbounds` 内。策略缺失、连接断开或控制器静默 20 秒时，新请求绕过粘性缓存，优先走回退节点；不支持该网络时用首个兼容节点。既有连接不迁移。`sticky_ttl` 默认 0（禁用），开启后按网络和 eTLD+1 或 IP 固定节点至过期或被淘汰，最多 4096 项。策略更新不驱逐粘性记录。`sample_rate` 默认 1，设为 0 可跳过统计包装，不影响选路。

每个方向一行一个 JSON。Go 端在关闭或建连失败时投递，队列最多 1024 条，满则丢弃。`handshake_us` 是子出站拨号或创建包连接的耗时，不含返回后延迟执行的握手；`ttfb_us` 从拨号开始计至首个收到的字节，0 表示未收到。`duration_us` 也从拨号开始计。`up` / `down` 为字节数。状态为 `ok`、`dial_error`、`io_error` 或 `close_error`。

```json
{"target":"www.example.org","site":"example.org","network":"tcp","tag":"b","handshake_us":125,"ttfb_us":1069,"up":79,"down":61,"duration_us":1311,"status":"ok"}
```

控制器连接时发送当前快照，之后每 5 秒用最近 4096 条样本更新一次。`WindowBandit` 对吞吐和首字节速度打分，对异常扣 3 分，用 4 个中性先验样本平滑均值。可替换 `OnlineScorer.snapshot`，或给 `Controller` 注入异步 `archive(line)` 保存原始行。

```json
{"feature_weights":{"a":{"bias":0.1},"b":{"bias":0.05,"network:tcp":0.02,"bucket:0":0.2}},"context_buckets":{"example.org":"0"},"epsilon":0.1}
```

Go 端原子替换整份快照（单行上限 1 MiB）。每个候选的分数为 `bias`、`network:<网络>`、`bucket:<分桶>` 三项之和，未配置的权重计 0。平分优先回退节点。缓存未命中时以 `epsilon` 概率在兼容节点中均匀探索。

## 验证

```sh
go test ./protocol/group ./option ./adapter/outbound ./include
go test -race ./protocol/group
go test -bench Smart -benchmem ./protocol/group
python3 -B -m unittest discover -s smart-controller -v
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o sing-box-linux-arm64 ./cmd/sing-box
file sing-box-linux-arm64
```
