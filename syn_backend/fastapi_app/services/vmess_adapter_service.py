"""Run local browser-compatible adapters for VMess and authenticated SOCKS5."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, Optional

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.models.ip_pool import ProxyIP


class VMessAdapterError(RuntimeError):
    """Raised when the local VMess adapter cannot be started."""


class VMessAdapterService:
    """Keep one local Xray SOCKS5 adapter per VMess node."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._adapters: Dict[str, tuple[subprocess.Popen, int]] = {}
        self._state_dir = Path(settings.DATA_DIR) / "xray_adapters"
        self._state_dir.mkdir(parents=True, exist_ok=True)
        atexit.register(self.stop_all)

    @staticmethod
    def _is_vmess(ip: ProxyIP) -> bool:
        return str(getattr(ip.protocol, "value", ip.protocol)).lower() == "vmess"

    @staticmethod
    def _find_xray_binary() -> Optional[Path]:
        candidates = []
        configured = os.getenv("SYNAPSE_XRAY_PATH")
        if configured:
            candidates.append(Path(configured))
        try:
            from config.conf import APP_ROOT

            candidates.extend([
                Path(APP_ROOT) / "runtime" / "xray" / "xray.exe",
                Path(APP_ROOT) / "tools" / "xray" / "xray.exe",
                Path(APP_ROOT) / "syn_backend" / "runtime" / "xray" / "xray.exe",
                Path(APP_ROOT) / "syn_backend" / "tools" / "xray" / "xray.exe",
            ])
        except Exception:
            pass
        candidates.extend([
            Path(__file__).resolve().parents[2] / "runtime" / "xray" / "xray.exe",
            Path(__file__).resolve().parents[2] / "tools" / "xray" / "xray.exe",
        ])
        discovered = shutil.which("xray.exe") or shutil.which("xray")
        if discovered:
            candidates.append(Path(discovered))
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate.resolve()
            except OSError:
                continue
        return None

    @staticmethod
    def _port_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return True
            except OSError:
                return False

    @staticmethod
    def _recv_exact(sock: socket.socket, size: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < size:
            chunk = sock.recv(size - len(chunks))
            if not chunk:
                raise OSError("SOCKS5连接意外关闭")
            chunks.extend(chunk)
        return bytes(chunks)

    @classmethod
    def _is_socks5_ready(cls, port: int, timeout: float = 1.0) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                sock.sendall(b"\x05\x01\x00")
                return cls._recv_exact(sock, 2) == b"\x05\x00"
        except OSError:
            return False

    @classmethod
    def _can_connect_through_socks5(
        cls,
        port: int,
        target_host: str,
        target_port: int = 443,
        timeout: float = 8.0,
    ) -> bool:
        host_bytes = target_host.encode("idna")
        if not host_bytes or len(host_bytes) > 255:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                sock.sendall(b"\x05\x01\x00")
                if cls._recv_exact(sock, 2) != b"\x05\x00":
                    return False
                request = (
                    b"\x05\x01\x00\x03"
                    + bytes([len(host_bytes)])
                    + host_bytes
                    + struct.pack("!H", int(target_port))
                )
                sock.sendall(request)
                header = cls._recv_exact(sock, 4)
                if header[:2] != b"\x05\x00":
                    return False
                address_type = header[3]
                if address_type == 1:
                    cls._recv_exact(sock, 4)
                elif address_type == 3:
                    cls._recv_exact(sock, cls._recv_exact(sock, 1)[0])
                elif address_type == 4:
                    cls._recv_exact(sock, 16)
                else:
                    return False
                cls._recv_exact(sock, 2)
                return True
        except (OSError, ValueError):
            return False

    def _allocate_port(self, node_id: str) -> int:
        seed = int(hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:8], 16)
        for offset in range(5000):
            port = 24000 + ((seed + offset) % 5000)
            if self._port_available(port):
                return port
        raise VMessAdapterError("没有可用的本机VMess适配端口")

    @staticmethod
    def _build_xray_config(ip: ProxyIP, local_port: int) -> Dict:
        protocol = str(getattr(ip.protocol, "value", ip.protocol)).lower()
        if protocol == "socks5":
            # Chromium cannot authenticate SOCKS5 directly. Only listen on
            # loopback and let Xray authenticate to the original upstream;
            # there is deliberately no direct/freedom outbound fallback.
            server = {"address": ip.ip, "port": int(ip.port)}
            if ip.username or ip.password:
                server["users"] = [{"user": ip.username or "", "pass": ip.password or ""}]
            return {
                "log": {"loglevel": "warning"},
                "inbounds": [{
                    "listen": "127.0.0.1", "port": local_port, "protocol": "socks",
                    "settings": {"auth": "noauth", "udp": False},
                    "sniffing": {"enabled": False},
                }],
                "outbounds": [{"protocol": "socks", "settings": {"servers": [server]}}],
            }
        uuid = str(ip.vmess_uuid or "").strip()
        if not uuid:
            raise VMessAdapterError("VMess节点缺少UUID")
        network = str(ip.vmess_network or "tcp").strip().lower()
        if network not in {"tcp", "ws", "grpc"}:
            raise VMessAdapterError(f"暂不支持VMess传输协议: {network}")

        user = {
            "id": uuid,
            "alterId": int(ip.vmess_alter_id or 0),
            "security": str(ip.vmess_security or "auto"),
        }
        stream_settings: Dict = {
            "network": network,
            "security": "tls" if ip.vmess_tls else "none",
        }
        if ip.vmess_tls:
            stream_settings["tlsSettings"] = {
                "serverName": ip.vmess_sni or ip.vmess_host or ip.ip,
                "allowInsecure": bool(ip.vmess_allow_insecure),
            }
        if network == "tcp":
            stream_settings["tcpSettings"] = {
                "header": {"type": str(ip.vmess_header_type or "none")}
            }
        elif network == "ws":
            stream_settings["wsSettings"] = {
                "path": ip.vmess_path or "/",
                "headers": {"Host": ip.vmess_host} if ip.vmess_host else {},
            }
        else:
            stream_settings["grpcSettings"] = {
                "serviceName": ip.vmess_path or "",
                "multiMode": False,
            }

        return {
            "log": {"loglevel": "warning"},
            "inbounds": [{
                "listen": "127.0.0.1",
                "port": local_port,
                "protocol": "socks",
                "settings": {"auth": "noauth", "udp": True},
                "sniffing": {"enabled": False},
            }],
            "outbounds": [{
                "protocol": "vmess",
                "settings": {
                    "vnext": [{
                        "address": ip.ip,
                        "port": int(ip.port),
                        "users": [user],
                    }]
                },
                "streamSettings": stream_settings,
            }],
        }

    def ensure_running(self, ip: ProxyIP) -> Dict[str, str]:
        protocol = str(getattr(ip.protocol, "value", ip.protocol)).lower()
        if not self._is_vmess(ip) and protocol != "socks5":
            raise VMessAdapterError("当前节点不支持本机代理适配")
        with self._lock:
            existing = self._adapters.get(ip.id)
            if existing and existing[0].poll() is None:
                if self._is_socks5_ready(existing[1]):
                    return {"server": f"socks5://127.0.0.1:{existing[1]}"}
                logger.warning(
                    f"[VMessAdapter] stale adapter node={ip.id} local_port={existing[1]}, restarting"
                )
                self.stop(ip.id)
                existing = None
            if existing:
                self._adapters.pop(ip.id, None)

            binary = self._find_xray_binary()
            if not binary:
                raise VMessAdapterError(
                    "未找到Xray代理适配运行时，请设置SYNAPSE_XRAY_PATH或运行scripts/setup/install-xray.ps1"
                )
            local_port = self._allocate_port(ip.id)
            config_path = self._state_dir / f"{ip.id}.json"
            config_path.write_text(
                json.dumps(self._build_xray_config(ip, local_port), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            log_path = self._state_dir / f"{ip.id}.log"
            log_handle = log_path.open("a", encoding="utf-8")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                process = subprocess.Popen(
                    [str(binary), "run", "-c", str(config_path)],
                    cwd=str(self._state_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
            except Exception:
                log_handle.close()
                raise
            finally:
                # 子进程继承句柄后，父进程不应继续持有日志文件。
                log_handle.close()
            self._adapters[ip.id] = (process, local_port)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                if self._is_socks5_ready(local_port):
                    logger.info(
                        f"[VMessAdapter] started node={ip.id} endpoint={ip.ip}:{ip.port} local_port={local_port}"
                    )
                    return {"server": f"socks5://127.0.0.1:{local_port}"}
                time.sleep(0.15)
            exit_code = process.poll()
            self._adapters.pop(ip.id, None)
            try:
                process.terminate()
            except Exception:
                pass
            raise VMessAdapterError(
                f"Xray代理适配器启动失败，退出码 {exit_code}，请检查本机适配日志"
            )

    def ensure_route(self, ip: ProxyIP, target_host: str, target_port: int = 443) -> Dict[str, str]:
        """Return a live adapter only after its remote route is usable."""
        target = str(target_host or "").strip()
        if not target:
            raise VMessAdapterError("VMess代理连通性检查缺少目标域名")
        for attempt in range(2):
            proxy = self.ensure_running(ip)
            adapter = self._adapters.get(ip.id)
            local_port = adapter[1] if adapter else 0
            if local_port and self._can_connect_through_socks5(local_port, target, target_port):
                return proxy
            logger.warning(
                f"[VMessAdapter] route check failed node={ip.id} target={target}:{target_port} "
                f"attempt={attempt + 1}"
            )
            self.stop(ip.id)
        raise VMessAdapterError(
            f"账号绑定的VMess代理无法连接 {target}:{target_port}，已重启适配器仍失败；"
            "请检查代理节点、VPN/本机网络或节点是否支持访问抖音"
        )

    def stop(self, node_id: str) -> None:
        with self._lock:
            item = self._adapters.pop(node_id, None)
            if not item:
                return
            try:
                item[0].terminate()
                item[0].wait(timeout=3)
            except Exception:
                try:
                    item[0].kill()
                except Exception:
                    pass

    def stop_all(self) -> None:
        with self._lock:
            node_ids = list(self._adapters)
        for node_id in node_ids:
            self.stop(node_id)


vmess_adapter_service = VMessAdapterService()
