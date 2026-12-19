# Miselink R4 定制内核发行

`smart` 的普通推送只做演练。只有受保护的 `smart-v主.次.补丁` 标签才会进入发行流程。不要用演练公钥配置生产客户端，不要为测试创建发行标签。

## 本地复核不需要生产密钥

从仓库根目录运行，使用 Go 1.27.5、Node 22+、Python 3 和 Linux binutils。三个目标都禁用 Cgo，使用 `with_quic,with_utls,with_clash_api`，Linux ARM64 以 ARMv8.0 为基线，不依赖 glibc 动态加载器。Mac 产物是 Mach-O，不声称 Linux 式静态链接，也没有 Apple Developer ID 公证。

```sh
set -eu
out=$(mktemp -d)
version=test-$(git rev-parse --short HEAD)
for platform in linux-arm64 linux-x64 darwin-arm64; do
  bash release/smart/build.sh "$platform" "$version" "$out"
done
go test -race -tags with_quic,with_utls,with_clash_api ./protocol/group ./option ./include
node --test release/smart/manifest.test.mjs
node release/smart/manifest.mjs rehearse "$out" "$version"
(cd "$out" && sha256sum -c SHA256SUMS)
python3 release/smart/probe.py "$version" "$out/sing-box-linux-x64"
python3 release/smart/probe.py "$version" qemu-aarch64 "$out/sing-box-linux-arm64"
```

`rehearse` 使用一次性内存密钥，只写出 `TEST-ONLY.pem`、`manifest.json` 和 `SHA256SUMS`。签名中的 `file:` URL 是绝对路径，移动目录后要在新目录重新演练并另核对新指纹。用 `openssl pkey -in "$out/TEST-ONLY.pem" -pubin -outform DER | openssl dgst -sha256` 核对 SPKI DER 指纹。不要往真实客户端的 `release.pem` 写入演练公钥。

ARM64 复核先独立核对原始文件的 SHA-256，再执行 `file`、`readelf -lW`、`readelf -dW`，应为 AArch64，无 INTERP、NEEDED。经授权在隔离 ARM64 Linux 机器原生复核时，去掉上面最后一行的 `qemu-aarch64`。探针只需普通用户，执行 `version`、`check -c stdin`，建立临时 UDS 并在回环随机端口做两次 SOCKS5 协商，最后退出；不写网关配置、不修改路由、不依赖外网。它不替代完整 CLI 更新、端口归属检查或目标网关测试。

## 正式发行需要独立信任根和直链

1. 在 Fork 启用 Actions，保护 `smart` 和 `smart-v*` 标签。预先创建 `smart-kernel-release` 环境，限制只能由受保护的发行标签部署，要求独立审核人批准并禁止自批。GitHub 的 `ref_protected` 单独不能证明规则强度。审核标签指向的提交、工作流和签名脚本。
2. 内核使用专用 Ed25519 密钥对，与 CLI 分开。在受控环境离线生成，私钥不入库、聊天或日志。仅将未加密 PKCS#8 PEM 放入该环境的 `KERNEL_PRIVATE_KEY` Secret。把独立核验的 SPKI 公钥 PEM 放入 `KERNEL_PUBLIC_KEY` 变量，并经独立可信渠道分发给客户端。私钥仅在签名步骤可用。生产不从下载包读取信任根。
3. 设置环境变量 `KERNEL_BASE_URL`（GitHub Environment variable），如 `https://downloads.example.org/kernel/`，结尾须有 `/`。启用版本目录不可覆盖策略。GitHub Release 下载链接会重定向，**不能直接交给 R4**。
4. 确认发行授权后才从 `smart` 的已审核提交创建版本标签。Actions 在 Linux ARM64、Linux x64、Apple Silicon 分别构建及执行探针。环境审批前，从该次运行的三个 `kernel-*` 工件提取裸文件，先暂存到 `${KERNEL_BASE_URL}${version}/sing-box-{linux-arm64,linux-x64,darwin-arm64}`。不要上传工件 ZIP。核对后批准。直链托管由站点管理员负责，工作流不持有站点写凭据。
5. 发行作业用禁止重定向的 HTTPS GET 比对全部文件，直接签名含末尾 LF 的 UTF-8 JSON 原始字节，外层 `payload` 和 `signature` 均为标准 Base64。签名覆盖版本、URL 和裸文件小写 SHA-256。`SHA256SUMS` 仅用于人工复核。独立步骤重验签名和文件后才创建 GitHub Release 归档，不设为 latest。缺密钥、错密钥、缺签名、字节或摘要变化均停止。
6. 从归档取出原样的 `manifest.json`，最后上传到同一版本目录。确认清单自身也能 HTTPS 直取、无重定向，再交给 R4。R4 不强制版本单调递增，需独立确认目标版本，防止误用旧清单。
