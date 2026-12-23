from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from lxml import etree

import cv2
import uiautomator2 as u2

from phone_controller import PhoneController, QIDIAN_PACKAGE
from notifier import beep_alert, send_windows_notification

try:
    from rapidocr_onnxruntime import RapidOCR
except Exception:  # pragma: no cover
    RapidOCR = None

logger = logging.getLogger("qidian_auto")

CAPTCHA_KEYWORDS = (
    "安全验证",
    "请完成安全验证",
    "拖动下方滑块",
    "向右滑动",
    "完成拼图",
    "滑动拼图",
    "点击验证",
    "人机验证",
    "滑块验证",
    "tcaptcha",
)

DISMISS_POPUP_TEXTS = (
    "跳过",
    "我知道了",
    "知道了",
    "以后再说",
    "暂不更新",
    "稍后再说",
    "残忍拒绝",
    "不了，谢谢",
    "暂不开启",
)

FORBIDDEN_TASK_KEYWORDS = (
    "阅读",
    "猫耳",
    "玩游戏",
    "游戏",
    "充值",
    "小组件",
    "生日",
    "装扮",
    "白泽",
    "补签",
)


@dataclass
class UiNode:
    text: str
    desc: str
    res_id: str
    clazz: str
    clickable: bool
    bounds: tuple[int, int, int, int]

    @property
    def label(self) -> str:
        return (self.text or self.desc or "").strip()

    @property
    def cx(self) -> int:
        return (self.bounds[0] + self.bounds[2]) // 2

    @property
    def cy(self) -> int:
        return (self.bounds[1] + self.bounds[3]) // 2

    @property
    def width(self) -> int:
        return max(0, self.bounds[2] - self.bounds[0])

    @property
    def height(self) -> int:
        return max(0, self.bounds[3] - self.bounds[1])


@dataclass
class AccountMetrics:
    nickname: str = ""
    chapter_cards: int | None = None
    balance: int | None = None
    weekly_points: int | None = None
    mall_points: int | None = None
    streak_days: str = ""


@dataclass
class AccountRunReport:
    account_name: str
    user_id: int
    success: bool = False
    error: str = ""
    before: AccountMetrics = field(default_factory=AccountMetrics)
    after: AccountMetrics = field(default_factory=AccountMetrics)
    checkin_status: str = "未执行"
    incentive_ads_done: int = 0
    three_ads_done: int = 0
    one_ad_done: int = 0
    rewards_claimed: list[str] = field(default_factory=list)
    captcha_triggers: int = 0
    elapsed_seconds: float = 0.0
    ocr_calls: int = 0
    ocr_total_seconds: float = 0.0
    skipped_notes: list[str] = field(
        default_factory=lambda: [
            "每日/每周阅读时长、猫耳FM授权、玩游戏、充值、添加小组件、填生日、装扮任务（边界项，自动跳过）"
        ]
    )

    @property
    def ocr_avg_ms(self) -> float:
        if self.ocr_calls <= 0:
            return 0.0
        return (self.ocr_total_seconds / self.ocr_calls) * 1000.0


_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def parse_hierarchy(xml_text: str) -> list[UiNode]:
    nodes: list[UiNode] = []
    if not xml_text:
        return nodes
    try:
        root = etree.fromstring(xml_text.encode("utf-8"))
    except Exception:
        return nodes

    for elem in root.iter():
        b_str = elem.attrib.get("bounds", "")
        m = _BOUNDS_RE.match(b_str)
        if not m:
            continue
        bounds = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
        nodes.append(
            UiNode(
                text=elem.attrib.get("text", ""),
                desc=elem.attrib.get("content-desc", ""),
                res_id=elem.attrib.get("resource-id", ""),
                clazz=elem.attrib.get("class", ""),
                clickable=elem.attrib.get("clickable", "false") == "true",
                bounds=bounds,
            )
        )
    return nodes


