"""
IP池管理服务
"""
import json
import shutil
from pathlib import Path
from typing import List, Optional, Dict
from datetime import datetime, timedelta
import httpx
import time

from fastapi_app.models.ip_pool import (
    ProxyIP, IPStatus, IPSourceType, AddIPRequest, IPStatsResponse, IPProtocol
)
from fastapi_app.core.logger import logger
from fastapi_app.core.config import settings
from fastapi_app.services.vmess_adapter_service import vmess_adapter_service


class IPPoolService:
    """IP池管理服务"""
    
    def __init__(self):
        self.ip_pool_file = Path(settings.DATA_DIR) / "ip_pool.json"
        self.ips: Dict[str, ProxyIP] = {}
        self._ip_pool_signature = None
        self._migrate_legacy_ip_pool()
        self._load_ips()

    def _migrate_legacy_ip_pool(self) -> None:
        """Copy legacy IP data once when the unified data file does not exist."""
        if self.ip_pool_file.exists():
            return

        candidates = [
            Path("data/ip_pool.json"),
            Path(settings.DATA_DIR) / "data" / "ip_pool.json",
        ]
        target = self.ip_pool_file.resolve()
        for candidate in candidates:
            try:
                if candidate.exists() and candidate.resolve() != target:
                    self.ip_pool_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(candidate, self.ip_pool_file)
                    logger.info(f"IP池数据已迁移: {candidate.resolve()} -> {target}")
                    return
            except Exception as e:
                logger.warning(f"IP池旧数据迁移失败 {candidate}: {e}")
    
    def _load_ips(self):
        """从文件加载IP池"""
        try:
            if not self.ip_pool_file.exists():
                self.ips.clear()
                self._ip_pool_signature = None
                logger.info("IP池文件不存在，已清空内存中的IP池")
                return

            stat = self.ip_pool_file.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            with open(self.ip_pool_file, "r", encoding="utf-8") as f:
                data = json.load(f)

            # 只有在文件完整解析成功后才替换内存快照，避免并发写入时丢失当前状态。
            loaded: Dict[str, ProxyIP] = {}
            for item in data:
                ip = ProxyIP(**item)
                loaded[ip.id] = ip
            self.ips = loaded
            self._ip_pool_signature = signature
            logger.info(f"已加载 {len(self.ips)} 个代理IP")
        except Exception as e:
            logger.error(f"加载IP池失败: {e}")
        logger.info("IP池重载完成")  # 触发重载监测

    def reload_if_changed(self) -> bool:
        """在多进程场景下发现共享文件变化时重载IP池。

        FastAPI 后端和 Playwright Worker 是两个独立进程，各自持有单例。
        后端绑定/解绑/删除IP后，Worker 必须在下一次请求前读取新快照，
        否则会继续使用进程启动时的旧绑定关系。
        """
        try:
            if not self.ip_pool_file.exists():
                changed = self._ip_pool_signature is not None or bool(self.ips)
                if changed:
                    self._load_ips()
                return changed

            stat = self.ip_pool_file.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            if signature == self._ip_pool_signature:
                return False
            self._load_ips()
            return True
        except OSError as e:
            logger.warning(f"检查IP池变更失败，继续使用当前快照: {e}")
            return False
    
    def _save_ips(self):
        """保存IP池到文件"""
        self.ip_pool_file.parent.mkdir(parents=True, exist_ok=True)
        temp_file = self.ip_pool_file.with_suffix(".json.tmp")
        try:
            data = [ip.model_dump(mode="json") for ip in self.ips.values()]
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
            temp_file.replace(self.ip_pool_file)
            stat = self.ip_pool_file.stat()
            self._ip_pool_signature = (stat.st_mtime_ns, stat.st_size)
        except Exception as e:
            logger.error(f"保存IP池失败: {e}")
            try:
                temp_file.unlink(missing_ok=True)
            except Exception:
                pass

    @staticmethod
    def _is_direct(ip: ProxyIP) -> bool:
        return IPPoolService._protocol_value(ip.protocol) == IPProtocol.DIRECT.value

    @staticmethod
    def _is_vmess(ip: ProxyIP) -> bool:
        return IPPoolService._protocol_value(ip.protocol) == IPProtocol.VMESS.value

    @staticmethod
    def _protocol_value(protocol) -> str:
        if isinstance(protocol, IPProtocol):
            return protocol.value
        return str(protocol)

    def _proxy_ips(self) -> List[ProxyIP]:
        return [ip for ip in self.ips.values() if not self._is_direct(ip)]

    @staticmethod
    def _playwright_proxy_config(ip: ProxyIP) -> Dict[str, str]:
        proxy: Dict[str, str] = {"server": f"{ip.protocol}://{ip.ip}:{ip.port}"}
        if ip.username:
            proxy["username"] = ip.username
        if ip.password:
            proxy["password"] = ip.password
        return proxy

    def get_playwright_proxy_config(
        self,
        ip: ProxyIP,
        *,
        target_host: Optional[str] = None,
        target_port: int = 443,
    ) -> Dict[str, str]:
        """Return a browser-compatible proxy, starting a VMess adapter when needed."""
        if self._is_vmess(ip):
            if target_host:
                return vmess_adapter_service.ensure_route(ip, target_host, target_port)
            return vmess_adapter_service.ensure_running(ip)
        if self._protocol_value(ip.protocol) == IPProtocol.SOCKS5.value and (ip.username or ip.password):
            return vmess_adapter_service.ensure_running(ip)
        return self._playwright_proxy_config(ip)

    async def _check_with_publish_browser(self, ip: ProxyIP) -> bool:
        """Use the same browser proxy path as publishing for proxy validation."""
        try:
            from playwright.async_api import async_playwright
            from config.conf import APP_ROOT

            proxy = self.get_playwright_proxy_config(ip)
            launch_options = {"headless": True, "proxy": proxy}
            chrome_candidates = sorted((APP_ROOT / "browsers").glob("chromium*/**/chrome.exe"))
            if chrome_candidates:
                launch_options["executable_path"] = str(chrome_candidates[-1].resolve())

            async with async_playwright() as p:
                browser = await p.chromium.launch(**launch_options)
                try:
                    page = await browser.new_page()
                    response = await page.goto(
                        "https://creator.douyin.com/creator-micro/content/upload",
                        wait_until="domcontentloaded",
                        timeout=30000,
                    )
                    title = await page.title()
                    status_code = response.status if response else 0
                    healthy = 200 <= status_code < 500 and bool(title)
                    if healthy:
                        logger.info(
                            f"IP {ip.ip}:{ip.port} 发布浏览器检测通过，状态码 {status_code}，标题 {title}"
                        )
                    return healthy
                finally:
                    await browser.close()
        except Exception as e:
            logger.warning(f"IP {ip.ip}:{ip.port} 发布浏览器检测失败: {e}")
            return False

    async def _update_geolocation(self, ip: ProxyIP, outbound_ip: str) -> None:
        """Update location metadata from the verified proxy egress IP."""
        if not outbound_ip:
            return

        now = datetime.now()
        if (
            ip.outbound_ip == outbound_ip
            and ip.country
            and ip.geo_checked_at
            and now - ip.geo_checked_at < timedelta(hours=24)
        ):
            return

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"https://ipwho.is/{outbound_ip}")
            if response.status_code != 200:
                return

            data = response.json()
            if not data.get("success", True):
                return

            connection = data.get("connection") or {}
            ip.country = data.get("country_code") or data.get("country") or ip.country
            ip.region = data.get("region") or None
            ip.city = data.get("city") or None
            ip.isp = connection.get("isp") or connection.get("org") or ip.isp
            ip.outbound_ip = outbound_ip
            ip.geo_checked_at = now
            logger.info(
                f"IP {ip.ip}:{ip.port} 位置已更新: {ip.country} {ip.region or ''} {ip.city or ''}"
            )
        except Exception as e:
            logger.warning(f"IP {ip.ip}:{ip.port} 位置查询失败，不影响健康检测: {e}")
    
    def add_ip(self, request: AddIPRequest) -> ProxyIP:
        """添加IP到池中"""
        protocol_value = self._protocol_value(request.protocol)
        if protocol_value == IPProtocol.DIRECT.value:
            request.ip = "127.0.0.1"
            request.port = 0
        elif request.port <= 0 or request.port > 65535:
            raise ValueError("代理端口必须在 1-65535 之间")

        for existing in self.ips.values():
            if (
                existing.ip == request.ip
                and existing.port == request.port
                and self._protocol_value(existing.protocol) == protocol_value
            ):
                raise ValueError(f"IP {request.ip}:{request.port} 已存在")

        if protocol_value == IPProtocol.VMESS.value and not str(request.vmess_uuid or "").strip():
            raise ValueError("VMess节点必须填写UUID")
        if protocol_value == IPProtocol.VMESS.value and str(request.vmess_network or "tcp").lower() not in {"tcp", "ws", "grpc"}:
            raise ValueError("VMess传输协议仅支持 tcp、ws 或 grpc")

        ip = ProxyIP(
            ip=request.ip,
            port=request.port,
            protocol=request.protocol,
            username=request.username,
            password=request.password,
            ip_type=request.ip_type,
            country=request.country,
            region=request.region,
            city=request.city,
            isp=request.isp,
            max_bindings=request.max_bindings,
            note=request.note,
            provider=request.provider,
            vmess_uuid=request.vmess_uuid,
            vmess_alter_id=request.vmess_alter_id,
            vmess_security=request.vmess_security,
            vmess_network=request.vmess_network,
            vmess_header_type=request.vmess_header_type,
            vmess_host=request.vmess_host,
            vmess_path=request.vmess_path,
            vmess_tls=request.vmess_tls,
            vmess_sni=request.vmess_sni,
            vmess_allow_insecure=request.vmess_allow_insecure,
        )
        if not self._is_direct(ip):
            ip.status = IPStatus.CHECKING
        
        self.ips[ip.id] = ip
        self._save_ips()
        logger.info(f"添加IP: {ip.ip}:{ip.port}")
        return ip
    
    def get_ip(self, ip_id: str) -> Optional[ProxyIP]:
        """获取单个IP"""
        return self.ips.get(ip_id)

    def update_ip_note(self, ip_id: str, note: Optional[str]) -> Optional[ProxyIP]:
        """更新IP备注并持久化。"""
        ip = self.ips.get(ip_id)
        if not ip:
            return None
        ip.note = str(note or "").strip() or None
        ip.updated_at = datetime.now()
        self._save_ips()
        return ip
    
    def list_ips(
        self,
        status: Optional[IPStatus] = None,
        ip_type: Optional[IPSourceType] = None,
        region: Optional[str] = None
    ) -> List[ProxyIP]:
        """获取IP列表"""
        ips = list(self.ips.values())
        
        if status:
            ips = [ip for ip in ips if ip.status == status]
        if ip_type:
            ips = [ip for ip in ips if ip.ip_type == ip_type]
        if region:
            ips = [ip for ip in ips if ip.region == region]
        
        return ips
    
    def delete_ip(self, ip_id: str) -> bool:
        """删除IP"""
        if ip_id in self.ips:
            ip = self.ips[ip_id]
            del self.ips[ip_id]
            if self._is_vmess(ip) or (
                self._protocol_value(ip.protocol) == IPProtocol.SOCKS5.value and (ip.username or ip.password)
            ):
                vmess_adapter_service.stop(ip_id)
            self._save_ips()
            logger.info(f"删除IP: {ip.ip}:{ip.port}")
            return True
        return False
    
    def update_ip_status(self, ip_id: str, status: IPStatus):
        """更新IP状态"""
        if ip_id in self.ips:
            self.ips[ip_id].status = status
            self.ips[ip_id].updated_at = datetime.now()
            self._save_ips()

    def mark_ip_failed(self, ip_id: str, reason: str = "") -> bool:
        """Mark a proxy as failed after a live consumer cannot use it."""
        ip = self.ips.get(ip_id)
        if not ip:
            return False

        now = datetime.now()
        ip.status = IPStatus.FAILED
        ip.last_check_at = now
        ip.last_check_error = str(reason or "代理出口验证失败")[:1000]
        ip.fail_count += 1
        ip.updated_at = now
        self._save_ips()
        logger.warning(
            f"IP {ip.ip}:{ip.port} 已标记为失效: {ip.last_check_error}"
        )
        return True
    
    def bind_account_to_ip(self, ip_id: str, account_id: str) -> bool:
        """绑定账号到IP"""
        ip = self.ips.get(ip_id)
        if not ip:
            raise ValueError(f"IP {ip_id} 不存在")
        
        # 已绑定到当前 IP 的账号不应因为达到上限而无法再次确认绑定。
        if account_id not in ip.bound_account_ids and len(ip.bound_account_ids) >= ip.max_bindings:
            raise ValueError(f"IP已达到绑定上限 ({ip.max_bindings})")
        
        # 先解绑该账号在其他IP的绑定
        self.unbind_account(account_id)
        
        # 添加绑定
        if account_id not in ip.bound_account_ids:
            ip.bound_account_ids.append(account_id)
            ip.updated_at = datetime.now()
            self._save_ips()
            logger.info(f"绑定账号 {account_id} 到IP {ip.ip}:{ip.port}")
        
        return True
    
    def unbind_account(self, account_id: str) -> bool:
        """解绑账号"""
        for ip in self.ips.values():
            if account_id in ip.bound_account_ids:
                ip.bound_account_ids.remove(account_id)
                ip.updated_at = datetime.now()
                self._save_ips()
                logger.info(f"解绑账号 {account_id}")
                return True
        return False

    def set_ip_account_bindings(self, ip_id: str, account_ids: List[str]) -> int:
        """将指定 IP 的账号绑定关系同步为最终列表。

        批量绑定弹窗提交的是“最终选择结果”，而不是增量添加列表。
        因此必须同时移除本 IP 中未被选中的账号；否则前端取消勾选后，
        旧绑定仍会留在 ip_pool.json，页面总绑定数也不会归零。
        """
        ip = self.ips.get(ip_id)
        if not ip:
            raise ValueError(f"IP {ip_id} 不存在")

        desired = list(dict.fromkeys(str(account_id).strip() for account_id in account_ids if str(account_id).strip()))
        if len(desired) > ip.max_bindings:
            raise ValueError(f"IP已达到绑定上限 ({ip.max_bindings})")

        desired_set = set(desired)
        current_set = set(ip.bound_account_ids)

        # 先从其他 IP 移除待绑定账号，避免同一账号同时存在多条绑定关系。
        changed_ips = []
        for other_ip in self.ips.values():
            if other_ip.id == ip_id:
                continue
            retained = [account_id for account_id in other_ip.bound_account_ids if account_id not in desired_set]
            if len(retained) != len(other_ip.bound_account_ids):
                other_ip.bound_account_ids = retained
                other_ip.updated_at = datetime.now()
                changed_ips.append(other_ip)

        if current_set != desired_set or len(ip.bound_account_ids) != len(desired):
            ip.bound_account_ids = desired
            ip.updated_at = datetime.now()
            changed_ips.append(ip)

        if changed_ips:
            self._save_ips()
            logger.info(f"同步IP {ip.ip}:{ip.port} 绑定账号: {len(desired)} 个")
        return len(desired)
    
    def get_ip_for_account(self, account_id: str) -> Optional[ProxyIP]:
        """获取账号绑定的IP"""
        self.reload_if_changed()
        for ip in self.ips.values():
            if account_id in ip.bound_account_ids:
                return ip
        return None
    
    def auto_bind_account(
        self,
        account_id: str,
        prefer_region: Optional[str] = None
    ) -> Optional[ProxyIP]:
        """自动为账号分配IP"""
        # 1. 优先选择同地区的可用IP
        candidates = []
        
        if prefer_region:
            candidates = [
                ip for ip in self.ips.values()
                if ip.region == prefer_region
                and len(ip.bound_account_ids) < ip.max_bindings
                and ip.status == IPStatus.AVAILABLE
                and not self._is_direct(ip)
            ]
        
        # 2. 如果没有同地区的，选择任意可用IP
        if not candidates:
            candidates = [
                ip for ip in self.ips.values()
                if len(ip.bound_account_ids) < ip.max_bindings
                and ip.status == IPStatus.AVAILABLE
                and not self._is_direct(ip)
            ]
        
        if not candidates:
            logger.warning(f"没有可用IP为账号 {account_id} 分配")
            return None
        
        # 选择绑定数最少的IP
        best_ip = min(candidates, key=lambda x: len(x.bound_account_ids))
        self.bind_account_to_ip(best_ip.id, account_id)
        return best_ip
    
    async def check_ip_health(self, ip: ProxyIP) -> bool:
        """检测IP健康状态"""
        healthy = False
        try:
            ip.last_check_at = datetime.now()

            if self._is_direct(ip):
                logger.info(f"本机直连配置不作为代理IP检测: {ip.ip}:{ip.port}")
                self._save_ips()
                return True

            proxy_url = None
            if self._is_vmess(ip):
                proxy_url = self.get_playwright_proxy_config(ip)["server"]
            else:
                proxy_url = ip.to_proxy_url()
            client_kwargs = {"timeout": 10.0}
            
            # 只有当proxy_url存在时才设置代理
            if proxy_url:
                client_kwargs["proxy"] = proxy_url
            
            async with httpx.AsyncClient(**client_kwargs) as client:
                # 真实代理需要验证公网出口是否能通过代理访问。
                started_at = time.perf_counter()
                try:
                    response = await client.get("https://api.ipify.org?format=json")
                    
                    if 200 <= response.status_code < 400:
                        latency_ms = round((time.perf_counter() - started_at) * 1000)
                        outbound_ip = ""
                        try:
                            outbound_ip = response.json().get("ip", "")
                        except Exception:
                            outbound_ip = response.text.strip()
                        logger.info(
                            f"IP {ip.ip}:{ip.port} 健康检测通过，出口 {outbound_ip}，延迟 {latency_ms}ms"
                        )
                        await self._update_geolocation(ip, outbound_ip)
                        healthy = True
                        return True
                    else:
                        logger.warning(f"IP {ip.ip}:{ip.port} 返回状态码 {response.status_code}")
                        return False
                except Exception as e:
                    # 备用公网出口检测地址。
                    try:
                        response = await client.get("https://httpbin.org/ip")
                        if response.status_code == 200:
                            outbound_ip = str(response.json().get("origin", "")).split(",")[0].strip()
                            await self._update_geolocation(ip, outbound_ip)
                            logger.info(
                                f"IP {ip.ip}:{ip.port} 备用健康检测通过，出口 {outbound_ip or '未知'}"
                            )
                            healthy = True
                            return True
                    except:
                        pass
                    if await self._check_with_publish_browser(ip):
                        healthy = True
                        return True
                    raise e
                    
        except Exception as e:
            logger.error(f"IP {ip.ip}:{ip.port} 健康检测失败: {e}")
            return False
        finally:
            if not self._is_direct(ip):
                ip.total_used += 1
                if healthy:
                    ip.success_count += 1
                else:
                    ip.fail_count += 1
                ip.updated_at = datetime.now()
                self._save_ips()
    
    async def batch_check_health(self) -> Dict[str, bool]:
        """批量检测IP健康状态"""
        results = {}
        tasks = []
        
        for ip_id, ip in self.ips.items():
            if self._is_direct(ip):
                ip.last_check_at = datetime.now()
                continue
            task = self.check_ip_health(ip)
            tasks.append((ip_id, task))
        
        for ip_id, task in tasks:
            healthy = await task
            results[ip_id] = healthy
            
            # 更新状态
            if healthy:
                self.update_ip_status(ip_id, IPStatus.AVAILABLE)
            else:
                self.update_ip_status(ip_id, IPStatus.FAILED)
        
        return results
    
    def record_usage(self, ip_id: str, success: bool):
        """记录IP使用结果"""
        if ip_id in self.ips:
            ip = self.ips[ip_id]
            ip.total_used += 1
            
            if success:
                ip.success_count += 1
            else:
                ip.fail_count += 1
            
            ip.last_used_at = datetime.now()
            self._save_ips()
    
    def get_statistics(self) -> IPStatsResponse:
        """获取IP池统计"""
        proxy_ips = self._proxy_ips()
        total = len(proxy_ips)
        direct = len(self.ips) - total
        available = sum(1 for ip in proxy_ips if ip.status == IPStatus.AVAILABLE)
        in_use = sum(1 for ip in proxy_ips if ip.status == IPStatus.IN_USE)
        failed = sum(1 for ip in proxy_ips if ip.status == IPStatus.FAILED)
        banned = sum(1 for ip in proxy_ips if ip.status == IPStatus.BANNED)
        
        total_bindings = sum(len(ip.bound_account_ids) for ip in self.ips.values())
        
        # 计算平均成功率
        success_rates = [ip.success_rate for ip in proxy_ips if ip.total_used > 0]
        avg_success_rate = sum(success_rates) / len(success_rates) if success_rates else 0.0
        
        return IPStatsResponse(
            total=total,
            total_with_direct=len(self.ips),
            direct=direct,
            available=available,
            in_use=in_use,
            failed=failed,
            banned=banned,
            total_bindings=total_bindings,
            avg_success_rate=round(avg_success_rate, 2)
        )


# 全局单例
_ip_pool_service: Optional[IPPoolService] = None


def get_ip_pool_service() -> IPPoolService:
    """获取IP池服务单例"""
    global _ip_pool_service
    if _ip_pool_service is None:
        _ip_pool_service = IPPoolService()
    return _ip_pool_service
