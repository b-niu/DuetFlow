"""SFTP 传输层。封装 paramiko 的连接、上传、下载、远端隔离、远端扫描。"""

import base64
import concurrent.futures
import gzip
import json
import socket
from contextlib import suppress
from uuid import uuid4
import stat as _stat
from pathlib import Path, PurePosixPath

import paramiko


def connect(resolved, timeout=8):
    """建立 SSH 连接，返回 (ssh_client, sftp_client)。

    采用 TCP 探针预检 + 线程池硬超时机制，防止 SSH 握手或认证挂起导致程序假死或退出闪退。
    """
    host = resolved["host"]
    port = int(resolved.get("port", 22))

    # 1. 快速 TCP 端口探针与底层连接建立（超时 3 秒）
    tcp_timeout = min(timeout, 3)
    sock = None
    try:
        sock = socket.create_connection((host, port), timeout=tcp_timeout)
        sock.settimeout(timeout)
    except socket.timeout:
        raise TimeoutError(f"连接超时 (目标 IP {host}:{port} 不可达或防火墙阻挡)")
    except ConnectionRefusedError:
        raise ConnectionRefusedError(f"连接被拒绝 (目标主机 {host}:{port} 未开启 SSH 服务)")
    except Exception as e:
        raise OSError(f"无法连接到 {host}:{port}: {e}")

    # 2. 在线程池中执行 paramiko 连接，施加硬超时保护与连接异常自动清理
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    sftp_client = None

    def _do_connect():
        nonlocal sftp_client
        connect_kwargs = {
            "hostname": host,
            "port": port,
            "username": resolved["user"],
            "timeout": timeout,
            "banner_timeout": timeout,
            "auth_timeout": timeout,
            "sock": sock,
        }
        if resolved.get("key_path"):
            connect_kwargs["key_filename"] = str(Path(resolved["key_path"]).expanduser())
        try:
            ssh.connect(**connect_kwargs)
            sftp_client = ssh.open_sftp()
            return ssh, sftp_client
        except Exception:
            try:
                ssh.close()
            except Exception:
                pass
            raise

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_do_connect)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        # 发生超时立即强行关闭底层 socket 和 ssh，中断后台阻塞中的握手，防止孤儿连接和远端唤醒冲击
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
        try:
            ssh.close()
        except Exception:
            pass
        executor.shutdown(wait=False, cancel_futures=True)
        raise TimeoutError(f"SSH 握手或认证超时 (超过 {timeout} 秒未响应)")
    except Exception:
        try:
            if sftp_client:
                sftp_client.close()
        except Exception:
            pass
        try:
            ssh.close()
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
        raise
    finally:
        executor.shutdown(wait=False)


def remote_scan(ssh, mac_root, exclude_patterns, text_extensions, prev_manifest=None, mac_app_dir=""):
    """在 Mac 端直接运行其部署的 DuetFlow 扫描模块并返回 manifest dict。

    通过 SSH 在 mac_app_dir 目录下直接执行：
      uv run python -m duetflow.cli_scan
    并通过 stdin 传入控制 JSON。
    """
    if not mac_app_dir:
        mac_app_dir = "/Users/username/MyGithub/DuetFlow"

    prev_b64 = ""
    if prev_manifest:
        gz_bytes = gzip.compress(
            json.dumps(prev_manifest, ensure_ascii=False).encode("utf-8"),
            compresslevel=6,
        )
        prev_b64 = base64.b64encode(gz_bytes).decode("ascii")

    req_payload = {
        "root": mac_root,
        "exclude": exclude_patterns,
        "text_extensions": text_extensions,
        "prev_manifest_b64": prev_b64,
    }

    # 优先检测 uv 路径并在 mac_app_dir 下运行 cli_scan
    cmd = (
        "sh -c '"
        f"cd {_quote(mac_app_dir)} && "
        "UVBIN=$(command -v ~/.local/bin/uv 2>/dev/null || command -v ~/.cargo/bin/uv 2>/dev/null || command -v uv 2>/dev/null); "
        "if [ -z \"$UVBIN\" ]; then "
        "  echo \"ERROR: 未在 Mac 上找到 uv！请在 Mac 上安装 uv。\" >&2; exit 1; "
        "fi; "
        "$UVBIN run python -m duetflow.cli_scan'"
    )

    stdin, stdout, stderr = ssh.exec_command(cmd)
    stdout.channel.settimeout(300)

    stdin.write(json.dumps(req_payload, ensure_ascii=False).encode("utf-8"))
    stdin.flush()
    stdin.channel.shutdown_write()

    out = stdout.read().decode("utf-8").strip()
    err = stderr.read().decode("utf-8").strip()
    exit_status = stdout.channel.recv_exit_status()

    if err:
        print(f"[remote_scan stderr]\n{err}")
    if exit_status != 0:
        raise RuntimeError(f"远端扫描执行失败 (exit code {exit_status}):\n{err or out}")
    if not out:
        raise RuntimeError("远端未返回扫描清单")
    result = json.loads(out)
    if not isinstance(result, dict):
        raise ValueError("远端扫描清单格式错误")
    return result


