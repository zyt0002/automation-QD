from __future__ import annotations

import concurrent.futures
import logging
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adbutils import adb as adbutils_adb
from adbutils._utils import adb_path as get_bundled_adb_path

logger = logging.getLogger("qidian_auto")

QIDIAN_PACKAGE = "com.qidian.QDReader"
QIDIAN_LAUNCHER_ACTIVITY = "com.qidian.QDReader/.ui.activity.SplashActivity"


@dataclass
class PhoneUserSpace:
    user_id: int
    name: str
    has_qidian: bool


class PhoneController:
    """安卓真机（USB / Wi-Fi 无线调试 + 局域网自动发现）及系统应用分身控制器。"""

    def __init__(
        self,
        serial: str | None = None,
        wifi_ip: str | None = None,
        wifi_port: int = 5555,
        auto_scan_lan: bool = True,
        expected_model: str | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.adb_exe = get_bundled_adb_path()
        self.configured_serial = (serial or "").strip()
        self.wifi_ip = (wifi_ip or "").strip()
        self.wifi_port = int(wifi_port or 5555)
        self.auto_scan_lan = bool(auto_scan_lan)
        self.expected_model = (expected_model or "").strip()
        self.config_path = config_path

    @classmethod
    def from_config(cls, cfg: dict[str, Any], config_path: Path | None = None) -> "PhoneController":
        p = cfg.get("phone", {}) or {}
        return cls(
            serial=p.get("serial"),
            wifi_ip=p.get("wifi_ip"),
            wifi_port=int(p.get("wifi_port", 5555)),
            auto_scan_lan=bool(p.get("auto_scan_lan", True)),
            expected_model=p.get("expected_model"),
            config_path=config_path,
        )

    def _run_adb(self, *args: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
        cmd = [self.adb_exe, *args]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def list_devices(self) -> list[str]:
        devices = adbutils_adb.device_list()
        return [d.serial for d in devices if d.serial]

    def _try_connect_wifi(self, ip: str, port: int) -> str | None:
        if not self._probe_tcp(ip, port, timeout=0.8):
            return None
        target = f"{ip}:{port}"
        try:
            proc = self._run_adb("connect", target, timeout=8)
        except subprocess.TimeoutExpired:
            return None
        out = (proc.stdout + proc.stderr).lower()
        if "connected to" in out or "already connected" in out:
            if target in self.list_devices():
                return target
        return None

    def _get_arp_neighbor_ips(self) -> list[str]:
        """读取 Windows ARP 缓存中的活跃局域网设备 IP（连在电脑热点上的手机会直接出现在这里，探测极快）。"""
        ips: list[str] = []
        try:
            proc = subprocess.run(
                ["arp", "-a"],
                capture_output=True,
                text=True,
                encoding="gbk",
                errors="replace",
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for line in proc.stdout.splitlines():
                m = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F-]{17})\s+", line)
                if not m:
                    continue
                ip = m.group(1)
                # 排除广播、组播与回环
                last_octet = int(ip.split(".")[-1])
                if ip.startswith(("127.", "224.", "239.", "255.")) or last_octet in (0, 255):
                    continue
                if ip not in ips:
                    ips.append(ip)
        except Exception:
            pass
        # 优先把 Windows 移动热点网段 (192.168.137.x) 排到最前面
        ips.sort(key=lambda x: (0 if x.startswith("192.168.137.") else 1, x))
        return ips

    def _get_local_lan_prefixes(self) -> list[str]:
        """获取本机所有私有局域网网卡的 /24 网段（自动覆盖主网卡、Windows 移动热点 192.168.137.x 等）。"""
        prefixes: list[str] = []

        def add_ip(ip: str) -> None:
            if not ip or ip.count(".") != 3:
                return
            if ip.startswith(("127.", "169.254.")):
                return
            # 仅收录常见私有网段，避免误扫公网
            first, second = int(ip.split(".")[0]), int(ip.split(".")[1])
            is_private = (
                first == 10
                or (first == 192 and second == 168)
                or (first == 172 and 16 <= second <= 31)
            )
            if not is_private:
                return
            prefix = ".".join(ip.split(".")[:3])
            if prefix not in prefixes:
                prefixes.append(prefix)

        # 1. 遍历本机所有网卡 IPv4（能直接抓到 Windows 热点 192.168.137.1、以太网、Wi-Fi 等）
        try:
            host_ips = socket.gethostbyname_ex(socket.gethostname())[2]
            for ip in host_ips:
                add_ip(ip)
        except OSError:
            pass

        # 2. 补充 ipconfig 中的所有 IPv4（防止 gethostbyname_ex 漏掉虚拟热点网卡）
        try:
            proc = subprocess.run(
                ["ipconfig"],
                capture_output=True,
                text=True,
                encoding="gbk",
                errors="replace",
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for ip in re.findall(r":\s*(\d+\.\d+\.\d+\.\d+)", proc.stdout):
                add_ip(ip)
        except Exception:
            pass

        # 3. 补充默认出网网卡和上次记录的 wifi_ip 网段
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("223.5.5.5", 80))
            add_ip(s.getsockname()[0])
            s.close()
        except OSError:
            pass

        if self.wifi_ip:
            add_ip(self.wifi_ip)

        # 优先扫描 Windows 移动热点网段 192.168.137
        prefixes.sort(key=lambda p: (0 if p == "192.168.137" else 1, p))
        return prefixes

    @staticmethod
    def _probe_tcp(ip: str, port: int, timeout: float = 0.25) -> str | None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            if s.connect_ex((ip, port)) == 0:
                return ip
        except OSError:
            return None
        finally:
            s.close()
        return None

    def _persist_wifi_ip(self, new_ip: str) -> None:
        """把最新发现的手机 IP 自动回写到 config.yaml（仅替换 wifi_ip 行，保留注释）。"""
        self.wifi_ip = new_ip
        if not self.config_path or not self.config_path.exists():
            return
        try:
            text = self.config_path.read_text(encoding="utf-8")
            updated, count = re.subn(
                r'(?m)^(\s*wifi_ip:\s*)"[^"]*"',
                rf'\1"{new_ip}"',
                text,
                count=1,
            )
            if count == 0:
                updated, count = re.subn(
                    r"(?m)^(\s*wifi_ip:\s*).*$",
                    rf'\1"{new_ip}"',
                    text,
                    count=1,
                )
            if count > 0 and updated != text:
                self.config_path.write_text(updated, encoding="utf-8")
                logger.info("已将最新手机局域网 IP 自动更新到配置: %s", new_ip)
        except Exception as exc:
            logger.debug("回写 wifi_ip 失败: %s", exc)

    def scan_lan_for_device(self) -> str | None:
        """先极速探测 ARP 活跃邻居（热点设备秒出），再并发扫描所有本地私有网段。"""
        # 阶段 1：优先探测 ARP 表里的活跃设备（电脑开热点时手机一定在里面，耗时 < 0.3s）
        arp_ips = self._get_arp_neighbor_ips()
        if arp_ips:
            logger.info("优先探测 %d 个局域网/热点活跃设备端口 %d ...", len(arp_ips), self.wifi_port)
            hit_ips: list[str] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=32) as ex:
                for res in ex.map(lambda ip: self._probe_tcp(ip, self.wifi_port), arp_ips):
                    if res:
                        hit_ips.append(res)
            for ip in hit_ips:
                serial = self._try_connect_wifi(ip, self.wifi_port)
                if not serial:
                    continue
                model = self.get_device_model(serial)
                if self.expected_model and self.expected_model.lower() not in model.lower():
                    logger.info("忽略非目标设备 %s (%s)", serial, model)
                    continue
                logger.info("极速找回目标真机: %s (%s)", serial, model)
                self._persist_wifi_ip(ip)
                return serial

        # 阶段 2：兜底并发扫描所有本机私有局域网 /24 网段（含 192.168.137 移动热点）
        prefixes = self._get_local_lan_prefixes()
        if not prefixes:
            return None

        logger.info("正在局域网扫描端口 %d 寻找真机（网段: %s）...", self.wifi_port, ", ".join(prefixes))
        candidate_ips: list[str] = []
        for prefix in prefixes:
            ips = [f"{prefix}.{i}" for i in range(1, 255)]
            with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
                for res in ex.map(lambda ip: self._probe_tcp(ip, self.wifi_port), ips):
                    if res and res not in candidate_ips:
                        candidate_ips.append(res)

        for ip in candidate_ips:
            serial = self._try_connect_wifi(ip, self.wifi_port)
            if not serial:
                continue
            model = self.get_device_model(serial)
            if self.expected_model and self.expected_model.lower() not in model.lower():
                logger.info("忽略非目标设备 %s (%s)", serial, model)
                continue
            logger.info("局域网自动找回目标真机: %s (%s)", serial, model)
            self._persist_wifi_ip(ip)
            return serial
        return None

    def get_phone_wifi_ip(self, serial: str) -> str | None:
        """从已连接的手机上读取其当前 Wi-Fi 局域网 IP。"""
        proc = self._run_adb("-s", serial, "shell", "ip", "-f", "inet", "addr", "show", "wlan0")
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", proc.stdout)
        if m:
            return m.group(1)
        proc2 = self._run_adb("-s", serial, "shell", "ip", "route")
        m2 = re.search(r"src\s+(\d+\.\d+\.\d+\.\d+)", proc2.stdout)
        return m2.group(1) if m2 else None

    def enable_wifi_adb(self) -> tuple[str, int]:
        """将当前 USB 连接的真机开启无线 ADB（端口取自 config.yaml 的 wifi_port），并自动保存 IP。"""
        devices = self.list_devices()
        usb_devices = [d for d in devices if ":" not in d]
        if not usb_devices:
            raise RuntimeError("请先用 USB 数据线连接手机并允许 USB 调试，再执行一键开启无线模式。")

        usb_serial = usb_devices[0]
        ip = self.get_phone_wifi_ip(usb_serial)
        if not ip:
            raise RuntimeError("未检测到手机 Wi-Fi 局域网 IP，请确认手机已连接到与电脑相同的 Wi-Fi。")

        proc = self._run_adb("-s", usb_serial, "tcpip", str(self.wifi_port))
        if proc.returncode != 0:
            raise RuntimeError(f"开启 adb tcpip {self.wifi_port} 失败: {proc.stdout} {proc.stderr}")

        time.sleep(2.0)
        connected = self._try_connect_wifi(ip, self.wifi_port)
        if not connected:
            raise RuntimeError(
                f"已开启端口 {self.wifi_port}，但无线连接 {ip}:{self.wifi_port} 失败，请确认手机与电脑在同一局域网且未开启 AP 隔离。"
            )
        self._persist_wifi_ip(ip)
        return ip, self.wifi_port

    def resolve_serial(self) -> str:
        if self.configured_serial:
            if ":" in self.configured_serial:
                self._run_adb("connect", self.configured_serial, timeout=8)
            devices = self.list_devices()
            if self.configured_serial in devices:
                return self.configured_serial
            raise RuntimeError(
                f"未检测到配置的真机 {self.configured_serial}。当前在线设备: {devices or '无'}"
            )

        devices = self.list_devices()
        # 1. 优先选当前已插线的 USB 真机（最稳定）
        usb_devices = [d for d in devices if ":" not in d]
        if usb_devices:
            return usb_devices[0]

        # 2. 其次选当前已保持在线的局域网 Wi-Fi 设备（过滤 127.0.0.1 本地回环）
        wifi_devices = [d for d in devices if ":" in d and not d.startswith("127.0.0.1:")]
        if wifi_devices:
            return wifi_devices[0]

        # 3. 尝试直连配置中记录的上次 Wi-Fi IP + 端口
        if self.wifi_ip:
            logger.info("未检测到 USB 连线，尝试无线连接 %s:%d ...", self.wifi_ip, self.wifi_port)
            serial = self._try_connect_wifi(self.wifi_ip, self.wifi_port)
            if serial:
                return serial
            logger.warning("上次记录的 %s:%d 连接失败（可能手机更换了局域网 IP）。", self.wifi_ip, self.wifi_port)

        # 4. 若 IP 变了，自动在当前局域网网段并发扫描 wifi_port 找回手机
        if self.auto_scan_lan:
            found = self.scan_lan_for_device()
            if found:
                return found

        raise RuntimeError(
            f"未检测到已连接的安卓真机（USB 及无线端口 {self.wifi_port} 均未找到）。\n"
            "如果手机重启过，请先插一次数据线双击 enable_wifi.bat 重新开启无线调试。"
        )

    def get_device_model(self, serial: str) -> str:
        brand = self._run_adb("-s", serial, "shell", "getprop", "ro.product.brand").stdout.strip()
        model = self._run_adb("-s", serial, "shell", "getprop", "ro.product.model").stdout.strip()
        android_ver = self._run_adb("-s", serial, "shell", "getprop", "ro.build.version.release").stdout.strip()
        return f"{brand} {model} (Android {android_ver})".strip()

    def list_user_spaces(self, serial: str) -> list[PhoneUserSpace]:
        """探测手机主空间及所有应用分身用户空间（兼容 vivo/OriginOS 999、MIUI 999、OPPO 999、Android 多用户 10+）。"""
        proc = self._run_adb("-s", serial, "shell", "pm", "list", "users")
        users: list[tuple[int, str]] = []
        for line in proc.stdout.splitlines():
            m = re.search(r"UserInfo\{(\d+):([^:}]+):", line)
            if m:
                users.append((int(m.group(1)), m.group(2).strip()))

        if not users:
            users = [(0, "Owner")]

        spaces: list[PhoneUserSpace] = []
        for uid, uname in users:
            pkg_proc = self._run_adb(
                "-s", serial, "shell", "pm", "list", "packages", "--user", str(uid), QIDIAN_PACKAGE
            )
            has_qd = f"package:{QIDIAN_PACKAGE}" in pkg_proc.stdout
            spaces.append(PhoneUserSpace(user_id=uid, name=uname, has_qidian=has_qd))
        return spaces

    def resolve_account_user_id(self, serial: str, configured_user_id: int | str) -> int:
        if isinstance(configured_user_id, int):
            return configured_user_id
        raw = str(configured_user_id).strip().lower()
        if raw.isdigit():
            return int(raw)
        if raw == "auto_clone":
            spaces = self.list_user_spaces(serial)
            clones = [s for s in spaces if s.user_id != 0 and s.has_qidian]
            if clones:
                return clones[0].user_id
            non_zero = [s for s in spaces if s.user_id != 0]
            if non_zero:
                return non_zero[0].user_id
            raise RuntimeError(
                "未在手机上检测到起点读书的「应用分身」用户空间。请确认已在手机系统设置中为起点读书开启应用分身。"
            )
        raise ValueError(f"不支持的 user_id 配置: {configured_user_id}")

    def is_screen_locked(self, serial: str) -> bool:
        proc = self._run_adb("-s", serial, "shell", "dumpsys", "window")
        out = proc.stdout or ""
        return "mDreamingLockscreen=true" in out or "mInputRestricted=true" in out

    def wake_screen(self, serial: str) -> None:
        self._run_adb("-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
        time.sleep(0.4)
        if self.is_screen_locked(serial):
            self._run_adb("-s", serial, "shell", "wm", "dismiss-keyguard")
            time.sleep(0.6)

    def resolve_main_activity(self, serial: str, package: str = QIDIAN_PACKAGE) -> str:
        proc = self._run_adb(
            "-s", serial, "shell", "cmd", "package", "resolve-activity", "--brief", package
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if "/" in ln]
        return lines[-1] if lines else QIDIAN_LAUNCHER_ACTIVITY

    def handle_double_app_resolver(self, d, user_id: int) -> bool:
        """处理 vivo / OriginOS 等系统的「选择要使用的应用」分身弹窗（主身 vs Ⅱ·起点读书）。"""
        try:
            cur = d.app_current()
            act = str(cur.get("activity") or "")
        except Exception:
            act = ""

        if "DoubleAppResolverActivity" not in act and "ResolverActivity" not in act:
            return False

        time.sleep(0.6)
        if user_id != 0:
            for pat in ("Ⅱ", "II", "分身"):
                elem = d(textContains=pat)
                if elem.exists:
                    elem.click()
                    time.sleep(1.2)
                    return True
            elems = d(textContains="起点")
            if elems.count >= 2:
                elems[1].click()
                time.sleep(1.2)
                return True
        else:
            exact = d(text="起点读书")
            if exact.exists:
                exact.click()
                time.sleep(1.2)
                return True
            elems = d(textContains="起点")
            if elems.count >= 1:
                elems[0].click()
                time.sleep(1.2)
                return True

        w, h = d.window_size()
        if user_id == 0:
            d.click(int(w * 0.14), int(h * 0.89))
        else:
            d.click(int(w * 0.35), int(h * 0.89))
        time.sleep(1.2)
        return True

    def launch_app_for_user(
        self,
        serial: str,
        user_id: int,
        package: str = QIDIAN_PACKAGE,
        force_restart: bool = False,
        u2_device=None,
    ) -> None:
        """精准拉起指定用户空间（主身 0 或分身 999）的起点读书。"""
        if force_restart:
            self._run_adb("-s", serial, "shell", "am", "force-stop", "--user", str(user_id), package)
            time.sleep(1.0)

        activity = self.resolve_main_activity(serial, package)
        proc = self._run_adb(
            "-s",
            serial,
            "shell",
            "am",
            "start",
            "--user",
            str(user_id),
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.LAUNCHER",
            "-f",
            "0x10200000",
            "-n",
            activity,
        )
        if proc.returncode != 0 or "Error" in (proc.stdout + proc.stderr):
            logger.warning("am start --user %d 返回异常，尝试不带 -n 方式: %s", user_id, proc.stdout + proc.stderr)
            self._run_adb(
                "-s",
                serial,
                "shell",
                "am",
                "start",
                "--user",
                str(user_id),
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.LAUNCHER",
                package,
            )

        if u2_device is not None:
            time.sleep(1.0)
            self.handle_double_app_resolver(u2_device, user_id)

    def stop_app_for_user(self, serial: str, user_id: int, package: str = QIDIAN_PACKAGE) -> None:
        self._run_adb("-s", serial, "shell", "am", "force-stop", "--user", str(user_id), package)
