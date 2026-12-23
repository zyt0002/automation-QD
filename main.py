from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# 限制底层推理线程，避免后台运行时抢占游戏/前台应用 CPU
os.environ.setdefault("OMP_NUM_THREADS", "2")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
os.environ.setdefault("MKL_NUM_THREADS", "2")

import uiautomator2 as u2
import yaml

from notifier import send_windows_notification
from phone_controller import PhoneController, QIDIAN_PACKAGE
from qidian_bot import AccountRunReport, QidianBot

BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
REPORTS_DIR = BASE_DIR / "reports"


def set_low_process_priority() -> None:
    """在 Windows 下将当前进程设为低于正常优先级，确保前台游戏零掉帧。"""
    if sys.platform != "win32":
        return
    try:
        BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass


def setup_logging() -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOGS_DIR / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_path, encoding="utf-8"),
        ],
    )
    return log_path


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def fmt_delta(before: int | None, after: int | None) -> str:
    if before is None and after is None:
        return "未识别"
    if before is None:
        return f"当前 {after}"
    if after is None:
        return f"初始 {before}"
    diff = after - before
    sign = "+" if diff >= 0 else ""
    return f"{before} -> {after}（{sign}{diff}）"


def render_report(reports: list[AccountRunReport]) -> str:
    lines = [
        f"# 起点读书真机双开自动化汇总（{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）",
        "",
    ]
    for r in reports:
        status_icon = "✅ 成功" if r.success else f"❌ 中断：{r.error}"
        lines.extend(
            [
                f"## {r.account_name}（user_id={r.user_id}）- {status_icon}",
                f"- 识别昵称：{r.after.nickname or r.before.nickname or '未识别'}",
                f"- 今日签到：{r.checkin_status}（{r.after.streak_days or r.before.streak_days or '连签信息未识别'}）",
                f"- 激励任务广告完成：{r.incentive_ads_done} 轮",
                f"- 3个广告任务完成：{r.three_ads_done} 轮",
                f"- 章节卡变化：{fmt_delta(r.before.chapter_cards, r.after.chapter_cards)}",
                f"- 本周收益变化：{fmt_delta(r.before.weekly_points, r.after.weekly_points)}",
                f"- 积分商城变化：{fmt_delta(r.before.mall_points, r.after.mall_points)}",
                f"- 余额变化：{fmt_delta(r.before.balance, r.after.balance)}",
                f"- 执行速率：总耗时 {r.elapsed_seconds:.1f}s | OCR 调用 {r.ocr_calls} 次（均耗 {r.ocr_avg_ms:.0f}ms）",
                f"- 人机验证人工接力次数：{r.captcha_triggers}",
            ]
        )
        if r.rewards_claimed:
            lines.append(f"- 弹窗领奖记录：{'；'.join(r.rewards_claimed)}")
        lines.append(f"- 未代做项：{'；'.join(r.skipped_notes)}")
        lines.append("")
    return "\n".join(lines)


def cmd_check(cfg: dict[str, Any], config_path: Path) -> int:
    phone = PhoneController.from_config(cfg, config_path=config_path)
    print(f"ADB: {phone.adb_exe}")
    print(f"配置无线地址: {phone.wifi_ip or '(自动发现)'}:{phone.wifi_port} (局域网自动找回={'开' if phone.auto_scan_lan else '关'})")
    devices = phone.list_devices()
    print(f"当前在线设备: {devices or '无'}")
    serial = phone.resolve_serial()
    model = phone.get_device_model(serial)
    conn_type = "Wi-Fi 无线" if ":" in serial else "USB 有线"
    print(f"选中真机: {serial} [{conn_type}] | 机型: {model}")

    spaces = phone.list_user_spaces(serial)
    print("\n检测到的用户空间 / 应用分身：")
    for s in spaces:
        tag = "主身" if s.user_id == 0 else "分身/多用户"
        print(f"  - user_id={s.user_id} ({tag}, {s.name}) | 已安装起点读书: {'是' if s.has_qidian else '否'}")
    return 0


def cmd_wifi(cfg: dict[str, Any], config_path: Path) -> int:
    phone = PhoneController.from_config(cfg, config_path=config_path)
    ip, port = phone.enable_wifi_adb()
    print(f"✅ 已成功开启真机无线 ADB：{ip}:{port}")
    print(f"已自动将 wifi_ip=\"{ip}\" 写入 {config_path}")
    print("现在可以直接拔掉 USB 数据线！后续只要手机不重启，脚本会自动无线连接（IP 变了也会自动扫描找回）。")
    return 0


