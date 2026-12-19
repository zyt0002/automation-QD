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
        target = f"{ip}:{port}"
        proc = self._run_adb("connect", target, timeout=8)
        out = (proc.stdout + proc.stderr).lower()
        if "connected to" in out or "already connected" in out:
            if target in self.list_devices():
                return target
        return None

    def _get_local_lan_prefixes(self) -> list[str]:
        """获取本机所在的局域网 /24 网段前缀（例如 192.168.1）。"""
        prefixes: list[str] = []
        # 优先使用默认出网网卡的局域网 IP
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("223.5.5.5", 80))
            local_ip = s.getsockname()[0]
            s.close()
            if local_ip and not local_ip.startswith("127."):
                prefixes.append(".".join(local_ip.split(".")[:3]))
        except OSError:
            pass

        # 若上次记录过 wifi_ip，也把它的网段加进来
        if self.wifi_ip and self.wifi_ip.count(".") == 3:
            p = ".".join(self.wifi_ip.split(".")[:3])
            if p not in prefixes:
                prefixes.append(p)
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
        """并发扫描局域网内开放了 wifi_port 的安卓真机（通常 < 1 秒完成）。"""
        prefixes = self._get_local_lan_prefixes()
        if not prefixes:
            return None

        logger.info("正在局域网扫描端口 %d 寻找真机（网段: %s）...", self.wifi_port, ", ".join(prefixes))
        candidate_ips: list[str] = []
        for prefix in prefixes:
            ips = [f"{prefix}.{i}" for i in range(1, 255)]
            with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
                for res in ex.map(lambda ip: self._probe_tcp(ip, self.wifi_port), ips):
                    if res:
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

    def wake_screen(self, serial: str) -> None:
        self._run_adb("-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
        time.sleep(0.5)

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