class QidianBot:
    def __init__(
        self,
        phone: PhoneController,
        serial: str,
        user_id: int,
        account_cfg: dict[str, Any],
        full_cfg: dict[str, Any],
        debug_dir: Path,
    ) -> None:
        self.phone = phone
        self.serial = serial
        self.user_id = user_id
        self.account_cfg = account_cfg
        self.cfg = full_cfg
        self.debug_dir = debug_dir
        self.debug_dir.mkdir(parents=True, exist_ok=True)

        self.d = u2.connect(serial)
        self.d.implicitly_wait(4.0)
        info = self.d.window_size()
        self.w, self.h = info[0], info[1]
        self._ocr = (
            RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
            if RapidOCR is not None
            else None
        )
        self.report = AccountRunReport(
            account_name=account_cfg["name"],
            user_id=user_id,
        )

    def dump_ocr_nodes(self) -> list[UiNode]:
        """用本地 RapidOCR 识别当前屏幕文字与坐标（先缩放到 540px 宽降 CPU 并提速，再按比例还原坐标）。"""
        if self._ocr is None:
            return []
        try:
            t0 = time.perf_counter()
            img = self.d.screenshot(format="opencv")
            h0, w0 = img.shape[:2]
            scale = 1.0
            if w0 > 540:
                scale = 540.0 / float(w0)
                img_small = cv2.resize(
                    img, (540, int(round(h0 * scale))), interpolation=cv2.INTER_AREA
                )
            else:
                img_small = img
            res, _ = self._ocr(img_small)
            self.report.ocr_calls += 1
            self.report.ocr_total_seconds += time.perf_counter() - t0
        except Exception as exc:
            logger.debug("OCR 识别异常: %s", exc)
            return []
        nodes: list[UiNode] = []
        if not res:
            return nodes
        inv = 1.0 / scale
        for item in res:
            box, text, score = item
            if not text or float(score) < 0.5:
                continue
            xs = [int(round(pt[0] * inv)) for pt in box]
            ys = [int(round(pt[1] * inv)) for pt in box]
            nodes.append(
                UiNode(
                    text=str(text).strip(),
                    desc="ocr",
                    res_id="ocr",
                    clazz="ocr",
                    clickable=True,
                    bounds=(min(xs), min(ys), max(xs), max(ys)),
                )
            )
        return nodes

    def dump_nodes(self, include_ocr_if_sparse: bool = True) -> list[UiNode]:
        try:
            xml_text = self.d.dump_hierarchy(compressed=False)
        except Exception as exc:
            logger.warning("dump_hierarchy 异常: %s", exc)
            xml_text = ""
        nodes = parse_hierarchy(xml_text)
        if include_ocr_if_sparse:
            # 过滤系统状态栏与单标题壳子后，若页面可读文字少于 5 个，自动补一次本地 OCR
            app_labels = [
                n
                for n in nodes
                if n.label and n.cy > 60 and n.label not in ("福利中心",)
            ]
            if len(app_labels) < 5:
                nodes.extend(self.dump_ocr_nodes())
        return nodes

    def save_snapshot(self, tag: str) -> None:
        ts = time.strftime("%H%M%S")
        safe_tag = re.sub(r"[^a-zA-Z0-9_-]", "_", tag)
        try:
            self.d.screenshot(str(self.debug_dir / f"u{self.user_id}_{ts}_{safe_tag}.png"))
            xml_text = self.d.dump_hierarchy(compressed=False)
            (self.debug_dir / f"u{self.user_id}_{ts}_{safe_tag}.xml").write_text(
                xml_text, encoding="utf-8"
            )
        except Exception as exc:
            logger.debug("保存调试快照失败: %s", exc)

    def current_package(self) -> str:
        try:
            cur = self.d.app_current()
            return str(cur.get("package") or "")
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # 人机验证拦截（严格只提醒并等待人工完成，绝不代拖或尝试绕过）
    # ------------------------------------------------------------------
    def _detect_captcha(self, nodes: list[UiNode]) -> str | None:
        for n in nodes:
            combined = f"{n.text} {n.desc} {n.res_id}".lower()
            for kw in CAPTCHA_KEYWORDS:
                if kw.lower() in combined:
                    return kw
        return None

    def wait_if_captcha(self, context: str = "", use_ocr: bool = False) -> bool:
        """若当前出现滑块/人机验证，立即暂停并通知用户手动完成；返回 True 表示曾触发。"""
        nodes = self.dump_nodes(include_ocr_if_sparse=True)
        hit = self._detect_captcha(nodes)
        if not hit and use_ocr:
            hit = self._detect_captcha(self.dump_ocr_nodes())
        if not hit:
            return False

        self.report.captcha_triggers += 1
        captcha_cfg = self.cfg.get("captcha", {})
        timeout = int(captcha_cfg.get("wait_timeout_seconds", 300))

        logger.warning(
            "[%s] 检测到人机验证（关键词: %s，阶段: %s），已暂停自动操作，请在手机屏幕上手动完成验证...",
            self.report.account_name,
            hit,
            context,
        )
        if captcha_cfg.get("notify_sound", True):
            beep_alert(3)

        send_windows_notification(
            f"起点自动化需要你滑一下滑块（{self.report.account_name}）",
            f"用户空间 user={self.user_id} 触发了人机验证，在手机上手动拖完后脚本会自动继续执行。",
        )

        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(2.0)
            nodes = self.dump_nodes(include_ocr_if_sparse=True)
            still_hit = self._detect_captcha(nodes)
            if not still_hit and use_ocr:
                still_hit = self._detect_captcha(self.dump_ocr_nodes())
            if not still_hit:
                logger.info("[%s] 检测到人机验证已通过，自动恢复执行！", self.report.account_name)
                time.sleep(1.5)
                return True

        raise TimeoutError(f"[{self.report.account_name}] 等待人工完成人机验证超时（{timeout}s）")

    # ------------------------------------------------------------------
    # 通用弹窗与拟人基础交互
    # ------------------------------------------------------------------
    def click_node(self, node: UiNode, pause: float = 1.0) -> None:
        """在控件框内带微小自然随机偏移点击，操作间隔加入轻微随机抖动。"""
        max_dx = max(0, min(8, node.width // 4))
        max_dy = max(0, min(6, node.height // 4))
        tx = node.cx + random.randint(-max_dx, max_dx)
        ty = node.cy + random.randint(-max_dy, max_dy)
        self.d.click(tx, ty)
        jitter = random.uniform(0.85, 1.25)
        time.sleep(max(0.4, pause * jitter))

    def _human_browse_wait(self, total_seconds: int) -> None:
        """跳端进入京东/淘宝/美团/详情页后，模拟真人自然浏览停留（含 1~2 次轻柔小幅滑动）。"""
        actual_wait = total_seconds + random.uniform(0.5, 2.2)
        first_pause = min(6.0, actual_wait * 0.35)
        time.sleep(first_pause)
        # 第一次轻柔上滑浏览
        sx = self.w // 2 + random.randint(-40, 40)
        self.d.swipe(
            sx,
            int(self.h * random.uniform(0.62, 0.68)),
            sx + random.randint(-15, 15),
            int(self.h * random.uniform(0.42, 0.48)),
            random.uniform(0.28, 0.45),
        )
        second_pause = min(7.0, (actual_wait - first_pause) * 0.5)
        time.sleep(max(2.0, second_pause))
        # 第二次轻微回滑
        sx2 = self.w // 2 + random.randint(-40, 40)
        self.d.swipe(
            sx2,
            int(self.h * random.uniform(0.45, 0.50)),
            sx2 + random.randint(-15, 15),
            int(self.h * random.uniform(0.58, 0.64)),
            random.uniform(0.28, 0.45),
        )
        remaining = actual_wait - first_pause - second_pause
        if remaining > 0.5:
            time.sleep(remaining)

    def dismiss_common_popups(self, max_rounds: int = 3) -> None:
        for _ in range(max_rounds):
            self.wait_if_captcha("清理弹窗")
            nodes = self.dump_nodes()
            acted = False

            # 先捕获奖励弹窗里的「知道了」，并顺便记录到账文案
            know_btn = self._find_exact(nodes, "知道了")
            if know_btn:
                reward_texts = [
                    n.label
                    for n in nodes
                    if "恭喜获得" in n.label and len(n.label) <= 30
                ]
                if not reward_texts:
                    reward_texts = [
                        n.label
                        for n in nodes
                        if any(k in n.label for k in ("章节卡", "点币", "订阅券", "碎片"))
                        and len(n.label) <= 20
                    ][:2]
                if reward_texts:
                    summary = " / ".join(dict.fromkeys(reward_texts))
                    self.report.rewards_claimed.append(summary)
                    logger.info("[%s] 领取弹窗: %s", self.report.account_name, summary)
                self.click_node(know_btn, 1.0)
                acted = True
                continue

            for txt in DISMISS_POPUP_TEXTS:
                btn = self._find_exact(nodes, txt)
                if btn:
                    logger.info("[%s] 关闭弹窗按钮: %s", self.report.account_name, txt)
                    self.click_node(btn, 0.8)
                    acted = True
                    break

            if not acted:
                break

    @staticmethod
    def _find_exact(nodes: list[UiNode], text: str) -> UiNode | None:
        for n in nodes:
            if n.label == text:
                return n
        return None

    @staticmethod
    def _find_contains(nodes: list[UiNode], keyword: str) -> list[UiNode]:
        return [n for n in nodes if keyword in n.label]

    def _find_bottom_tab(self, nodes: list[UiNode], label: str) -> UiNode | None:
        for n in nodes:
            if n.label == label and n.cy >= int(self.h * 0.88):
                return n
        return None

    # ------------------------------------------------------------------
    # 应用启动、身份核验与数值采集
    # ------------------------------------------------------------------
    def launch_qidian(self) -> None:
        logger.info("[%s] 启动起点读书（user_id=%d）...", self.report.account_name, self.user_id)
        self.phone.wake_screen(self.serial)
        self.phone.launch_app_for_user(
            self.serial, self.user_id, QIDIAN_PACKAGE, force_restart=True, u2_device=self.d
        )
        time.sleep(5)
        self.phone.handle_double_app_resolver(self.d, self.user_id)
        self.dismiss_common_popups(max_rounds=4)
        self.wait_if_captcha("启动应用")

    def go_to_me_tab_and_collect(self, metrics: AccountMetrics, verify_identity: bool = False) -> None:
        self.phone.wake_screen(self.serial)
        for _ in range(4):
            nodes = self.dump_nodes()
            tab = self._find_bottom_tab(nodes, "我")
            if tab:
                self.click_node(tab, 2.0)
                break
            self.d.press("back")
            time.sleep(1.2)
            self.dismiss_common_popups(1)

        self.dismiss_common_popups(2)
        self.wait_if_captcha("进入我的页面")

        # 弱网或无线模式下，「我」页面可能需要几秒才刷出昵称和账户数字
        nodes = self.dump_nodes()
        for _ in range(5):
            if any(n.label in ("我的账户", "福利中心", "章节卡", "登录/注册") for n in nodes):
                break
            cur_pkg = self.current_package()
            if cur_pkg and cur_pkg != QIDIAN_PACKAGE:
                self.phone.launch_app_for_user(
                    self.serial, self.user_id, QIDIAN_PACKAGE, force_restart=False, u2_device=self.d
                )
            time.sleep(1.5)
            self.dismiss_common_popups(1)
            nodes = self.dump_nodes()

        # 提取昵称：通常在顶部区域（0.08h ~ 0.25h），优先匹配「书友」或较长的可读昵称
        top_labels = [
            n.label
            for n in nodes
            if int(self.h * 0.08) <= n.cy <= int(self.h * 0.24)
            and n.label
            and n.label not in ("我的账户", "充值", "每日福利", "福利中心", "去登录", "登录/注册")
            and not n.label.startswith("L")
        ]
        for lbl in top_labels:
            if "书友" in lbl or len(lbl) >= 3:
                metrics.nickname = lbl
                break

        # 若未登录直接报错提示
        if any(n.label in ("登录/注册", "点击登录", "立即登录") for n in nodes):
            raise RuntimeError(
                f"[{self.report.account_name}] 当前分身（user_id={self.user_id}）尚未登录起点读书账号，请先手动登录！"
            )

        expected = (self.account_cfg.get("expected_nickname") or "").strip()
        if verify_identity and expected:
            if expected not in (metrics.nickname or ""):
                raise RuntimeError(
                    f"[{self.report.account_name}] 账号身份核验失败！期望包含 '{expected}'，实际检测到 '{metrics.nickname}'。"
                )

        # 读取「余额 / 章节卡」上方紧邻数字
        metrics.chapter_cards = self._read_number_above_label(nodes, "章节卡")
        metrics.balance = self._read_number_above_label(nodes, "余额")
        logger.info(
            "[%s] 「我」页面信息 -> 昵称=%s, 余额=%s, 章节卡=%s",
            self.report.account_name,
            metrics.nickname or "(未识别)",
            metrics.balance,
            metrics.chapter_cards,
        )

    def _read_number_above_label(self, nodes: list[UiNode], label_text: str) -> int | None:
        anchor = self._find_exact(nodes, label_text)
        if not anchor:
            return None
        best_val: int | None = None
        best_dist = 999999
        for n in nodes:
            if not n.label or not re.fullmatch(r"\d+", n.label):
                continue
            dx = abs(n.cx - anchor.cx)
            dy = anchor.cy - n.cy
            if dx <= int(self.w * 0.12) and 0 < dy <= int(self.h * 0.08):
                dist = dx + dy
                if dist < best_dist:
                    best_dist = dist
                    best_val = int(n.label)
        return best_val

    # ------------------------------------------------------------------
    # 书架今日签到 + 连签礼包
    # ------------------------------------------------------------------
    def run_daily_checkin(self) -> None:
        logger.info("[%s] 开始执行今日签到检查...", self.report.account_name)
        nodes = self.dump_nodes()
        bookshelf_tab = self._find_bottom_tab(nodes, "书架")
        if bookshelf_tab:
            self.click_node(bookshelf_tab, 1.8)
            self.dismiss_common_popups(2)

        nodes = self.dump_nodes()
        sign_btn = None
        for n in nodes:
            if (
                any(k in n.label for k in ("签到兑好礼", "签到"))
                and n.cy <= int(self.h * 0.28)
                and n.cx >= int(self.w * 0.55)
            ):
                sign_btn = n
                break

        if not sign_btn:
            logger.info("[%s] 书架右上角未发现「签到」按钮（可能今日已签到或入口已折叠）。", self.report.account_name)
            self.report.checkin_status = "入口未见（可能已签）"
            return

        self.click_node(sign_btn, 2.5)
        self.wait_if_captcha("打开签到页")
        self.dismiss_common_popups(2)

        # 签到页内查找「签到 / 立即签到 / 领取连签礼包 / 领取」
        nodes = self.dump_nodes()
        acted = False
        for kw in ("立即签到", "签到", "领取连签礼包", "领礼包", "立即领取"):
            for n in nodes:
                if n.label == kw and n.cy >= int(self.h * 0.15):
                    logger.info("[%s] 点击签到页按钮: %s", self.report.account_name, n.label)
                    self.click_node(n, 2.0)
                    self.wait_if_captcha("执行签到")
                    self.dismiss_common_popups(2)
                    acted = True
                    break
            if acted:
                break

        self.report.checkin_status = "已触发签到/领取" if acted else "今日已签到"
        # 返回主界面
        for _ in range(2):
            nodes = self.dump_nodes()
            if self._find_bottom_tab(nodes, "我"):
                break
            self.d.press("back")
            time.sleep(1.2)

    # ------------------------------------------------------------------
    # 进入福利中心 & 采集福利中心数值
    # ------------------------------------------------------------------
    def open_welfare_center(self) -> None:
        logger.info("[%s] 进入「我的 -> 福利中心」...", self.report.account_name)
        for _ in range(5):
            # 自愈：若仍停留在屏蔽返回键的激励广告页，先点右上角 × 关闭
            cur_act = str((self.d.app_current() or {}).get("activity") or "")
            nodes = self.dump_nodes(include_ocr_if_sparse=True)
            if "ADActivity" in cur_act or any(k in n.label for n in nodes for k in ("恭喜已获得奖励", "已获得奖励")):
                logger.info("[%s] 检测到仍停留在广告页，先关闭广告...", self.report.account_name)
                self._close_ad_until_exit()
                time.sleep(1.5)
                nodes = self.dump_nodes(include_ocr_if_sparse=True)
            if self._is_in_welfare_center(nodes):
                return
            tab = self._find_bottom_tab(nodes, "我")
            if tab:
                self.click_node(tab, 1.5)
                break
            self.d.press("back")
            time.sleep(1.0)

        nodes = self.dump_nodes()
        welfare_btn = None
        for n in nodes:
            if "福利中心" in n.label or "做任务领章节卡" in n.label:
                welfare_btn = n
                break
        if not welfare_btn:
            self.save_snapshot("missing_welfare_entry")
            raise RuntimeError(f"[{self.report.account_name}] 在「我」页面未找到「福利中心」入口")

        self.click_node(welfare_btn, 3.0)
        # 等待 WebView 福利中心加载完成（首次打开可能需要 5~10 秒）
        for _ in range(15):
            self.wait_if_captcha("进入福利中心")
            self.dismiss_common_popups(1)
            nodes = self.dump_nodes()
            if self._is_in_welfare_center(nodes) and not any(
                n.res_id.endswith("browser_progress") for n in nodes
            ):
                time.sleep(1.0)
                return
            time.sleep(1.2)
        self.save_snapshot("welfare_not_loaded")

    @staticmethod
    def _is_in_welfare_center(nodes: list[UiNode]) -> bool:
        labels = [n.label for n in nodes]
        has_bottom_tabs = ("书架" in labels and "我" in labels)
        if has_bottom_tabs:
            return False
        return any(
            k in lbl
            for lbl in labels
            for k in ("本周收益", "积分商城", "激励任务", "完成任务得奖励", "完成3个广告任务", "福利中心")
        )

    def collect_welfare_metrics(self, metrics: AccountMetrics) -> None:
        nodes = self.dump_nodes()
        metrics.weekly_points = self._read_number_above_label(nodes, "本周收益")
        metrics.mall_points = self._read_number_above_label(nodes, "积分商城")
        for n in nodes:
            if "已连续签到" in n.label:
                metrics.streak_days = n.label
                break
        logger.info(
            "[%s] 福利中心数据 -> 本周收益=%s, 积分商城=%s, %s",
            self.report.account_name,
            metrics.weekly_points,
            metrics.mall_points,
            metrics.streak_days,
        )

    # ------------------------------------------------------------------
    # 精准定位福利中心目标任务按钮（按标题行 Y 坐标匹配，绝不误点边界任务）
    # ------------------------------------------------------------------
    def _find_action_button_for_section(
        self, nodes: list[UiNode], section_keyword: str
    ) -> tuple[str, UiNode | None]:
        """
        返回 (状态, 按钮节点):
        - ("done", None): 该板块已显示「已领取」/「已完成」
        - ("action", node): 找到对应的「去完成」或「领取」按钮
        - ("missing", None): 当前屏未找到该板块
        """
        anchor = None
        for n in nodes:
            if section_keyword in n.label:
                anchor = n
                break
        if not anchor:
            return ("missing", None)

        # 右侧按钮与标题的 Y 差值通常在 +-90px 以内（按屏幕高度 7% 自适应）
        y_tol = int(self.h * 0.08)
        candidates = [
            n
            for n in nodes
            if n.cx >= int(self.w * 0.62)
            and abs(n.cy - anchor.cy) <= y_tol
            and n.label in ("去完成", "领取", "立即领取", "已领取", "已完成")
        ]
        candidates.sort(key=lambda x: abs(x.cy - anchor.cy))
        if not candidates:
            return ("missing", None)

        btn = candidates[0]
        if btn.label in ("已领取", "已完成"):
            return ("done", None)
        return ("action", btn)

    # ------------------------------------------------------------------
    # 广告处理状态机（兼容跳端停留 15 秒型 + 直看倒计时型）
    # ------------------------------------------------------------------
    def handle_single_ad(self, task_label: str) -> bool:
        """点完「去完成」后，处理一整轮广告并返回福利中心领取奖励。"""
        ad_cfg = self.cfg.get("ad_settings", {})
        jump_wait = int(ad_cfg.get("jump_app_wait_seconds", 20))
        direct_max_wait = int(ad_cfg.get("direct_ad_max_wait_seconds", 48))

        # 1. 等待「加载中...」结束
        time.sleep(2.5)
        for _ in range(10):
            self.wait_if_captcha(f"{task_label}-广告加载")
            nodes = self.dump_nodes(include_ocr_if_sparse=True)
            if any("暂时没有合适的广告" in n.label or "暂无广告" in n.label for n in nodes):
                logger.warning("[%s] 提示暂无合适广告，跳过本轮重试。", self.report.account_name)
                return False
            if any("加载中" in n.label for n in nodes):
                time.sleep(1.0)
                continue
            break

        # 如果点完直接没进广告（例如直接弹出领奖弹窗或提示暂无广告留在福利中心）
        nodes = self.dump_nodes(include_ocr_if_sparse=True)
        if self._is_in_welfare_center(nodes):
            # 若没有领奖弹窗，说明未弹出广告（如暂无广告 Toast 已消失）
            has_reward_popup = self._find_exact(nodes, "知道了") is not None
            self.dismiss_common_popups(2)
            return has_reward_popup

        start_ts = time.time()
        last_jump_ts = 0.0
        ad_timeout = max(direct_max_wait, jump_wait + 45)

        while time.time() - start_ts < ad_timeout:
            self.wait_if_captcha(f"{task_label}-广告进行中", use_ocr=True)

            cur_pkg = self.current_package()
            # 防止运行途中手机自动熄屏锁屏导致界面停在 systemui
            if cur_pkg == "com.android.systemui" or self.phone.is_screen_locked(self.serial):
                logger.info("[%s] 检测到手机熄屏/锁屏，自动唤醒并解除无密码锁屏...", self.report.account_name)
                self.phone.wake_screen(self.serial)
                self.phone.launch_app_for_user(
                    self.serial, self.user_id, QIDIAN_PACKAGE, force_restart=False, u2_device=self.d
                )
                time.sleep(1.5)
                continue

            # 处理跳端切回时可能出现的分身选择框
            if self.phone.handle_double_app_resolver(self.d, self.user_id):
                time.sleep(1.5)
                continue

            # 情况 A：已经跳转到第三方 App（京东 / 美团 / 淘宝 / 浏览器等）
            if cur_pkg and cur_pkg != QIDIAN_PACKAGE:
                logger.info(
                    "[%s] 已跳转至外部应用 (%s)，自然浏览停留约 %ds 后切回起点（user=%d）...",
                    self.report.account_name,
                    cur_pkg,
                    jump_wait,
                    self.user_id,
                )
                self._human_browse_wait(jump_wait)
                self.phone.wake_screen(self.serial)
                self.phone.launch_app_for_user(
                    self.serial, self.user_id, QIDIAN_PACKAGE, force_restart=False, u2_device=self.d
                )
                time.sleep(2.5)
                last_jump_ts = time.time()
                continue

            nodes = self.dump_nodes(include_ocr_if_sparse=True)

            # 若已经回到福利中心
            if self._is_in_welfare_center(nodes):
                self.dismiss_common_popups(3)
                return True

            # 广告页如果 XML 节点没提供足够文字，也始终补一次 OCR，确保看清倒计时和奖励文案
            if not any(
                k in n.label
                for n in nodes
                for k in (
                    "恭喜获得奖励",
                    "已获得奖励",
                    "可获得奖励",
                    "点击后",
                    "去看看",
                    "立即领取",
                    "查看详情",
                    "点击了解详情",
                    "了解更多",
                    "跳过",
                    "秒",
                )
            ):
                nodes = nodes + self.dump_ocr_nodes()

            # 情况 B：系统弹出「“起点读书”想要打开“xxx”」授权框
            open_once = (
                self._find_exact(nodes, "仅打开一次")
                or self._find_exact(nodes, "允许")
                or self._find_exact(nodes, "始终允许")
                or self._find_exact(nodes, "打开")
            )
            if open_once and any("想要打开" in n.label or "打开" in n.label for n in nodes):
                logger.info("[%s] 允许一次跳端权限: %s", self.report.account_name, open_once.label)
                self.click_node(open_once, 2.0)
                last_jump_ts = time.time()
                continue

            # 仅在系统安装确认框/权限框里拒绝安装，不误拦广告页本身的「立即下载」浏览按钮
            if any(k in n.label for n in nodes for k in ("是否安装", "安装此应用", "允许安装未知", "继续安装")):
                cancel = self._find_exact(nodes, "取消") or self._find_exact(nodes, "拒绝") or self._find_exact(nodes, "禁止")
                if cancel:
                    self.click_node(cancel, 1.0)
                    continue

            # 情况 C：已经拿到奖励（「恭喜获得奖励」/「恭喜已获得奖励」/「已获得奖励」）-> 关闭广告并确认已退出广告页
            if any(
                k in n.label
                for n in nodes
                for k in ("恭喜获得奖励", "恭喜已获得奖励", "已获得奖励", "奖励已发放", "已完成任务")
            ):
                logger.info("[%s] 广告已获得奖励，点击右上角关闭...", self.report.account_name)
                self._close_ad_until_exit()
                self.dismiss_common_popups(3)
                return True

            # 情况 C2：若出现二次挽留窗（如「现在退出就没有奖励哦」->「点击去浏览」/「继续观看」）
            resume_btn = (
                self._find_exact(nodes, "点击去浏览")
                or self._find_exact(nodes, "去浏览")
                or self._find_exact(nodes, "继续观看")
                or self._find_exact(nodes, "继续浏览")
            )
            if resume_btn:
                logger.info("[%s] 点击挽留弹窗继续按钮: %s", self.report.account_name, resume_btn.label)
                self.click_node(resume_btn, 2.5)
                last_jump_ts = time.time()
                continue

            # 情况 D：跳端型广告，优先匹配下半区（cy >= 0.65h）的真实底部按钮，若超过 10s 未跳转允许再补点
            is_jump_ad = any(
                k in n.label
                for n in nodes
                for k in ("点击后", "看15秒", "浏览15秒", "进入详情页或第三方应用", "跳转详情页")
            )
            if is_jump_ad and (time.time() - last_jump_ts > 10.0):
                cta = None
                cta_names = (
                    "点击去浏览",
                    "去浏览",
                    "去看看",
                    "立即领取",
                    "查看详情",
                    "点击了解详情",
                    "了解更多",
                    "立即查看",
                    "了解详情",
                    "去逛逛",
                    "立即体验",
                    "立即打开",
                    "点击跳转",
                    "立即下载",
                    "立即抢购",
                    "免费领取",
                    "打开看看",
                )
                # 先在底部卡片区域（cy >= 0.65h）查找，避免误点视频画面中部的假贴纸文字
                bottom_nodes = [n for n in nodes if n.cy >= int(self.h * 0.65)]
                for pool in (bottom_nodes, nodes):
                    for btn_txt in cta_names:
                        cta = self._find_exact(pool, btn_txt)
                        if cta:
                            break
                    if cta:
                        break

                # 通用结构兜底：在「进入详情页或第三方应用」正上方找蓝色大按钮
                if cta is None:
                    hint_nodes = self._find_contains(nodes, "进入详情页") or self._find_contains(nodes, "第三方应用")
                    if hint_nodes:
                        hint = hint_nodes[0]
                        logger.info(
                            "[%s] 使用通用结构定位点击「%s」正上方 CTA 按钮...",
                            self.report.account_name,
                            hint.label,
                        )
                        self.d.click(self.w // 2, max(100, hint.cy - int(self.h * 0.05)))
                        time.sleep(2.5)
                        last_jump_ts = time.time()
                    else:
                        time.sleep(2.0)
                        continue
                else:
                    logger.info("[%s] 点击跳端广告按钮: %s", self.report.account_name, cta.label)
                    self.click_node(cta, 2.5)
                    last_jump_ts = time.time()

                # 检查是否跳进了内嵌详情页（包名仍是起点，但已不是带「点击后」的广告主画面）
                cur_after = self.current_package()
                if cur_after == QIDIAN_PACKAGE:
                    nodes_after = self.dump_nodes(include_ocr_if_sparse=True)
                    if (
                        not any("想要打开" in n.label for n in nodes_after)
                        and not any("点击后" in n.label for n in nodes_after)
                        and not self._is_in_welfare_center(nodes_after)
                    ):
                        logger.info(
                            "[%s] 进入内嵌广告详情页，自然浏览停留约 %ds 后返回...",
                            self.report.account_name,
                            jump_wait,
                        )
                        self._human_browse_wait(jump_wait)
                        self.d.press("back")
                        time.sleep(2.0)
                continue

            # 情况 E：直看视频型广告，等倒计时自然结束
            time.sleep(2.0)

        # 超时兜底：尝试关闭广告并返回福利中心（若有挽留窗则点放弃奖励避免卡死）
        logger.warning("[%s] 广告等待超时，尝试关闭返回福利中心...", self.report.account_name)
        self.save_snapshot(f"ad_timeout_{task_label}")
        self._close_ad_page(self.dump_nodes(include_ocr_if_sparse=True))
        time.sleep(1.5)
        nodes_exit = self.dump_nodes(include_ocr_if_sparse=True)
        give_up = self._find_exact(nodes_exit, "放弃奖励") or self._find_exact(nodes_exit, "坚持退出")
        if give_up:
            self.click_node(give_up, 1.5)
        self.dismiss_common_popups(2)
        return False

    def _close_ad_until_exit(self, max_attempts: int = 3) -> None:
        """关闭广告并验证确实退出了广告页，防止单次点击未点透或被挽留弹窗遮挡。"""
        for attempt in range(max_attempts):
            nodes = self.dump_nodes(include_ocr_if_sparse=True)
            if self._is_in_welfare_center(nodes):
                return
            # 若已弹出挽留模态窗，直接点「放弃奖励 / 坚持退出」干净退出
            give_up = (
                self._find_exact(nodes, "放弃奖励")
                or self._find_exact(nodes, "坚持退出")
                or self._find_exact(nodes, "残忍离开")
            )
            if give_up:
                logger.info("[%s] 检测到挽留弹窗，点击「%s」退出广告...", self.report.account_name, give_up.label)
                self.click_node(give_up, 1.5)
            elif attempt == 0:
                self._close_ad_page(nodes)
            else:
                # 补点直接打右上角精确 × 相对坐标（(0.92*w, 0.112*h)）
                logger.info("[%s] 补点右上角关闭广告（第 %d 次）...", self.report.account_name, attempt + 1)
                self.d.click(int(self.w * 0.92), int(self.h * 0.112))
                time.sleep(2.0)

            nodes_after = self.dump_nodes(include_ocr_if_sparse=True)
            # 刚点完 × 可能立刻弹出「放弃奖励」，马上补点掉
            give_up_after = (
                self._find_exact(nodes_after, "放弃奖励")
                or self._find_exact(nodes_after, "坚持退出")
                or self._find_exact(nodes_after, "残忍离开")
            )
            if give_up_after:
                logger.info("[%s] 点关闭后弹出挽留窗，点击「%s」...", self.report.account_name, give_up_after.label)
                self.click_node(give_up_after, 1.5)
                nodes_after = self.dump_nodes(include_ocr_if_sparse=True)

            if self._is_in_welfare_center(nodes_after) or self._find_exact(nodes_after, "知道了"):
                return
            cur_act = str((self.d.app_current() or {}).get("activity") or "")
            if "ADActivity" not in cur_act:
                return

    def _close_ad_page(self, nodes: list[UiNode]) -> None:
        # 1. 优先找右上角明确标记为关闭的控件
        close_candidates: list[UiNode] = []
        for n in nodes:
            if n.cx >= int(self.w * 0.78) and n.cy <= int(self.h * 0.18):
                ident = f"{n.text} {n.desc} {n.res_id}".lower()
                if any(k in ident for k in ("close", "关闭", "跳过", "×", "x")):
                    close_candidates.append(n)
                elif n.clickable and 20 <= n.width <= int(self.w * 0.18) and 20 <= n.height <= int(self.h * 0.10):
                    close_candidates.append(n)

        if close_candidates:
            # 右上角最靠右的按钮（避免点到它左边的静音喇叭）
            close_candidates.sort(key=lambda x: x.cx, reverse=True)
            self.click_node(close_candidates[0], 1.5)
            return

        # 2. 兜底坐标：录屏中右上角 × 位于 (0.915*w, 0.11*h)
        self.d.click(int(self.w * 0.915), int(self.h * 0.11))
        time.sleep(1.5)

    # ------------------------------------------------------------------
    # 执行指定广告任务板块
    # ------------------------------------------------------------------
    def run_ad_section(self, section_keyword: str, counter_attr: str) -> None:
        max_rounds = int(self.cfg.get("ad_settings", {}).get("max_ads_per_section", 12))
        logger.info("[%s] 开始执行板块: %s", self.report.account_name, section_keyword)

        for i in range(1, max_rounds + 1):
            self.wait_if_captcha(f"{section_keyword}-第{i}轮")
            self.dismiss_common_popups(2)

            nodes = self.dump_nodes()
            if not self._is_in_welfare_center(nodes):
                self.open_welfare_center()
                nodes = self.dump_nodes()

            status, btn = self._find_action_button_for_section(nodes, section_keyword)
            if status == "done":
                logger.info("[%s] 板块「%s」已全部完成/领取！", self.report.account_name, section_keyword)
                return

            if status == "missing" or btn is None:
                # 稍微向下滑动一次寻找该板块
                self.d.swipe(self.w // 2, int(self.h * 0.72), self.w // 2, int(self.h * 0.35), 0.3)
                time.sleep(1.2)
                nodes = self.dump_nodes()
                status, btn = self._find_action_button_for_section(nodes, section_keyword)
                if status == "done":
                    logger.info("[%s] 板块「%s」已全部完成/领取！", self.report.account_name, section_keyword)
                    return
                if status == "missing" or btn is None:
                    logger.warning("[%s] 未找到板块「%s」的可执行按钮，跳过。", self.report.account_name, section_keyword)
                    self.save_snapshot(f"missing_{section_keyword}")
                    return

            # 直接领取类按钮直接点完继续检查
            if btn.label in ("领取", "立即领取"):
                logger.info("[%s] 点击「%s」-> %s", self.report.account_name, section_keyword, btn.label)
                self.click_node(btn, 2.0)
                self.dismiss_common_popups(2)
                continue

            logger.info("[%s] 第 %d 轮点击「%s」-> %s", self.report.account_name, i, section_keyword, btn.label)
            self.click_node(btn, 1.5)
            ok = self.handle_single_ad(section_keyword)
            if ok:
                setattr(self.report, counter_attr, getattr(self.report, counter_attr) + 1)
            time.sleep(1.5)

    # ------------------------------------------------------------------
    # 全链路入口
    # ------------------------------------------------------------------
    def run(self) -> AccountRunReport:
        tasks_cfg = self.cfg.get("tasks", {})
        t_start = time.perf_counter()
        try:
            self.launch_qidian()
            self.go_to_me_tab_and_collect(self.report.before, verify_identity=True)

            if tasks_cfg.get("daily_checkin", True):
                self.run_daily_checkin()

            self.open_welfare_center()
            self.collect_welfare_metrics(self.report.before)

            if tasks_cfg.get("incentive_ads", True):
                self.run_ad_section("激励任务", "incentive_ads_done")

            if tasks_cfg.get("three_ads_task", True):
                self.run_ad_section("完成3个广告任务得奖励", "three_ads_done")

            if tasks_cfg.get("one_ad_task", False):
                self.run_ad_section("完成1个广告任务得奖励", "one_ad_done")

            # 采集执行后数据
            self.open_welfare_center()
            self.collect_welfare_metrics(self.report.after)
            self.go_to_me_tab_and_collect(self.report.after, verify_identity=False)
            self.report.success = True
        except Exception as exc:
            logger.exception("[%s] 执行中断: %s", self.report.account_name, exc)
            self.report.error = str(exc)
            self.save_snapshot("error_state")
        finally:
            self.report.elapsed_seconds = time.perf_counter() - t_start
        return self.report