def cmd_inspect(cfg: dict[str, Any], config_path: Path) -> int:
    phone = PhoneController.from_config(cfg, config_path=config_path)
    serial = phone.resolve_serial()
    d = u2.connect(serial)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    xml_path = LOGS_DIR / "inspect_phone.xml"
    png_path = LOGS_DIR / "inspect_phone.png"
    xml_path.write_text(d.dump_hierarchy(compressed=False), encoding="utf-8")
    d.screenshot(str(png_path))
    print(f"已导出真机当前画面控件树与截图：\n  - {xml_path}\n  - {png_path}")
    return 0


def cmd_run(cfg: dict[str, Any], target_user: int | None, config_path: Path) -> int:
    set_low_process_priority()
    log_path = setup_logging()
    logging.info("已启用低 CPU 占用模式（Windows BELOW_NORMAL 优先级 + 限制 OCR 线程 + 540px 缩图识别）")
    phone_cfg = cfg.get("phone", {})
    phone = PhoneController.from_config(cfg, config_path=config_path)
    serial = phone.resolve_serial()
    conn_type = "Wi-Fi 无线" if ":" in serial else "USB 有线"
    logging.info("已连接真机: %s [%s] (%s)", serial, conn_type, phone.get_device_model(serial))

    if phone_cfg.get("wake_screen", True):
        phone.wake_screen(serial)

    accounts = [a for a in cfg.get("accounts", []) if a.get("enabled", True)]
    resolved_accounts: list[tuple[dict[str, Any], int]] = []
    for acc in accounts:
        uid = phone.resolve_account_user_id(serial, acc["user_id"])
        if target_user is not None and uid != target_user:
            continue
        resolved_accounts.append((acc, uid))

    if target_user is not None and not resolved_accounts:
        resolved_accounts.append(({"name": f"用户空间{target_user}", "expected_nickname": ""}, target_user))

    reports: list[AccountRunReport] = []
    cooldown = int(phone_cfg.get("switch_cooldown_seconds", 3))

    for idx, (acc, uid) in enumerate(resolved_accounts):
        logging.info("==================================================")
        logging.info("开始处理 %s（user_id=%d）", acc["name"], uid)
        if phone_cfg.get("wake_screen", True):
            phone.wake_screen(serial)
        try:
            bot = QidianBot(
                phone=phone,
                serial=serial,
                user_id=uid,
                account_cfg=acc,
                full_cfg=cfg,
                debug_dir=LOGS_DIR / "snapshots",
            )
            rep = bot.run()
        except Exception as exc:
            logging.exception("处理 %s 时出错: %s", acc["name"], exc)
            rep = AccountRunReport(account_name=acc["name"], user_id=uid, success=False, error=str(exc))

        reports.append(rep)

        # 跑完当前号后强停该分身进程并回桌面，避免下一个号抢前台或残留跳转页
        phone.stop_app_for_user(serial, uid, QIDIAN_PACKAGE)
        phone._run_adb("-s", serial, "shell", "input", "keyevent", "KEYCODE_HOME")
        if idx < len(resolved_accounts) - 1:
            time.sleep(cooldown)

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_text = render_report(reports)
    latest_path = REPORTS_DIR / "latest_report.md"
    latest_path.write_text(report_text, encoding="utf-8")

    print("\n" + report_text)
    print(f"详细日志：{log_path}")
    print(f"最新战报：{latest_path}")

    ok_cnt = sum(1 for r in reports if r.success)
    send_windows_notification(
        "起点读书真机双号自动化完毕",
        f"共处理 {len(reports)} 个账号，成功 {ok_cnt} 个。详情见 E:\\Code\\qidian_auto\\reports\\latest_report.md",
    )
    return 0 if ok_cnt == len(reports) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="起点读书真机应用分身双开自动化工具")
    parser.add_argument("--config", default=str(BASE_DIR / "config.yaml"), help="配置文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="检查真机 ADB 连接（USB/无线）与主身/应用分身用户空间")
    sub.add_parser("wifi", help="将当前 USB 连接的真机一键开启无线 ADB 并记录 IP")
    sub.add_parser("inspect", help="导出真机当前界面控件树与截图")

    p_run = sub.add_parser("run", help="执行起点读书真机双号自动化任务")
    p_run.add_argument("--user", type=int, default=None, help="仅运行指定 user_id（如 0 或 999）")

    args = parser.parse_args()
    config_path = Path(args.config)
    cfg = load_config(config_path)

    if args.command == "check":
        return cmd_check(cfg, config_path)
    if args.command == "wifi":
        return cmd_wifi(cfg, config_path)
    if args.command == "inspect":
        return cmd_inspect(cfg, config_path)
    if args.command == "run":
        return cmd_run(cfg, args.user, config_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