def upload(sftp, local_path, remote_path, verify=True):
    """上传本地文件到 Mac（默认校验落地大小，防止半截文件被当成同步成功）"""
    _sftp_makedirs(sftp, str(PurePosixPath(remote_path).parent))
    temp = str(PurePosixPath(remote_path).with_name(f".duetflow-{uuid4().hex}"))
    try:
        sftp.put(str(local_path), temp, confirm=False)
        if verify:
            _verify_size(sftp.stat(temp).st_size, Path(local_path).stat().st_size, remote_path)
        sftp.posix_rename(temp, remote_path)
    except BaseException:
        with suppress(OSError):
            sftp.remove(temp)
        raise


def download(sftp, remote_path, local_path, verify=True):
    """先下载至同目录临时文件，校验成功后原子替换。"""
    target = Path(local_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".duetflow-{uuid4().hex}")
    try:
        sftp.get(remote_path, str(temp))
        if verify:
            _verify_size(temp.stat().st_size, sftp.stat(remote_path).st_size, str(target))
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def _verify_size(actual, expected, target):
    if actual != expected:
        raise OSError(f"传输不完整：{target} 实际 {actual} 字节，应为 {expected} 字节")


def remote_quarantine(ssh, remote_path, remote_trash_root):
    """将 Mac 端文件移入远端隔离区"""
    from datetime import datetime

    date_dir = datetime.now().strftime("%Y%m%d")

    parent = f"{remote_trash_root}/{date_dir}"
    batch = f"{parent}/{uuid4().hex}"
    cmd = (
        f"test -f {_quote(remote_path)} && test ! -L {_quote(remote_path)} && "
        f"mkdir -p {_quote(parent)} && mkdir {_quote(batch)} && "
        f"mv {_quote(remote_path)} {_quote(batch + '/')}"
    )
    _, stdout, stderr = ssh.exec_command(cmd)
    exit_status = stdout.channel.recv_exit_status()
    if exit_status != 0:
        err = stderr.read().decode("utf-8").strip()
        raise OSError(f"remote_quarantine 失败 (exit {exit_status}): {err}")


def _quote(s):
    """对 shell 命令参数做 single-quote 转义"""
    return "'" + s.replace("'", "'\\''") + "'"


def _sftp_makedirs(sftp, remote_dir, known_dirs=None):
    """递归创建远端目录，使用内存集合缓存避免重复 RPC 往返"""
    if known_dirs is None:
        dirs_set = getattr(sftp, "_known_remote_dirs", None)
        if not isinstance(dirs_set, set):
            dirs_set = set()
            try:
                sftp._known_remote_dirs = dirs_set
            except Exception:
                pass
        known_dirs = dirs_set

    remote_dir_str = str(PurePosixPath(remote_dir))
    if remote_dir_str in known_dirs or remote_dir_str in ("/", "."):
        return

    parts = PurePosixPath(remote_dir).parts
    cur = ""
    for part in parts:
        cur = str(PurePosixPath(cur) / part) if cur else part
        if cur in known_dirs:
            continue
        try:
            sftp.mkdir(cur)
            known_dirs.add(cur)
        except OSError:
            try:
                st = sftp.stat(cur)
                if not _stat.S_ISDIR(st.st_mode):
                    raise OSError(f"远端路径已存在但不是目录: {cur}")
                known_dirs.add(cur)
            except FileNotFoundError:
                raise OSError(f"无法创建远端目录: {cur}")
    known_dirs.add(remote_dir_str)
