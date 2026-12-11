# 群晖 NAS 加入 Headscale 一键配置

## 文件

- `NAS-Tailscale-Setup.exe`：打包好的 GUI 程序，在 GitHub Releases 中下载
- `nas_setup.py`：源码

## 功能

填好 NAS 和 Headscale 信息后，一键完成：

1. SSH 登录群晖，检查管理员权限、Docker、python3
2. 检查/创建 `/dev/net/tun`，并安装开机自启脚本
3. 安装本机回环代理和开机自启脚本（代理到你自己填写的 Headscale host:port）
4. 创建持久化状态目录 `/volume1/docker/tailscale/state`
5. 删除旧的 `ts` 容器，用固定参数重建并启动
6. 等待节点上线，显示 Tailscale IP 和状态
7. 可选：SSH 到 Headscale 服务器，自动找到新节点并审批子网路由

## 使用方法

1. 双击 `NAS-Tailscale-Setup.exe`
2. 填写：
   - NAS IP / 主机名
   - SSH 端口（默认 22）
   - NAS 账号、密码（需要管理员权限）
   - Headscale 预授权密钥
   - 子网路由（可选，逗号分隔，例如 `10.0.0.0/8,172.16.0.0/16`）
   - Headscale 控制地址（必填，格式 `host:port`）
3. 如果要自动审批路由：
   - 勾选“配置完成后自动在 Headscale 审批路由”
   - 填写 Headscale 服务器的 SSH IP、账号（默认 root）、密码
   - 不勾选也可以，配置完成后按日志提示手动审批
4. 点“开始配置”，看下方日志

## 注意

- 群晖需要安装 Container Manager，并且有 `python3`。
- 这台 NAS 必须能访问 Headscale 的控制地址（`host:port`），否则程序会在预检查阶段报错。
- 如果 NAS 访问不了 Docker Hub，程序会在拉取镜像时失败；可以在一台能联网的 NAS 上执行 `docker save tailscale/tailscale -o tailscale-image.tar`，把文件传到目标 NAS 后执行 `docker load -i tailscale-image.tar`。程序检测到本地已有镜像时会跳过拉取。
- 自动审批需要 Headscale 服务器的 SSH 权限，账号要能直接运行 `headscale`（默认 root）。
- 程序会重建名为 `ts` 的容器，但 `/volume1/docker/tailscale/state` 会保留，节点身份不会丢。
- 路径按群晖常见的 `/volume1` 编写；如果 Docker 数据目录在别的卷，需要改源码。
- 其他 tailnet 节点要访问这些网段，需要执行：
  ```bash
  tailscale set --accept-routes
  ```
- exe 没有代码签名，Windows SmartScreen 可能提示“未知发布者”，选择“仍要运行”即可。
- 密码和密钥只在内存中使用，不保存到文件；日志里的预授权密钥会显示为 `***`。
- 仅用于你自己的设备。

## 源码运行 / 重新打包

```bash
python nas_setup.py
```

打包：

```bash
python -m PyInstaller --noconfirm --clean --onefile --noconsole \
  --name NAS-Tailscale-Setup nas_setup.py
```