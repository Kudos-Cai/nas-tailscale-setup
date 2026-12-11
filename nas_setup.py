#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
群晖 NAS 加入 Headscale + 子网路由 一键配置工具
- GUI (tkinter)
- 通过 SSH 自动完成: TUN、回环代理、Tailscale 容器、可选 Headscale 路由审批
"""

import argparse
import ipaddress
import json
import os
import queue
import re
import shlex
import sys
import threading
import time
from urllib.parse import urlparse

import tkinter as tk
from tkinter import ttk

import paramiko

DEFAULT_CONTROL = ""
LOCAL_PROXY_PORT = 17890
BUNDLED_IMAGE = "tailscale-image.tar.gz"
DEFAULT_ROUTES = "10.0.0.0/8,172.16.0.0/16"

PROXY_TEMPLATE = r'''#!/usr/bin/env python3
import socket
import threading

LISTEN = ("127.0.0.1", {local_port})
TARGET = ("{host}", {port})


def pump(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except Exception:
            pass


def handle(client):
    try:
        upstream = socket.create_connection(TARGET, timeout=10)
    except Exception:
        client.close()
        return
    threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pump, args=(upstream, client), daemon=True).start()


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(LISTEN)
    srv.listen(64)
    print("proxy listening on %s:%d -> %s:%d" % (LISTEN[0], LISTEN[1], TARGET[0], TARGET[1]), flush=True)
    while True:
        client, _ = srv.accept()
        handle(client)


if __name__ == "__main__":
    main()
'''

HS_PROXY_SH = r'''#!/bin/sh
PIDFILE=/var/run/headscale-proxy.pid
if [ -f "$PIDFILE" ]; then
    PID=$(cat "$PIDFILE" 2>/dev/null)
    if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
        exit 0
    fi
fi
/usr/bin/python3 /volume1/docker/tailscale/proxy.py >> /volume1/docker/tailscale/proxy.log 2>&1 &
echo $! > "$PIDFILE"
'''

TUN_SH = r'''#!/bin/sh
[ -c /dev/net/tun ] && exit 0
mkdir -p /dev/net
insmod /lib/modules/tun.ko 2>/dev/null || true
[ -c /dev/net/tun ] || mknod /dev/net/tun c 10 200
chmod 666 /dev/net/tun
'''

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class SetupError(Exception):
    pass


def strip_ansi(text):
    return ANSI_RE.sub("", text)


def parse_control(value):
    value = (value or "").strip()
    if not value:
        raise SetupError("Headscale 控制地址不能为空")
    if "://" not in value:
        value = "http://" + value
    u = urlparse(value)
    host = u.hostname
    if u.port is None:
        raise SetupError("Headscale 控制地址必须包含端口，格式 host:port")
    port = int(u.port)
    if not host or not re.match(r"^[A-Za-z0-9.\-]+$", host):
        raise SetupError("Headscale 控制地址格式不正确，格式应为 host:port")
    if not (1 <= int(port) <= 65535):
        raise SetupError("Headscale 控制端口不在 1-65535 范围")
    return host, int(port)


def parse_routes(value):
    value = (value or "").strip()
    if not value:
        return []
    routes = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError:
            raise SetupError("子网路由格式不正确: %s" % part)
        routes.append(str(net))
    return routes


def find_bundled_image():
    if getattr(sys, "_MEIPASS", None):
        path = os.path.join(sys._MEIPASS, BUNDLED_IMAGE)
        if os.path.exists(path):
            return path
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), BUNDLED_IMAGE)
    if os.path.exists(path):
        return path
    return None


class SSHRunner:
    def __init__(self, host, port, username, password, label):
        self.label = label
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            self.client.connect(
                host,
                port=int(port),
                username=username,
                password=password,
                timeout=15,
                banner_timeout=15,
                auth_timeout=15,
                look_for_keys=False,
                allow_agent=False,
            )
        except paramiko.AuthenticationException:
            raise SetupError("%s SSH 认证失败，请检查账号和密码" % label)
        except Exception as exc:
            raise SetupError("%s SSH 连接失败: %s" % (label, exc))

    def upload_file(self, local_path, remote_path, timeout=1800, progress=None):
        cmd = "cat > " + shlex.quote(remote_path)
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        sent = 0
        mark = 0
        try:
            with open(local_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    stdin.write(chunk)
                    sent += len(chunk)
                    if progress and sent >= mark:
                        progress(sent)
                        mark += 16 * 1024 * 1024
            stdin.flush()
            stdin.channel.shutdown_write()
        except Exception as exc:
            raise SetupError("上传镜像失败: %s" % exc)
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        if rc != 0:
            raise SetupError("上传镜像失败: %s" % strip_ansi(err).strip()[:800])

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass

    def exec(self, command, timeout=60, sudo=False, sudo_password=""):
        if sudo:
            full = "sudo -S -p '' sh -c " + shlex.quote(command)
        else:
            full = command
        stdin, stdout, stderr = self.client.exec_command(full, timeout=timeout)
        if sudo:
            try:
                stdin.write((sudo_password or "") + "\n")
                stdin.flush()
            except Exception:
                pass
        try:
            stdin.channel.shutdown_write()
        except Exception:
            pass
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        return rc, strip_ansi(out), strip_ansi(err)

    def upload_text(self, content, remote_path):
        # 不用 SFTP：群晖默认可能没开 SFTP 子系统，直接用 cat 写入 /tmp
        cmd = "cat > " + shlex.quote(remote_path)
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=30)
        try:
            stdin.write(content.encode("utf-8"))
            stdin.flush()
            stdin.channel.shutdown_write()
        except Exception as exc:
            raise SetupError("上传文件失败: %s" % exc)
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        if rc != 0:
            raise SetupError("上传文件失败: %s" % strip_ansi(err).strip()[:800])


def run_nas(runner, command, log, sudo=False, sudo_password="", timeout=60, name="命令"):
    rc, out, err = runner.exec(command, timeout=timeout, sudo=sudo, sudo_password=sudo_password)
    if rc != 0:
        detail = (out.strip() + "\n" + err.strip()).strip()
        raise SetupError("%s失败 (rc=%d): %s" % (name, rc, detail[:1200]))
    return out


def http_status_on_nas(runner, url, log, timeout=10):
    cmd = "curl -s -o /dev/null -w '%%{http_code}' -m %d %s" % (timeout, shlex.quote(url))
    rc, out, err = runner.exec(cmd, timeout=timeout + 5)
    if rc == 0 and out.strip():
        return out.strip()
    cmd = "python3 -c " + shlex.quote(
        "import urllib.request;print(urllib.request.urlopen(%r, timeout=%d).status)" % (url, timeout)
    )
    rc, out, err = runner.exec(cmd, timeout=timeout + 5)
    if rc == 0 and out.strip():
        return out.strip()
    return "000"


def configure(cfg, log):
    """执行完整配置。cfg 为 dict，失败时抛出 SetupError。"""
    ip = cfg["ip"].strip()
    port = int(cfg.get("ssh_port") or 22)
    user = cfg["user"].strip()
    password = cfg["password"]
    authkey = cfg["key"].strip()
    routes = parse_routes(cfg.get("routes", ""))
    control_host, control_port = parse_control(cfg.get("control", DEFAULT_CONTROL))
    auto_approve = bool(cfg.get("auto_approve"))

    if not re.match(r"^[A-Za-z0-9.\-]+$", ip or ""):
        raise SetupError("NAS IP/主机名格式不正确")
    if not user or not password:
        raise SetupError("NAS 账号和密码不能为空")
    if not authkey:
        raise SetupError("Headscale 预授权密钥不能为空")

    log("连接 NAS %s:%d ..." % (ip, port))
    nas = SSHRunner(ip, port, user, password, "NAS")
    hs = None
    try:
        log("SSH 已连接，检查运行环境 ...")
        rc, out, err = nas.exec("id")
        log("  " + out.strip())

        if "uid=0" not in out:
            rc, out, err = nas.exec("true", sudo=True, sudo_password=password, timeout=20)
            if rc != 0:
                raise SetupError("sudo 验证失败，请确认账号有管理员权限且密码正确")

        docker_path = None
        for candidate in ("/usr/local/bin/docker", "/usr/bin/docker"):
            rc, out, err = nas.exec("test -x %s && echo yes || echo no" % shlex.quote(candidate))
            if out.strip() == "yes":
                docker_path = candidate
                break
        if not docker_path:
            rc, out, err = nas.exec("command -v docker 2>/dev/null")
            if out.strip():
                docker_path = out.strip().splitlines()[0]
        if not docker_path:
            raise SetupError("未找到 docker，请先在群晖上安装 Container Manager")

        rc, out, err = nas.exec("command -v python3 2>/dev/null")
        if rc != 0 or not out.strip():
            raise SetupError("NAS 上没有 python3，无法安装回环代理")

        rc, out, err = nas.exec("test -c /dev/net/tun && echo yes || echo no")
        tun_ok = out.strip() == "yes"
        log("  TUN 设备: %s" % ("已存在" if tun_ok else "缺失，准备创建"))
        if not tun_ok:
            create_tun = (
                "mkdir -p /dev/net\n"
                "insmod /lib/modules/tun.ko 2>/dev/null || true\n"
                "[ -c /dev/net/tun ] || mknod /dev/net/tun c 10 200\n"
                "chmod 666 /dev/net/tun\n"
                "test -c /dev/net/tun"
            )
            run_nas(nas, create_tun, log, sudo=True, sudo_password=password, timeout=30, name="创建 TUN 设备")
            log("  TUN 设备已创建")

        log("检查 NAS 到 Headscale (%s:%d) 的连通性 ..." % (control_host, control_port))
        url = "http://%s:%d/health" % (control_host, control_port)
        code = http_status_on_nas(nas, url, log, timeout=10)
        if code != "200":
            raise SetupError("NAS 访问 %s 返回 %s，请检查网络/策略" % (url, code))
        log("  Headscale health = 200")

        log("上传代理与开机脚本 ...")
        proxy_content = PROXY_TEMPLATE.format(host=control_host, port=control_port, local_port=LOCAL_PROXY_PORT)
        nas.upload_text(proxy_content, "/tmp/nas_setup_proxy.py")
        nas.upload_text(HS_PROXY_SH, "/tmp/nas_setup_hsproxy.sh")
        nas.upload_text(TUN_SH, "/tmp/nas_setup_tun.sh")

        install_script = r'''
mkdir -p /volume1/docker/tailscale/state
mkdir -p /volume1/docker/tailscale/upload
chmod 777 /volume1/docker/tailscale/upload
cp /tmp/nas_setup_proxy.py /volume1/docker/tailscale/proxy.py
chmod 755 /volume1/docker/tailscale/proxy.py
mkdir -p /usr/local/etc/rc.d
cp /tmp/nas_setup_hsproxy.sh /usr/local/etc/rc.d/headscale-proxy.sh
chmod 755 /usr/local/etc/rc.d/headscale-proxy.sh
cp /tmp/nas_setup_tun.sh /usr/local/etc/rc.d/tun.sh
chmod 755 /usr/local/etc/rc.d/tun.sh
if [ -f /var/run/headscale-proxy.pid ]; then
    kill "$(cat /var/run/headscale-proxy.pid)" 2>/dev/null || true
    rm -f /var/run/headscale-proxy.pid
fi
/usr/local/etc/rc.d/tun.sh 2>/dev/null || true
/usr/local/etc/rc.d/headscale-proxy.sh
rm -f /tmp/nas_setup_proxy.py /tmp/nas_setup_hsproxy.sh /tmp/nas_setup_tun.sh
'''
        run_nas(nas, install_script, log, sudo=True, sudo_password=password, timeout=60, name="安装代理/开机脚本")
        time.sleep(1)
        code = http_status_on_nas(nas, "http://127.0.0.1:%d/health" % LOCAL_PROXY_PORT, log, timeout=6)
        if code != "200":
            rc, out, err = nas.exec("tail -n 30 /volume1/docker/tailscale/proxy.log", sudo=True, sudo_password=password)
            raise SetupError("回环代理启动失败，health=%s\n%s" % (code, (out + err).strip()[:1200]))
        log("  回环代理正常")

        log("检查本地 tailscale 镜像 ...")
        rc, out, err = nas.exec(
            "%s image inspect tailscale/tailscale >/dev/null 2>&1 && echo yes || echo no" % shlex.quote(docker_path),
            timeout=30, sudo=True, sudo_password=password,
        )
        if out.strip() == "yes":
            log("  本地已有镜像，跳过导入/拉取")
        else:
            bundled = find_bundled_image()
            if bundled:
                log("  本地没有镜像，使用内置镜像导入 ...")
                log("  内置镜像: %s (%.1f MB)" % (os.path.basename(bundled), os.path.getsize(bundled) / 1048576.0))
                remote_gz = "/volume1/docker/tailscale/upload/tailscale-image.tar.gz"
                remote_tar = "/volume1/docker/tailscale/upload/tailscale-image.tar"
                nas.upload_file(
                    bundled, remote_gz, timeout=1800,
                    progress=lambda n: log("  已上传 %.0f MB" % (n / 1048576.0)),
                )
                log("  上传完成，解压并加载镜像 ...")
                run_nas(
                    nas, "gzip -dc %s > %s" % (shlex.quote(remote_gz), shlex.quote(remote_tar)),
                    log, timeout=600, name="解压内置镜像",
                )
                run_nas(
                    nas, "%s load -i %s" % (shlex.quote(docker_path), shlex.quote(remote_tar)),
                    log, sudo=True, sudo_password=password, timeout=600, name="docker load",
                )
                nas.exec(
                    "rm -f %s %s" % (shlex.quote(remote_gz), shlex.quote(remote_tar)),
                    timeout=30, sudo=True, sudo_password=password,
                )
                rc, out, err = nas.exec(
                    "%s image inspect tailscale/tailscale >/dev/null 2>&1 && echo yes || echo no" % shlex.quote(docker_path),
                    timeout=30, sudo=True, sudo_password=password,
                )
                if out.strip() != "yes":
                    raise SetupError("内置镜像导入后仍未检测到 tailscale/tailscale 镜像")
                log("  内置镜像导入完成")
            else:
                log("  本地没有镜像，尝试从 Docker Hub 拉取 ...")
                rc, out, err = nas.exec(
                    "%s pull tailscale/tailscale" % shlex.quote(docker_path),
                    timeout=900, sudo=True, sudo_password=password,
                )
                if rc != 0:
                    raise SetupError(
                        "docker pull 失败（此 NAS 可能无法访问 Docker Hub）。"
                        "可先在可联网的 NAS 上执行 docker save，再把镜像传到本机 docker load。\n%s"
                        % ((out + err).strip()[:1200])
                    )

        log("创建容器 ...")
        nas.exec("%s rm -f ts" % shlex.quote(docker_path), timeout=300, sudo=True, sudo_password=password)

        args = [
            docker_path, "run", "-d", "--name=ts", "--restart=always",
            "-v", "/volume1/docker/tailscale/state:/var/lib/tailscale",
            "-v", "/dev/net/tun:/dev/net/tun",
            "--network=host", "--cap-add=NET_ADMIN", "--cap-add=NET_RAW",
            "-e", "TS_STATE_DIR=/var/lib/tailscale",
            "-e", "TS_SOCKET=/var/run/tailscale/tailscaled.sock",
            "-e", "TS_USERSPACE=false",
        ]
        if routes:
            args += ["-e", "TS_ROUTES=" + ",".join(routes)]
        args += [
            "-e", "TS_EXTRA_ARGS=--login-server=http://127.0.0.1:%d --accept-routes --accept-dns=false --reset" % LOCAL_PROXY_PORT,
            "-e", "TS_AUTHKEY=" + authkey,
            "tailscale/tailscale",
        ]
        run_cmd = " ".join(shlex.quote(a) for a in args)
        shown = run_cmd.replace(authkey, "***")
        log("  " + shown)
        rc, out, err = nas.exec(run_cmd, timeout=300, sudo=True, sudo_password=password)
        if rc != 0:
            raise SetupError("docker run 失败: %s" % ((out + err).strip()[:1200]))
        log("  容器已创建: " + out.strip())

        log("等待节点上线 ...")
        tailscale_ip = None
        deadline = time.time() + 90
        while time.time() < deadline:
            time.sleep(3)
            rc, out, err = nas.exec("%s inspect -f '{{.State.Running}}' ts" % shlex.quote(docker_path),
                                    timeout=20, sudo=True, sudo_password=password)
            if rc != 0 or out.strip() != "true":
                continue
            rc, out, err = nas.exec("%s exec ts tailscale ip -4" % shlex.quote(docker_path),
                                    timeout=20, sudo=True, sudo_password=password)
            ip_out = out.strip()
            if rc == 0 and re.match(r"^100\.\d+\.\d+\.\d+$", ip_out.splitlines()[0] if ip_out else ""):
                tailscale_ip = ip_out.splitlines()[0]
                break

        rc, out, err = nas.exec("%s exec ts tailscale status" % shlex.quote(docker_path),
                                timeout=20, sudo=True, sudo_password=password)
        status_text = out.strip()
        rc2, logs, err2 = nas.exec("%s logs ts --tail 30" % shlex.quote(docker_path),
                                   timeout=20, sudo=True, sudo_password=password)
        if not tailscale_ip:
            raise SetupError("节点没有拿到 Tailscale IP。\n--- status ---\n%s\n--- logs ---\n%s"
                             % (status_text[:1500], logs.strip()[:2500]))
        log("  节点 Tailscale IP: %s" % tailscale_ip)
        log("--- tailscale status ---")
        for line in status_text.splitlines()[:8]:
            log("  " + line)

        rc, out, err = nas.exec("hostname")
        nas_hostname = out.strip() or "NAS"

        if routes and auto_approve:
            hs_ip = cfg.get("hs_ip", "").strip()
            hs_user = cfg.get("hs_user", "").strip()
            hs_pass = cfg.get("hs_pass", "")
            if not hs_ip or not hs_user or not hs_pass:
                raise SetupError("已勾选自动审批，但 Headscale 服务器 SSH 信息不完整")
            log("连接 Headscale 服务器 %s ..." % hs_ip)
            hs = SSHRunner(hs_ip, 22, hs_user, hs_pass, "Headscale")

            log("查找新节点 ID ...")
            node = None
            deadline = time.time() + 60
            while time.time() < deadline:
                rc, out, err = hs.exec("headscale nodes list -o json", timeout=30)
                if rc != 0:
                    raise SetupError("读取 Headscale 节点失败: %s" % (out + err)[:800])
                start = out.find("[")
                end = out.rfind("]")
                if start >= 0 and end > start:
                    try:
                        nodes = json.loads(out[start:end + 1])
                    except Exception:
                        nodes = []
                    cands = []
                    for n in nodes:
                        if tailscale_ip in (n.get("ip_addresses") or []):
                            cands.append(n)
                    if not cands:
                        for n in nodes:
                            names = (str(n.get("name", "")).lower(), str(n.get("given_name", "")).lower())
                            if nas_hostname.lower() in names:
                                cands.append(n)
                    if cands:
                        cands.sort(key=lambda x: int(x.get("id", 0)))
                        node = cands[-1]
                        break
                time.sleep(3)

            if not node:
                raise SetupError("在 Headscale 中找不到节点（IP=%s，主机名=%s），请手动审批"
                                 % (tailscale_ip, nas_hostname))

            node_id = node.get("id")
            log("  节点 ID = %s (%s)" % (node_id, node.get("given_name") or node.get("name")))
            route_arg = ",".join(routes)
            approve = "headscale nodes approve-routes -i %d -r %s --force" % (
                int(node_id), shlex.quote(route_arg)
            )
            log("审批路由: " + approve)
            rc, out, err = hs.exec(approve, timeout=30)
            if rc != 0:
                raise SetupError("审批路由失败: %s" % ((out + err).strip()[:1200]))
            log("  " + (out.strip() or "ok"))
            rc, out, err = hs.exec("headscale nodes list-routes", timeout=30)
            log("--- Headscale routes ---")
            for line in out.splitlines():
                if str(node_id) in line or "ID" in line or "Hostname" in line:
                    log("  " + line.strip())
        elif routes:
            log("")
            log("路由已在 NAS 侧发布，但未自动审批。请在 Headscale 上执行：")
            log("  headscale nodes list-routes")
            log("  headscale nodes approve-routes -i <节点ID> -r \"%s\" --force" % ",".join(routes))
            log("新节点 IP: %s，主机名: %s" % (tailscale_ip, nas_hostname))

        log("")
        log("配置完成。节点 IP: %s，子网路由: %s" % (tailscale_ip, ",".join(routes) if routes else "无"))
        log("其他 tailnet 节点如需访问这些网段，请执行: tailscale set --accept-routes")
        return {"ip": tailscale_ip, "routes": routes}
    finally:
        nas.close()
        if hs:
            hs.close()


# ----------------------------- GUI -----------------------------

class App:
    def __init__(self, root):
        self.root = root
        self.queue = queue.Queue()
        self.running = False
        root.title("群晖 NAS 加入 Headscale 一键配置")
        root.geometry("880x760")
        root.minsize(760, 620)

        frm = ttk.Frame(root, padding=10)
        frm.pack(fill="x")

        self.v_ip = tk.StringVar()
        self.v_port = tk.StringVar(value="22")
        self.v_user = tk.StringVar()
        self.v_pass = tk.StringVar()
        self.v_key = tk.StringVar()
        self.v_routes = tk.StringVar(value=DEFAULT_ROUTES)
        self.v_control = tk.StringVar(value=DEFAULT_CONTROL)

        self.v_hs_ip = tk.StringVar()
        self.v_hs_user = tk.StringVar(value="root")
        self.v_hs_pass = tk.StringVar()
        self.v_auto = tk.BooleanVar(value=True)

        r = 0
        ttk.Label(frm, text="NAS IP / 主机名").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_ip, width=28).grid(row=r, column=1, sticky="we", padx=6)
        ttk.Label(frm, text="SSH 端口").grid(row=r, column=2, sticky="w", padx=(10, 0))
        ttk.Entry(frm, textvariable=self.v_port, width=8).grid(row=r, column=3, sticky="w", padx=6)
        r += 1

        ttk.Label(frm, text="NAS 账号").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_user, width=28).grid(row=r, column=1, sticky="we", padx=6)
        ttk.Label(frm, text="NAS 密码").grid(row=r, column=2, sticky="w", padx=(10, 0))
        ttk.Entry(frm, textvariable=self.v_pass, width=24, show="*").grid(row=r, column=3, sticky="w", padx=6)
        r += 1

        ttk.Label(frm, text="Headscale 预授权密钥").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_key, show="*").grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Label(frm, text="子网路由（可选，逗号分隔）").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_routes).grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Label(frm, text="Headscale 控制地址（host:port，必填）").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_control).grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Separator(frm, orient="horizontal").grid(row=r, column=0, columnspan=4, sticky="we", pady=8)
        r += 1

        lf = ttk.LabelFrame(frm, text="自动审批路由（可选）", padding=8)
        lf.grid(row=r, column=0, columnspan=4, sticky="we", pady=2)
        ttk.Label(lf, text="Headscale 服务器 SSH IP").grid(row=0, column=0, sticky="w", pady=2)
        ttk.Entry(lf, textvariable=self.v_hs_ip, width=24).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(lf, text="账号").grid(row=0, column=2, sticky="w", padx=(10, 0))
        ttk.Entry(lf, textvariable=self.v_hs_user, width=14).grid(row=0, column=3, sticky="w", padx=6)
        ttk.Label(lf, text="密码").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(lf, textvariable=self.v_hs_pass, width=24, show="*").grid(row=1, column=1, sticky="w", padx=6)
        ttk.Checkbutton(lf, text="配置完成后自动在 Headscale 审批路由",
                        variable=self.v_auto).grid(row=1, column=2, columnspan=2, sticky="w", padx=(10, 0))
        r += 1

        ttk.Label(frm, text="提示：不填 Headscale SSH 密码时请取消勾选自动审批，配置完成后按日志提示手动审批。",
                  foreground="#555").grid(row=r, column=0, columnspan=4, sticky="w", pady=(4, 6))
        r += 1

        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, columnspan=4, sticky="we", pady=6)
        self.btn_run = ttk.Button(btns, text="开始配置", command=self.start)
        self.btn_run.pack(side="left")
        ttk.Button(btns, text="清空日志", command=self.clear).pack(side="left", padx=8)

        self.pbar = ttk.Progressbar(btns, mode="indeterminate", length=220)
        self.pbar.pack(side="right")

        logf = ttk.LabelFrame(root, text="执行日志", padding=6)
        logf.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.txt = tk.Text(logf, wrap="word", state="disabled", height=20)
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.root.after(100, self.poll)

    def log(self, msg):
        self.queue.put(("log", str(msg)))

    def poll(self):
        try:
            while True:
                kind, msg = self.queue.get_nowait()
                if kind == "log":
                    self.append(msg)
                elif kind == "done":
                    self.running = False
                    self.btn_run.configure(state="normal")
                    self.pbar.stop()
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def append(self, msg):
        self.txt.configure(state="normal")
        self.txt.insert("end", msg + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def clear(self):
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")

    def start(self):
        if self.running:
            return
        cfg = {
            "ip": self.v_ip.get().strip(),
            "ssh_port": self.v_port.get().strip() or "22",
            "user": self.v_user.get().strip(),
            "password": self.v_pass.get(),
            "key": self.v_key.get().strip(),
            "routes": self.v_routes.get().strip(),
            "control": self.v_control.get().strip(),
            "auto_approve": bool(self.v_auto.get()),
            "hs_ip": self.v_hs_ip.get().strip(),
            "hs_user": self.v_hs_user.get().strip(),
            "hs_pass": self.v_hs_pass.get(),
        }
        try:
            if not cfg["ip"]:
                raise SetupError("请填写 NAS IP")
            if not cfg["user"] or not cfg["password"]:
                raise SetupError("请填写 NAS 账号和密码")
            if not cfg["key"]:
                raise SetupError("请填写 Headscale 预授权密钥")
            parse_routes(cfg["routes"])
            parse_control(cfg["control"])
            if cfg["auto_approve"]:
                if not cfg["hs_ip"] or not cfg["hs_user"] or not cfg["hs_pass"]:
                    raise SetupError("已勾选自动审批，请填写 Headscale 服务器 SSH IP/账号/密码，或取消勾选")
            try:
                int(cfg["ssh_port"])
            except ValueError:
                raise SetupError("SSH 端口必须是数字")
        except SetupError as exc:
            self.append("错误: " + str(exc))
            return

        self.running = True
        self.btn_run.configure(state="disabled")
        self.pbar.start(12)
        self.append("")
        self.append("=" * 60)
        self.append(time.strftime("%Y-%m-%d %H:%M:%S") + " 开始配置")

        def worker():
            try:
                configure(cfg, self.log)
            except SetupError as exc:
                self.log("错误: " + str(exc))
            except Exception as exc:
                self.log("未预期错误: %r" % exc)
            finally:
                self.queue.put(("done", ""))

        threading.Thread(target=worker, daemon=True).start()


def headless(argv):
    p = argparse.ArgumentParser(description="Synology NAS Headscale setup (headless)")
    p.add_argument("--ip", required=True)
    p.add_argument("--port", default="22")
    p.add_argument("--user", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--routes", default="")
    p.add_argument("--control", default=DEFAULT_CONTROL)
    p.add_argument("--hs-ip", default="")
    p.add_argument("--hs-user", default="root")
    p.add_argument("--hs-password", default="")
    p.add_argument("--auto-approve", action="store_true")
    a = p.parse_args(argv)
    cfg = {
        "ip": a.ip, "ssh_port": a.port, "user": a.user, "password": a.password,
        "key": a.key, "routes": a.routes, "control": a.control,
        "auto_approve": a.auto_approve,
        "hs_ip": a.hs_ip, "hs_user": a.hs_user, "hs_pass": a.hs_password,
    }
    try:
        configure(cfg, print)
    except SetupError as exc:
        print("ERROR:", exc)
        return 1
    return 0


def main():
    if "--headless" in sys.argv:
        argv = [x for x in sys.argv[1:] if x != "--headless"]
        return headless(argv)
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())