#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""学习助手 · AstrBot 插件

把培训学习账号提交到「全员培训 · 学习助手」网页版（Docker），并带授权与积分计费：
  · 提交账号（单个 / 批量，每行一个「账号 密码」）
  · 修改指定账号密码
  · 查询学习情况（子菜单：总览 / 只看失败账号；管理员可查全部，普通用户仅自己提交的账号）
  · 查询指定账号学习情况（管理员可查任意账号，普通用户仅自己提交的账号）
  · 查询积分余额
  · 管理员：授权 / 取消授权 / 加分 / 扣分 / 设分 / 用户列表

计费：每提交成功 1 个账号扣 cost_per_account 个积分（默认 1.5，可在 AstrBot WebUI 插件配置里改）；
      重复提交被服务器跳过（已在排队 / 运行 / 休眠中）的不扣分。
核对：提交后立即核对账号密码是否正确，并在聊天窗口提醒核对结果（由 verify_password 配置开关控制）。
"""

from __future__ import annotations

import asyncio
import csv
import inspect
import re
import time

import requests

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

PLUGIN_VERSION = "1.6.9"
KV_KEY = "study_helper_data_v1"
STATUS_PAGE_SIZE = 20

STATUS_TEXT = {
    "pending": "待开始",
    "checking": "校验中",
    "running": "正在进行",
    "done": "已完成",
    "failed": "失败",
    "sleeping": "休眠中",
    "sms_sleep": "需短信登录",
    "stopped": "已停止",
}
# 查询子菜单序号 → 状态筛选（空字符串表示总览）
QUERY_MENU_MODES = {
    "1": "",
    "2": "failed",
    "3": "done",
    "4": "pending",
    "5": "sleeping",
}
QUERY_FILTER_LABELS = {
    "failed": "失败",
    "done": "已完成",
    "pending": "待开始",
    "sleeping": "休眠",
}
QUERY_CMD_MODES = {
    "全部": "", "总览": "",
    "失败": "failed", "失败账号": "failed", "查失败": "failed",
    "已完成": "done", "完成": "done",
    "待开始": "pending", "未开始": "pending", "等待中": "pending",
    "休眠": "sleeping", "休眠中": "sleeping",
}
ACCOUNT_RE = re.compile(r"^[0-9A-Za-z_.@\-]{3,60}$")
ACCOUNT_FORMAT_TIP = (
    "支持空格/Tab、----、|，或「账号1212密码123」「13800001111密码Abc123」；"
    "可带序号、引号、表头，一行多个用 & 连接"
)
SUBMIT_ONE_PROMPT = (
    "📝 发送账号密码（如 13800001111 密码123 或 账号1212密码123），输入 0 取消"
)
BATCH_INPUT_PROMPT = (
    "📋 每行一个账号密码，可多行粘贴（支持空格/Tab、----、|、账号1212密码123 和 Excel 表头），输入 0 取消"
)
CHANGE_PWD_PROMPT = (
    "🔑 发送「账号 新密码」（如 13800001111 新密码456），输入 0 取消"
)


class StudyError(Exception):
    """调用学习助手接口失败（消息直接给用户看）。"""


class StudyClient:
    """学习助手网页版 HTTP 客户端：cookie 会话，遇到 401 自动登录重试一次。"""

    def __init__(self, base: str, username: str, password: str, timeout: float = 20):
        self.base = str(base or "").strip().rstrip("/")
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.timeout = timeout
        self.session = requests.Session()

    @staticmethod
    def _json(resp):
        try:
            return resp.json()
        except Exception:  # noqa: BLE001
            return {}

    def login(self):
        if not self.base:
            raise StudyError("插件还没配置「学习助手服务地址」(study_api_base)")
        if not self.username or not self.password:
            raise StudyError("插件还没配置学习助手的管理账号/密码（study_admin_user / study_admin_password）")
        try:
            resp = self.session.post(
                self.base + "/api/login",
                json={"username": self.username, "password": self.password},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise StudyError(f"连接学习助手失败：{exc}") from exc
        data = self._json(resp)
        if resp.status_code != 200 or not data.get("ok"):
            msg = data.get("message") or f"HTTP {resp.status_code}"
            if data.get("need_setup"):
                msg = "学习助手还没设置管理员账号，请先打开网页完成首次设置"
            raise StudyError(f"登录学习助手失败：{msg}")

    def _request(self, method: str, path: str, *, json_body=None, retry_login: bool = True,
                 timeout: float | None = None):
        if not self.base:
            raise StudyError("插件还没配置「学习助手服务地址」(study_api_base)")
        tmo = timeout if timeout else self.timeout
        try:
            resp = self.session.request(method, self.base + path, json=json_body,
                                        timeout=tmo)
        except requests.Timeout as exc:
            raise StudyError("请求学习助手超时了，账号可能还在核对/提交，请稍后发送「学习查询」确认") from exc
        except requests.RequestException as exc:
            raise StudyError(f"连接学习助手失败：{exc}") from exc
        if resp.status_code == 401 and retry_login:
            data = self._json(resp)
            if data.get("need_setup"):
                raise StudyError("学习助手还没设置管理员账号，请先打开网页完成首次设置")
            self.login()
            return self._request(method, path, json_body=json_body, retry_login=False,
                                 timeout=timeout)
        return resp

    def state(self) -> dict:
        resp = self._request("GET", "/api/state")
        data = self._json(resp)
        if resp.status_code != 200:
            raise StudyError(data.get("message") or f"查询失败（HTTP {resp.status_code}）")
        return data

    def add_accounts(self, text: str, verify: bool = False,
                     timeout: float | None = None) -> dict:
        body = {"text": text}
        if verify:
            body["verify"] = True
            body["probe_learning"] = True
        resp = self._request("POST", "/api/accounts/text", json_body=body, timeout=timeout)
        data = self._json(resp)
        if resp.status_code != 200 or not data.get("ok"):
            raise StudyError(data.get("message") or f"提交失败（HTTP {resp.status_code}）")
        return data

    def change_password(self, username: str, password: str) -> dict:
        resp = self._request("POST", "/api/accounts/password",
                             json_body={"username": username, "password": password})
        data = self._json(resp)
        if resp.status_code != 200 or not data.get("ok"):
            raise StudyError(data.get("message") or f"修改密码失败（HTTP {resp.status_code}）")
        return data


def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


USER_HEADER_KEYS = {"账号", "帐号", "用户名", "登录名", "登录账号", "用户账号",
                    "手机号", "手机号码", "手机", "电话", "学号", "工号",
                    "username", "account", "user", "login", "phone", "mobile", "uid"}
PWD_HEADER_KEYS = {"登录密码", "初始密码", "密码", "口令", "password", "passwd", "pwd", "pass"}
_NUMBER_PREFIX_RE = re.compile(
    r"^\s*(?:\(\d{1,3}\)|（\d{1,3}）|\[\d{1,3}\]|【\d{1,3}】|\d{1,3}\s*[\.、\)）]|[①-⑳]|[-*•·–—]\s+)\s*")
# 账号和密码中间用「密码」两字分隔：13800001111密码Abc123 / 13800001111 密码 Abc123
# 也支持带「账号」前缀的 账号1212密码123 / 账号 1212 密码 123
# 注意：13800001111 密码123 仍按「账号 + 密码(密码123)」处理，不拆分
_PWD_MARK_RE = re.compile(
    r"^(?:账号|帐号)[ \u3000]*(?P<pre_user>[0-9A-Za-z_.@\-]{3,60})[ \u3000]*密码[ \u3000]*(?P<pre_pwd>.+)$")
_PWD_MARK_PLAIN_RE = re.compile(
    r"^(?P<user>[0-9A-Za-z_.@\-]{3,60})(?:"
    r"密码[ \u3000]*(?P<pwd1>.+)"
    r"|[ \u3000]+密码[ \u3000]+(?P<pwd2>.+)"
    r")$")
_WRAPPERS = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"),
             ("(", ")"), ("（", "）"), ("[", "]"), ("【", "】"), ("<", ">"), ("《", "》"))


def _clean_cell(value) -> str:
    text = str(value or "").replace("\ufeff", "").strip()
    changed = True
    while changed and len(text) >= 2:
        changed = False
        for left, right in _WRAPPERS:
            if text.startswith(left) and text.endswith(right):
                inner = text[len(left):-len(right)].strip()
                if inner:
                    text = inner
                    changed = True
                    break
    return text.strip()


def _norm_header(cell: str) -> str:
    text = _clean_cell(cell).lower()
    text = re.sub(r"[\s\u3000]+", "", text)
    text = re.sub(r"[\(（\[【][^\)）\]】]*[\)）\]】]", "", text)
    return text.strip(":：*=：")

def _header_kind(cell: str) -> str | None:
    low = _norm_header(cell)
    if low in PWD_HEADER_KEYS:
        return "pwd"
    if low in USER_HEADER_KEYS:
        return "user"
    return None

def _find_header(cells: list[str]):
    user_idx = pwd_idx = None
    for i, cell in enumerate(cells):
        kind = _header_kind(cell)
        if kind == "pwd" and pwd_idx is None:
            pwd_idx = i
        elif kind == "user" and user_idx is None:
            user_idx = i
    if user_idx is not None and pwd_idx is not None and user_idx != pwd_idx:
        # 同一行里账号列和密码列之间夹着具体内容（如「账号 138... 密码 123」）时不是表头
        lo, hi = sorted((user_idx, pwd_idx))
        for j, cell in enumerate(cells):
            if _header_kind(cell) is not None:
                continue
            if lo < j < hi:
                return None
            cleaned = _clean_cell(cell)
            if _valid_account(cleaned) and any(ch.isdigit() for ch in cleaned):
                return None
        return user_idx, pwd_idx
    return None


def _detect_table_delim(line: str) -> str:
    for delim in ("\t", "|", "｜"):
        if delim in line:
            return delim
    return "space"


def _split_table_cells(line: str, delim: str | None = None) -> list[str]:
    if delim == "space":
        return [c.strip() for c in line.split()]
    candidates = [delim] if delim else []
    if not delim:
        candidates = [d for d in ("\t", "|", "｜") if d in line]
    for d in candidates:
        try:
            row = next(csv.reader([line], delimiter=d))
            return [str(c).strip() for c in row]
        except Exception:  # noqa: BLE001
            continue
    return [c.strip() for c in line.split()]


def _is_ordinal(value: str) -> bool:
    text = _clean_cell(value)
    return text.isdigit() and 1 <= int(text) <= 99999 and len(text) <= 5


def _valid_account(user: str) -> bool:
    return bool(ACCOUNT_RE.fullmatch(str(user or "")))


def _match_pwd_marker(text: str):
    """解析「账号密码Abc123」「账号 密码 Abc123」「账号1212密码123」形式。"""
    raw = str(text or "").strip()
    m = _PWD_MARK_RE.fullmatch(raw)
    if m:
        user = _clean_cell(m.group("pre_user"))
        pwd = _clean_cell(m.group("pre_pwd") or "")
    else:
        m = _PWD_MARK_PLAIN_RE.fullmatch(raw)
        if not m:
            return None
        user = _clean_cell(m.group("user"))
        pwd = _clean_cell(m.group("pwd1") or m.group("pwd2") or "")
    if _valid_account(user) and pwd:
        return user, pwd
    return None


def _parse_single_pair(raw_line: str, header_map=None, table_delim=None):
    """解析单独一行（或一行里的一个分段），返回 (账号, 密码) 或 None。"""
    line = str(raw_line or "").replace("\ufeff", "").strip()
    if not line:
        return None
    # 去掉开头的序号 / 项目符号：1. / 1、 / 1) / (1) / ① / -
    stripped = _NUMBER_PREFIX_RE.sub("", line, count=1).strip()
    if stripped:
        line = stripped

    # 1) 带表头的表格粘贴：按表头列位置取账号、密码
    if header_map is not None:
        user_idx, pwd_idx = header_map
        cells = _split_table_cells(line, table_delim)
        if table_delim == "space" and user_idx == 0 and pwd_idx == 1:
            parts = line.split(None, 1)
            if len(parts) == 2:
                cells = [parts[0], parts[1]]
        if max(user_idx, pwd_idx) < len(cells):
            user = _clean_cell(cells[user_idx])
            pwd = _clean_cell(cells[pwd_idx])
            if _valid_account(user) and pwd:
                return user, pwd
        # 表格分隔失败时继续按普通格式尝试
        if len(cells) > 2 and _is_ordinal(cells[0]):
            user = _clean_cell(cells[1])
            pwd = _clean_cell(cells[2])
            if _valid_account(user) and pwd:
                return user, pwd

    # 2) 明确分隔符：只支持 ---- 和 |（避免 # : , ; = 等出现在密码里时误判）
    for sep in ("----", "|", "｜"):
        if sep not in line:
            continue
        parts = line.split(sep)
        if len(parts) >= 3 and _is_ordinal(parts[0]):
            user, pwd = _clean_cell(parts[1]), _clean_cell(parts[2])
            if _valid_account(user) and pwd:
                return user, pwd
        left, right = line.split(sep, 1)
        user, pwd = _clean_cell(left), _clean_cell(right)
        if _valid_account(user) and pwd:
            return user, pwd

    # 3) 制表符分隔（Excel 两列 / 带表头粘贴）
    if "\t" in line:
        try:
            cells = [str(c).strip() for c in next(csv.reader([line], delimiter="\t"))]
        except Exception:  # noqa: BLE001
            cells = [c.strip() for c in line.split("\t")]
        if len(cells) >= 3 and _is_ordinal(cells[0]):
            user, pwd = _clean_cell(cells[1]), _clean_cell(cells[2])
            if _valid_account(user) and pwd:
                return user, pwd
        if len(cells) >= 2:
            user, pwd = _clean_cell(cells[0]), _clean_cell(cells[1])
            if _valid_account(user) and pwd:
                return user, pwd

    # 4) 账号和密码中间用「密码」两字分隔：13800001111密码Abc123 / 13800001111 密码 Abc123
    #    支持前面带序号或姓名：1 13800001111密码Abc123 / 张三 13800001111 密码 Abc123
    marked = _match_pwd_marker(line)
    if marked:
        return marked
    head_ws = line.split(None, 1)
    if len(head_ws) == 2:
        head = _clean_cell(head_ws[0])
        if _is_ordinal(head) or (not _valid_account(head)
                                 and re.search(r"[\u4e00-\u9fff]", head)):
            marked = _match_pwd_marker(head_ws[1])
            if marked:
                return marked

    # 5) 空白分隔：账号 密码（密码可含空格及 # : , ; = 等任意字符）
    parts = line.split(None, 2)
    if len(parts) == 3 and _is_ordinal(parts[0]) and _valid_account(_clean_cell(parts[1])):
        return _clean_cell(parts[1]), _clean_cell(parts[2])
    if len(parts) == 3 and not _valid_account(_clean_cell(parts[0])) and _valid_account(_clean_cell(parts[1])):
        # 粘贴了「姓名 账号 密码」或带中文前缀的列
        if re.search(r"[\u4e00-\u9fff]", parts[0]):
            return _clean_cell(parts[1]), _clean_cell(parts[2])
    ws = line.split(None, 1)
    if len(ws) == 2:
        user, pwd = _clean_cell(ws[0]), _clean_cell(ws[1])
        if _valid_account(user) and pwd:
            return user, pwd
    return None


def parse_account_lines(text: str):
    """自动识别常见账号密码格式。返回 (pairs, invalid_lines)；重复账号只保留第一条。

    支持：账号 密码（空格/Tab/全角空格）、账号----密码、账号|密码、
          账号密码Abc123 / 账号1212密码123 / 账号 1212 密码 123（「密码」两字作分隔）；
          带序号/项目符号、带引号或括号；一行多个用 & 分隔；
          带表头的 Excel 粘贴（Tab 或空格分隔，按表头定位账号/密码列，可含序号等多余列）。
    # # : ： , ， ; ； = 等字符不作为分隔符，避免密码里包含这些字符时误判。
    """
    lines = str(text or "").replace("\ufeff", "").splitlines()
    header_map = None
    table_delim = None
    header_line_index = None
    checked = 0
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        checked += 1
        delim = _detect_table_delim(line)
        cells = _split_table_cells(line, delim)
        found = _find_header(cells)
        if found:
            header_map = found
            table_delim = delim
            header_line_index = idx
            break
        if checked >= 5:
            break

    pairs: list[tuple[str, str]] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for idx, raw in enumerate(lines):
        if idx == header_line_index:
            continue
        line = raw.replace("\ufeff", "").strip()
        if not line:
            continue
        parsed_items = None
        if "&" in line or "＆" in line:
            chunks = [c.strip() for c in re.split(r"[&＆]", line) if c.strip()]
            if len(chunks) > 1:
                got = []
                ok = True
                for chunk in chunks:
                    item = _parse_single_pair(chunk, header_map, table_delim)
                    if not item:
                        ok = False
                        break
                    got.append(item)
                if ok and got:
                    parsed_items = got
        if not parsed_items:
            item = _parse_single_pair(line, header_map, table_delim)
            if item:
                parsed_items = [item]
        if not parsed_items:
            invalid.append(raw.strip())
            continue
        for user, pwd in parsed_items:
            if user in seen:
                continue
            seen.add(user)
            pairs.append((user, pwd))
    return pairs, invalid


class StudyHelperPlugin(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        self.config = config or {}
        self.states: dict[str, dict] = {}
        self._timeout_tasks: dict[str, asyncio.Task] = {}
        self._umo_map: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._submit_locks: dict[str, asyncio.Lock] = {}
        self._cache: dict | None = None
        self._qq_re = re.compile(r"^\d{4,20}$")

    # ------------------------------------------------------------------ 配置
    def _cfg(self, key: str, default=None):
        try:
            value = self.config.get(key, default)
        except AttributeError:
            return default
        if value is None or value == "":
            return default
        return value

    @property
    def api_base(self) -> str:
        return str(self._cfg("study_api_base", "http://127.0.0.1:8000")).strip().rstrip("/")

    @property
    def admin_qq(self) -> set[str]:
        raw = self._cfg("admin_qq", [])
        if isinstance(raw, str):
            raw = re.split(r"[,，\s]+", raw)
        return {str(x).strip() for x in (raw or []) if str(x).strip()}

    @property
    def cost_per_account(self) -> float:
        try:
            return max(0.0, float(self._cfg("cost_per_account", 1.5)))
        except (TypeError, ValueError):
            return 1.5

    @property
    def verify_password(self) -> bool:
        raw = self._cfg("verify_password", True)
        if isinstance(raw, str):
            return raw.strip().lower() not in ("", "0", "false", "no", "off")
        return bool(raw)

    @property
    def menu_timeout(self) -> int:
        try:
            return max(30, int(float(self._cfg("menu_timeout", 300))))
        except (TypeError, ValueError):
            return 300

    @property
    def request_timeout(self) -> float:
        try:
            return max(3.0, float(self._cfg("request_timeout", 20)))
        except (TypeError, ValueError):
            return 20.0

    def _client(self) -> StudyClient:
        return StudyClient(
            self.api_base,
            self._cfg("study_admin_user", "admin"),
            self._cfg("study_admin_password", ""),
            timeout=self.request_timeout,
        )

    def _is_admin(self, uid: str) -> bool:
        return str(uid) in self.admin_qq

    # -------------------------------------------------------------- 数据（KV）
    def _default_user(self) -> dict:
        return {
            "credits": _to_float(self._cfg("default_credits", 0)),
            "authorized": bool(self._cfg("default_authorized", False)),
            "created_at": int(time.time()),
            "submitted": 0,
            "spent": 0.0,
            "accounts": [],
        }

    async def _load_all(self) -> dict:
        if self._cache is None:
            try:
                data = await self.get_kv_data(KV_KEY, {})
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[study_helper] 读取插件数据失败: {exc}")
                data = {}
            if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
                data = {"users": {}}
            self._cache = data
        return self._cache

    async def _save_all(self):
        try:
            await self.put_kv_data(KV_KEY, self._cache or {"users": {}})
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[study_helper] 保存插件数据失败: {exc}")

    async def _user(self, uid: str) -> dict:
        data = await self._load_all()
        uid = str(uid)
        user = data["users"].get(uid)
        if not isinstance(user, dict):
            user = self._default_user()
            data["users"][uid] = user
            await self._save_all()
        else:
            user.setdefault("credits", 0.0)
            user.setdefault("authorized", False)
            user.setdefault("submitted", 0)
            user.setdefault("spent", 0.0)
            user.setdefault("accounts", [])
        if not isinstance(user.get("accounts"), list):
            user["accounts"] = []
        cleaned = []
        for name in user.get("accounts") or []:
            name = str(name or "").strip()
            if name and name not in cleaned:
                cleaned.append(name)
        user["accounts"] = cleaned
        return user

    def _user_accounts(self, user: dict) -> list[str]:
        """用户自己提交过的账号列表（普通用户只能查看 / 修改这些账号）。"""
        accs = user.get("accounts")
        if not isinstance(accs, list):
            accs = []
            user["accounts"] = accs
        return [str(x).strip() for x in accs if str(x).strip()]

    # ---------------------------------------------------------------- 积分
    @staticmethod
    def _credits(user: dict) -> float:
        return _to_float(user.get("credits"), 0.0)

    @staticmethod
    def _fmt(value) -> str:
        v = _to_float(value)
        return "无限" if v == -1 else f"{v:.2f}"

    @staticmethod
    def _num_emoji(index: int) -> str:
        emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]
        return emojis[index - 1] if 1 <= index <= len(emojis) else f"{index}."

    @classmethod
    def _amount_text(cls, value) -> str:
        v = _to_float(value)
        return "无限" if v == -1 else f"{v:.2f} 分"

    def _enough(self, user: dict, cost: float) -> bool:
        balance = self._credits(user)
        return balance == -1 or balance + 1e-9 >= cost

    def _charge(self, user: dict, cost: float) -> float:
        balance = self._credits(user)
        if balance == -1 or cost <= 0:
            return balance
        balance = round(max(0.0, balance - cost), 2)
        user["credits"] = balance
        user["spent"] = round(_to_float(user.get("spent")) + cost, 2)
        return balance

    def _allowed(self, uid: str, user: dict) -> bool:
        return self._is_admin(uid) or bool(user.get("authorized"))

    @staticmethod
    def _deny_msg(uid: str) -> str:
        return (f"⛔ 你还没有使用授权。\n"
                f"请联系管理员发送「学习管理」打开管理面板，选择 2️⃣ 授权用户。")

    # ---------------------------------------------------------------- 状态
    def _remember_event(self, event: AstrMessageEvent) -> str:
        """记录用户 ID 与会话来源（用于超时后主动发消息提醒）。"""
        uid = str(event.get_sender_id())
        umo = getattr(event, "unified_msg_origin", "") or ""
        if umo:
            self._umo_map[uid] = umo
            st = self.states.get(uid)
            if st:
                st["umo"] = umo
        return uid

    def _cancel_timeout(self, uid: str):
        task = self._timeout_tasks.pop(uid, None)
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()

    def _clear_state(self, uid: str):
        self.states.pop(uid, None)
        self._cancel_timeout(uid)

    def _timeout_desc(self) -> str:
        sec = float(self.menu_timeout)
        if sec >= 60 and abs(sec - round(sec / 60) * 60) < 0.01:
            return f"{int(round(sec / 60))} 分钟"
        if sec >= 60:
            return f"{sec / 60:.1f} 分钟"
        return f"{int(round(sec))} 秒"

    def _timeout_notice_text(self, menu: str = "") -> str:
        cmd = "学习管理" if menu == "admin" else "学习"
        return f"⏰ 操作超时（{self._timeout_desc()}），已自动退出。发送「{cmd}」重新打开。"

    async def _send_timeout_notice(self, umo: str, menu: str = ""):
        if not umo:
            return
        try:
            result = self.context.send_message(umo, MessageChain().message(self._timeout_notice_text(menu)))
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"发送学习助手超时提醒失败: {exc}")

    def _schedule_timeout(self, uid: str, st: dict):
        self._cancel_timeout(uid)
        try:
            delay = float(self.menu_timeout)
        except (TypeError, ValueError):
            delay = 300.0
        if delay <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timeout_tasks[uid] = loop.create_task(self._timeout_after_delay(uid, st, delay))

    async def _timeout_after_delay(self, uid: str, st: dict, delay: float):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self.states.get(uid) is not st:
            return
        active = bool(st.get("menu") or st.get("step"))
        umo = st.get("umo") or self._umo_map.get(uid) or ""
        self.states.pop(uid, None)
        task = self._timeout_tasks.get(uid)
        if task is asyncio.current_task():
            self._timeout_tasks.pop(uid, None)
        if active and umo:
            await self._send_timeout_notice(umo, st.get("menu") or "")

    def _get_state(self, uid: str, event: AstrMessageEvent | None = None) -> dict | None:
        if event is not None:
            self._remember_event(event)
        st = self.states.get(uid)
        if not st:
            return None
        if time.time() - st.get("ts", 0) > self.menu_timeout:
            active = bool(st.get("menu") or st.get("step"))
            umo = st.get("umo") or self._umo_map.get(uid) or ""
            menu = st.get("menu") or ""
            self._clear_state(uid)
            if active and umo:
                try:
                    asyncio.get_running_loop().create_task(self._send_timeout_notice(umo, menu))
                except RuntimeError:
                    pass
            return None
        return st

    def _touch_state(self, uid: str, st: dict | None = None):
        st = st or self.states.get(uid)
        if not st:
            return
        st["ts"] = time.time()
        umo = self._umo_map.get(uid)
        if umo:
            st["umo"] = umo
        self._schedule_timeout(uid, st)

    def _set_state(self, uid: str, menu: str | None = None, step: str | None = None,
                   data: dict | None = None):
        old = self.states.get(uid) or {}
        st = {"menu": menu, "step": step, "ts": time.time(), "data": data or {},
              "umo": self._umo_map.get(uid) or old.get("umo") or ""}
        self.states[uid] = st
        self._schedule_timeout(uid, st)

    # ---------------------------------------------------------------- 文案
    def _menu_text(self, user: dict, uid: str = "") -> str:
        is_admin = self._is_admin(uid) if uid else False
        return "\n".join([
            "📚 学习助手 · 主菜单",
            f"💰 积分余额：{self._fmt(self._credits(user))} 分（每账号 {self.cost_per_account:.2f} 分）",
            "",
            "1️⃣ 提交账号",
            "2️⃣ 批量提交",
            "3️⃣ 修改指定账号密码",
            "4️⃣ 查询学习情况" + ("（全部账号）" if is_admin else "（我的账号）"),
            "5️⃣ 查询指定账号学习情况",
            "6️⃣ 查询积分余额",
            "0️⃣ 退出",
        ])

    def _query_menu_text(self, uid: str = "") -> str:
        is_admin = self._is_admin(uid) if uid else False
        scope = "全部账号" if is_admin else "我的账号"
        return "\n".join([
            "📊 查询学习情况",
            f"1️⃣ 学习情况总览（{scope}）",
            "2️⃣ 只看失败账号",
            "3️⃣ 只看已完成",
            "4️⃣ 只看待开始",
            "5️⃣ 只看休眠",
            "6️⃣ 查询指定账号",
            "0️⃣ 返回主菜单",
        ])

    def _credits_text(self, user: dict) -> str:
        balance = self._credits(user)
        return "\n".join([
            "💰 积分余额：" + ("无限" if balance == -1 else f"{balance:.2f} 分"),
            "授权状态：" + ("已授权 ✅" if user.get("authorized") else "未授权 ⛔"),
            f"计费标准：每提交 1 个账号扣 {self.cost_per_account:.2f} 分（重复跳过不扣）",
            f"累计提交：{int(user.get('submitted') or 0)} 个，"
            f"累计消耗 {_to_float(user.get('spent')):.2f} 分",
        ])

    # ------------------------------------------------------------ 业务操作
    async def _format_account_detail(self, uid: str, account: str,
                                     user: dict | None = None) -> str:
        uid = str(uid)
        if user is None:
            user = await self._user(uid)
        account = str(account or "").strip()
        if not account:
            return "❌ 请提供要查询的账号"
        is_admin = self._is_admin(uid)
        owned = set(self._user_accounts(user))
        if not is_admin and account not in owned:
            return f"❌ 无权查看账号 {account}：普通用户只能查询自己提交的账号"
        try:
            data = await asyncio.to_thread(self._client().state)
        except StudyError as exc:
            return f"❌ {exc}"
        accounts = data.get("accounts") or []
        if not is_admin:
            accounts = [a for a in accounts
                        if str(a.get("username") or "").strip() in owned]
        acc = next((a for a in accounts if str(a.get("username")) == account), None)
        if not acc:
            return f"❌ 学习助手里没有账号 {account}（可能还没提交成功）"
        lines = [
            f"📖 学习情况 · {acc.get('username')}",
            f"状态：{STATUS_TEXT.get(acc.get('status'), acc.get('status'))}",
        ]
        if acc.get("verdict"):
            lines.append(f"结论：{acc.get('verdict')}")
        if acc.get("progress"):
            lines.append(f"进度：{acc.get('progress')}")
        if acc.get("detail"):
            lines.append(f"说明：{acc.get('detail')}")
        if acc.get("jx_check"):
            lines.append(f"江西：{acc.get('jx_check')}")
        if acc.get("nat_check"):
            lines.append(f"国家：{acc.get('nat_check')}")
        if acc.get("projectId"):
            lines.append(f"培训项目：{acc.get('projectId')}")
        if acc.get("updated_at"):
            lines.append(f"更新时间：{acc.get('updated_at')}")
        return "\n".join(lines)

    async def _format_overview(self, uid: str, user: dict, page: int = 1,
                               mode: str = ""):
        """分页的总览或按状态筛选。返回 (文案, 当前页, 总页数)；普通用户只统计/显示自己提交的账号。"""
        uid = str(uid)
        mode = str(mode or "").strip().lower()
        if mode and mode not in QUERY_FILTER_LABELS:
            mode = ""
        is_admin = self._is_admin(uid)
        owned = set(self._user_accounts(user))
        try:
            data = await asyncio.to_thread(self._client().state)
        except StudyError as exc:
            return f"❌ {exc}", 1, 1
        accounts = data.get("accounts") or []
        if not is_admin:
            accounts = [a for a in accounts
                        if str(a.get("username") or "").strip() in owned]
        if mode:
            accounts = [a for a in accounts if a.get("status") == mode]
            label = QUERY_FILTER_LABELS[mode]
            if mode == "failed":
                title = "📊 失败账号列表（管理员）" if is_admin else "📊 我的失败账号列表"
            else:
                title = (f"📊 {label}账号列表（管理员）" if is_admin
                         else f"📊 我的{label}账号列表")
            lines = [title, f"共 {len(accounts)} 个{label}账号"]
        else:
            if is_admin:
                st = data.get("stats") or {}
                title = "📊 全部账号学习情况总览（管理员）"
            else:
                st = {
                    "total": len(accounts),
                    "done": sum(1 for a in accounts if a.get("status") == "done"),
                    "running": sum(1 for a in accounts if a.get("status") == "running"),
                    "pending": sum(1 for a in accounts if a.get("status") == "pending"),
                    "checking": sum(1 for a in accounts if a.get("status") == "checking"),
                    "sleeping": sum(1 for a in accounts if a.get("status") == "sleeping"),
                    "sms_sleep": sum(1 for a in accounts if a.get("status") == "sms_sleep"),
                    "stopped": sum(1 for a in accounts if a.get("status") == "stopped"),
                    "failed": sum(1 for a in accounts if a.get("status") == "failed"),
                }
                title = "📊 我的学习情况总览（仅显示你提交的账号）"
            lines = [
                title,
                f"共 {st.get('total', 0)} 个账号：已完成 {st.get('done', 0)} · 进行中 {st.get('running', 0)}"
                f" · 待开始 {st.get('pending', 0)} · 校验中 {st.get('checking', 0)}"
                f" · 休眠 {st.get('sleeping', 0)}"
                + (f" · 需短信登录 {st.get('sms_sleep', 0)}" if st.get("sms_sleep") else "")
                + f" · 已停止 {st.get('stopped', 0)} · 失败 {st.get('failed', 0)}",
            ]
        if not accounts:
            if mode:
                label = QUERY_FILTER_LABELS[mode]
                if mode == "failed":
                    lines.append("（暂无失败账号）" if is_admin else "（你没有失败的账号）")
                else:
                    lines.append(f"（暂无{label}账号）" if is_admin else f"（你没有{label}账号）")
            else:
                lines.append("（还没有账号）" if is_admin else "（你还没有提交过账号）")
            return "\n".join(lines), 1, 1
        total_accounts = len(accounts)
        total_pages = max(1, (total_accounts + STATUS_PAGE_SIZE - 1) // STATUS_PAGE_SIZE)
        try:
            page = int(page)
        except (TypeError, ValueError):
            page = 1
        page = max(1, min(page, total_pages))
        start = (page - 1) * STATUS_PAGE_SIZE
        end = start + STATUS_PAGE_SIZE
        lines.append("")
        for i, acc in enumerate(accounts[start:end], start + 1):
            stat = STATUS_TEXT.get(acc.get("status"), acc.get("status"))
            if mode == "failed":
                prog = str(acc.get("verdict") or acc.get("progress") or acc.get("detail") or "")
            else:
                prog = str(acc.get("progress") or "")
            if len(prog) > 26:
                prog = prog[:26] + "…"
            lines.append(f"{i}. {acc.get('username')} · {stat}" + (f" · {prog}" if prog else ""))
        lines.append("")
        if total_pages > 1:
            lines.append(f"— 第 {page}/{total_pages} 页（每页 {STATUS_PAGE_SIZE} 个，共 {total_accounts} 个）—")
            if page >= total_pages:
                lines.append("已经是最后一页；回复「上一页」返回，发送 0 返回主菜单")
            elif page <= 1:
                lines.append("回复「下一页」查看后面的账号，发送 0 返回主菜单")
            else:
                lines.append("回复「下一页」/「上一页」翻页，发送 0 返回主菜单")
            lines.append("也可以直接发送要查询的账号查看详情")
        else:
            lines.append("查单个账号：发送「学习查询 账号」，或「学习」→ 5️⃣")
        return "\n".join(lines), page, total_pages

    async def _format_status(self, uid: str, account: str | None = None,
                             user: dict | None = None, page: int = 1) -> str:
        uid = str(uid)
        if user is None:
            user = await self._user(uid)
        if account:
            return await self._format_account_detail(uid, account, user)
        text, _page, _total = await self._format_overview(uid, user, page)
        return text

    def _credit_check(self, user: dict, count: int) -> str:
        rate = self.cost_per_account
        need = round(rate * count, 2)
        if self._enough(user, need):
            return ""
        balance = self._credits(user)
        can = 0 if balance <= 0 or rate <= 0 else int((balance + 1e-9) // rate)
        return (f"❌ 积分不足：提交 {count} 个账号需要 {need:.2f} 分，当前余额 "
                f"{self._fmt(balance)} 分，最多还能提交 {can} 个。")

    @staticmethod
    def _format_verifications(results: list[dict]) -> str:
        def line_of(r: dict) -> str:
            username = str(r.get("username") or "")
            state = str(r.get("state") or "")
            ok = r.get("ok")
            msg = str(r.get("message") or "").strip()
            if not msg:
                msg = "密码正确" if ok is True else ("密码错误" if ok is False else "未能确认")
            if state == "skipped":
                return f"⏭️ {username}：{msg}"
            if ok is True and state == "reset":
                return f"⚠️ {username}：{msg}"
            if ok is True:
                return f"✅ {username}：{msg}"
            if ok is False:
                return f"❌ {username}：{msg}"
            return f"⚠️ {username}：{msg}"

        lines = ["🔍 账号密码核对结果："]
        items = [r for r in (results or []) if isinstance(r, dict)]
        skipped = [r for r in items if r.get("state") == "skipped"]
        checked = [r for r in items if r.get("state") != "skipped"]
        if len(checked) <= 1:
            for r in checked:
                lines.append(line_of(r))
        else:
            ok_items = [r for r in checked
                        if r.get("ok") is True and r.get("state") != "reset"]
            others = [r for r in checked
                      if not (r.get("ok") is True and r.get("state") != "reset")]
            if ok_items:
                names = "、".join(str(r.get("username")) for r in ok_items[:10])
                more = f" 等 {len(ok_items)} 个" if len(ok_items) > 10 else ""
                lines.append(f"✅ 密码正确：{names}{more}")
            for r in others:
                lines.append(line_of(r))
        if skipped:
            lines.append(f"⏭️ 已在学习列表中跳过：{len(skipped)} 个（不扣积分）")
        learn_items = [r for r in checked if r.get("ok") is True and r.get("learn_state")]
        if learn_items:
            learn_labels = {
                "realname": "未实名认证", "not_approved": "学校未审核",
                "wrong_identity": "账号身份不对", "started": "已开始学习",
                "not_started": "尚未开始学习", "no_project": "未找到培训项目",
                "no_session": "学习公社未建立会话", "unknown": "状态未确认",
                "need_password": "需修改密码",
            }
            learn_icons = {"started": "✅", "not_started": "⏳", "unknown": "ℹ️"}
            lines.append("📚 学习状态：")
            if len(learn_items) <= 5:
                for r in learn_items:
                    st = str(r.get("learn_state") or "unknown")
                    icon = learn_icons.get(st, "⚠️")
                    text = str(r.get("learn_text") or learn_labels.get(st, "学习状态未确认"))
                    lines.append(f"{icon} {r.get('username')}：{text}")
            else:
                groups: dict[str, list[dict]] = {}
                for r in learn_items:
                    groups.setdefault(str(r.get("learn_state") or "unknown"), []).append(r)
                for st, arr in groups.items():
                    icon = learn_icons.get(st, "⚠️")
                    label = learn_labels.get(st, "学习状态未确认")
                    names = "、".join(str(x.get("username")) for x in arr[:3])
                    more = f" 等 {len(arr)} 个" if len(arr) > 3 else ""
                    lines.append(f"{icon} {label}：{names}{more}")
            if any(r.get("learn_state") == "realname" for r in learn_items):
                lines.append("❗ 未实名认证账号请到江西智慧教育平台「个人中心」完成实名认证后再重试")
        if any(r.get("ok") is False and r.get("state") != "sms_login" for r in checked):
            lines.append("❗ 密码不正确的账号请核对后发送「学习改密 账号 新密码」修改")
        if any(r.get("state") == "sms_login" for r in checked):
            lines.append("❗ 连续失败 3 次的账号已安排次日 00:00 自动重试，也可先用短信验证码登录")
        return "\n".join(lines)

    async def _do_submit(self, uid: str, pairs: list[tuple[str, str]]) -> str:
        """提交账号、扣积分并核对账号密码（同一用户串行，不阻塞其他用户）。"""
        uid = str(uid)
        rate = self.cost_per_account
        count = len(pairs)
        estimate = round(rate * count, 2)
        lock = self._submit_locks.get(uid)
        if lock is None:
            lock = asyncio.Lock()
            self._submit_locks[uid] = lock
        async with lock:
            async with self._lock:
                user = await self._user(uid)
                if not self._enough(user, estimate):
                    balance = self._credits(user)
                    can = 0 if balance <= 0 or rate <= 0 else int((balance + 1e-9) // rate)
                    return (f"❌ 积分不足：提交 {count} 个账号需要 {estimate:.2f} 分，"
                            f"当前余额 {self._fmt(balance)} 分，最多还能提交 {can} 个。")
            text = "\n".join(f"{u} {p}" for u, p in pairs)
            verify = self.verify_password
            wait = None
            if verify:
                waves = max(1, (count + 2) // 3)
                wait = min(900.0, max(120.0, 60.0 * waves + 30.0))
            try:
                res = await asyncio.to_thread(self._client().add_accounts,
                                              text, verify, wait)
            except StudyError as exc:
                return f"❌ {exc}"
            added = int(res.get("added") or 0)
            requeued = int(res.get("requeued") or 0)
            skipped = int(res.get("skipped") or 0)
            billable = added + requeued
            cost = round(rate * billable, 2)
            async with self._lock:
                user = await self._user(uid)
                balance = self._charge(user, cost)
                user["submitted"] = int(user.get("submitted") or 0) + billable
                owned = self._user_accounts(user)
                for uname, _pwd in pairs:
                    uname = str(uname).strip()
                    if uname and uname not in owned:
                        owned.append(uname)
                user["accounts"] = owned
                await self._save_all()

        lines = []
        if billable > 0:
            lines.append(f"✅ 已提交 {billable} 个账号到学习助手（新增 {added} 个，重新排队 {requeued} 个）")
            lines.append(f"💰 扣除 {cost:.2f} 积分，余额 {self._fmt(balance)} 分")
        else:
            lines.append("ℹ️ 这些账号已在学习列表中（待开始 / 进行中 / 休眠中），本次没有新提交，不扣积分。")
        if skipped:
            lines.append(f"（跳过 {skipped} 个已在排队 / 运行 / 休眠中的账号）")
        if verify:
            verifications = res.get("verifications")
            if isinstance(verifications, list) and verifications:
                lines.append(self._format_verifications(verifications))
            else:
                lines.append("ℹ️ 当前学习助手版本不支持账号密码核对（请更新学习助手镜像到最新版）。")
        if billable > 0:
            lines.append("学习会自动开始。发送「学习查询」查看进度。")
        return "\n".join(lines)

    async def _do_change_password(self, uid: str, account: str, new_password: str) -> str:
        uid = str(uid)
        account = str(account).strip()
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                return self._deny_msg(uid)
            if not self._is_admin(uid) and account not in set(self._user_accounts(user)):
                return f"❌ 无权修改账号 {account}：普通用户只能修改自己提交的账号"
        try:
            res = await asyncio.to_thread(self._client().change_password, account, new_password)
        except StudyError as exc:
            return f"❌ {exc}"
        msg = f"✅ 已修改账号 {account} 的登录密码。"
        if res.get("requeued"):
            msg += "\n该账号之前未完成，已重新排队开始学习。"
        return msg

    async def _menu_after_submit(self, uid: str) -> str | None:
        """提交完成后恢复主菜单状态，返回主菜单文案；已无权限则返回 None。"""
        uid = str(uid)
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                self._clear_state(uid)
                return None
            self._set_state(uid, menu="main")
            return self._menu_text(user, uid)

    # ------------------------------------------------------------- 菜单入口
    @filter.command("学习")
    async def cmd_menu(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                yield event.plain_result(self._deny_msg(uid))
                return
            self._set_state(uid, menu="main")
            yield event.plain_result(self._menu_text(user, uid))

    @filter.regex(r"^\d+$")
    async def on_menu_number(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        st = self._get_state(uid)
        if not st or st.get("menu") != "main" or st.get("step"):
            return
        # 标记本次事件已由菜单选择处理器处理，避免后面的通用输入处理器重复响应
        setattr(event, "_study_menu_choice_processed", True)
        text = (event.message_str or "").strip()
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                self._clear_state(uid)
                yield event.plain_result(self._deny_msg(uid))
                return
            if text == "0":
                self._clear_state(uid)
                yield event.plain_result("👋 已退出学习助手菜单")
            elif text == "1":
                self._set_state(uid, menu="main", step="submit_one")
                yield event.plain_result(SUBMIT_ONE_PROMPT)
            elif text == "2":
                self._set_state(uid, menu="main", step="batch_input")
                yield event.plain_result(BATCH_INPUT_PROMPT)
            elif text == "3":
                self._set_state(uid, menu="main", step="change_pwd")
                yield event.plain_result(CHANGE_PWD_PROMPT)
            elif text == "4":
                self._set_state(uid, menu="main", step="query_menu")
                yield event.plain_result(self._query_menu_text(uid))
            elif text == "5":
                self._set_state(uid, menu="main", step="query_account")
                yield event.plain_result("🔎 请输入要查询的账号（例如 13800001111），输入 0 取消")
            elif text == "6":
                st["step"] = None
                self._touch_state(uid, st)
                yield event.plain_result(self._credits_text(user))
            else:
                yield event.plain_result("❌ 没有这个选项，请回复 0-6")

    @filter.regex(r"^\d+$")
    async def on_admin_number(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        st = self._get_state(uid)
        if not st or st.get("menu") != "admin" or st.get("step"):
            return
        setattr(event, "_study_menu_choice_processed", True)
        text = (event.message_str or "").strip()
        if not self._is_admin(uid):
            self._clear_state(uid)
            yield event.plain_result("⛔ 仅管理员可用。")
            return
        if text == "0":
            self._clear_state(uid)
            yield event.plain_result("👋 已退出管理面板")
            return
        if text == "1":
            st["step"] = None
            self._touch_state(uid, st)
            yield event.plain_result(await self._admin_users_text())
            yield event.plain_result(await self._admin_menu_text())
            return

        users = await self._admin_users()
        if text == "2":
            picker, uids = self._admin_users_picker(users)
            if not uids:
                self._set_state(uid, menu="admin", step="admin_auth_qq")
                yield event.plain_result("👤 请输入要授权的 QQ 号，输入 0 取消")
            else:
                self._set_state(uid, menu="admin", step="admin_auth_select", data={"uids": uids})
                yield event.plain_result(
                    "请选择要授权的用户序号（新用户直接输入 QQ 号）：\n" + picker +
                    "\n请输入序号或 QQ 号，输入 0 取消：")
            return

        if text == "3":
            picker, uids = self._admin_users_picker(users, only_authorized=True)
            if not uids:
                yield event.plain_result("📭 暂无已授权用户")
                yield event.plain_result(await self._admin_menu_text())
            else:
                self._set_state(uid, menu="admin", step="admin_revoke_select", data={"uids": uids})
                yield event.plain_result(
                    "请选择要取消授权的用户序号：\n" + picker + "\n请输入序号，输入 0 取消：")
            return

        action_map = {
            "4": ("admin_set_select", "修改积分"),
            "5": ("admin_add_select", "增加积分"),
            "6": ("admin_sub_select", "扣除积分"),
        }
        if text in action_map:
            step_name, label = action_map[text]
            picker, uids = self._admin_users_picker(users)
            if not uids:
                yield event.plain_result("📭 暂无用户记录，请先选择 2️⃣ 授权用户")
                yield event.plain_result(await self._admin_menu_text())
                return
            self._set_state(uid, menu="admin", step=step_name, data={"uids": uids})
            yield event.plain_result(
                f"请选择要{label}的用户序号：\n" + picker + "\n请输入序号，输入 0 取消：")
            return

        yield event.plain_result("❌ 没有这个选项，请回复 0-6")

    # ------------------------------------------------------------ 交互输入
    @filter.regex(r"(?s)^.+$")
    async def on_step_input(self, event: AstrMessageEvent):
        if getattr(event, "_study_menu_choice_processed", False):
            return  # 已经由菜单数字选择处理器处理
        text = (event.message_str or "").strip()
        if not text:
            return
        if text.startswith("学习"):
            return  # 以「学习」开头的交给命令处理器
        uid = self._remember_event(event)
        st = self._get_state(uid)
        if not st or not st.get("step"):
            return
        step = st.get("step")
        # 查询类步骤：0 / 取消 / 返回 回到主菜单（不是直接退出整个菜单）
        if step in ("status_page", "query_account", "query_menu") and text.lower() in (
                "0", "取消", "q", "返回", "退出", "返回主菜单"):
            async with self._lock:
                user = await self._user(uid)
                if not self._allowed(uid, user):
                    self._clear_state(uid)
                    yield event.plain_result(self._deny_msg(uid))
                    return
                self._set_state(uid, menu="main")
                menu = self._menu_text(user, uid)
            yield event.plain_result(menu)
            return
        # 修改积分步骤里 0 是有效积分（清零），不能当成取消
        if text in ("0", "取消", "q", "Q") and not (str(step) == "admin_set_value" and text == "0"):
            if str(step).startswith("admin_") and self._is_admin(uid):
                self._set_state(uid, menu="admin", step=None)
                yield event.plain_result("👋 已取消")
                yield event.plain_result(await self._admin_menu_text())
            else:
                self._clear_state(uid)
                yield event.plain_result("👋 已取消")
            return

        submit_pairs = None
        change_pwd = None
        admin_action = None
        overview_page = None
        overview_mode = ""
        query_account = None
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                self._clear_state(uid)
                yield event.plain_result(self._deny_msg(uid))
                return

            if step == "query_account":
                account = text.strip()
                if not ACCOUNT_RE.fullmatch(account):
                    yield event.plain_result("❌ 账号格式不对，请发送要查询的账号（例如 13800001111），输入 0 取消")
                    return
                st["step"] = None
                self._touch_state(uid, st)
                query_account = account

            elif step == "query_menu":
                if text == "6":
                    self._set_state(uid, menu="main", step="query_account")
                    yield event.plain_result("🔎 请输入要查询的账号（例如 13800001111），输入 0 取消")
                    return
                if text in QUERY_MENU_MODES:
                    overview_page = 1
                    overview_mode = QUERY_MENU_MODES[text]
                else:
                    yield event.plain_result("❌ 没有这个选项，请回复 0-6")
                    return

            elif step == "status_page":
                low = text.strip().lower()
                data_state = st.get("data") or {}
                cur_page = int(data_state.get("page") or 1)
                overview_mode = str(data_state.get("mode") or "")
                if low in ("下一页", "下页", "n", "next", "下一頁"):
                    overview_page = cur_page + 1
                elif low in ("上一页", "上页", "p", "prev", "上一頁"):
                    overview_page = max(1, cur_page - 1)
                elif ACCOUNT_RE.fullmatch(text.strip()):
                    # 在分页列表里直接输入账号，也能查这个账号的完整情况
                    st["step"] = None
                    self._touch_state(uid, st)
                    query_account = text.strip()
                else:
                    yield event.plain_result(
                        "❌ 没有看懂。回复「下一页」/「上一页」翻页，直接发送要查询的账号查看详情，发送 0 返回主菜单")
                    return

            elif step == "submit_one":
                pairs, _invalid = parse_account_lines(text)
                if not pairs:
                    yield event.plain_result(
                        "❌ 格式不对，请发送「账号 密码」（例如 13800001111 密码123，也支持 13800001111密码Abc123）。\n" + ACCOUNT_FORMAT_TIP)
                    return
                st["step"] = None
                self._touch_state(uid, st)
                err = self._credit_check(user, len(pairs))
                if err:
                    yield event.plain_result(err)
                    return
                submit_pairs = pairs

            elif step == "batch_input":
                pairs, invalid = parse_account_lines(text)
                if not pairs:
                    yield event.plain_result(
                        "❌ 没有识别到有效账号，请重新发送（每行一个账号和密码），或发送 0 取消。\n" + ACCOUNT_FORMAT_TIP)
                    return
                rate = self.cost_per_account
                estimate = round(rate * len(pairs), 2)
                if not self._enough(user, estimate):
                    balance = self._credits(user)
                    can = 0 if balance <= 0 or rate <= 0 else int((balance + 1e-9) // rate)
                    yield event.plain_result(
                        f"❌ 积分不足：{len(pairs)} 个账号需要 {estimate:.2f} 分，当前余额 "
                        f"{self._fmt(balance)} 分，最多还能提交 {can} 个。")
                    return
                st["data"] = {"pairs": pairs, "invalid": invalid}
                st["step"] = "batch_confirm"
                self._touch_state(uid, st)
                extra = f"（{len(invalid)} 行格式不对将忽略）" if invalid else ""
                yield event.plain_result(
                    f"📋 共识别 {len(pairs)} 个有效账号{extra}\n"
                    f"预计扣除 {estimate:.2f} 分，当前余额 {self._fmt(self._credits(user))} 分。\n"
                    f"回复「确认」提交，回复「取消」退出。")

            elif step == "batch_confirm":
                if text.lower() not in ("确认", "确定", "y", "yes", "是"):
                    yield event.plain_result("未提交。回复「确认」提交，或回复「取消」退出。")
                    return
                pairs = (st.get("data") or {}).get("pairs") or []
                st["step"] = None
                st["data"] = {}
                self._touch_state(uid, st)
                if not pairs:
                    yield event.plain_result("❌ 没有待提交的账号，请重新选择菜单。")
                    return
                err = self._credit_check(user, len(pairs))
                if err:
                    yield event.plain_result(err)
                    return
                submit_pairs = pairs

            elif step == "change_pwd":
                parsed, _invalid = parse_account_lines(text)
                if len(parsed) != 1:
                    yield event.plain_result("❌ 格式不对，请发送：账号 新密码（例如 13800001111 新密码456，也支持 13800001111密码新密码456），输入 0 取消")
                    return
                st["step"] = None
                self._touch_state(uid, st)
                change_pwd = (parsed[0][0], parsed[0][1])

            elif str(step).startswith("admin_"):
                if not self._is_admin(uid):
                    self._clear_state(uid)
                    yield event.plain_result("⛔ 仅管理员可用。")
                    return
                data_state = st.get("data") or {}
                uids = data_state.get("uids") or []

                if step == "admin_auth_qq":
                    target = text.strip()
                    if not self._qq_re.fullmatch(target):
                        yield event.plain_result("❌ QQ 号格式不对，请重新输入，或输入 0 取消")
                        return
                    st["step"] = None
                    self._touch_state(uid, st)
                    admin_action = ("auth", target)

                elif step == "admin_auth_select":
                    target = None
                    if text.isdigit():
                        idx = int(text)
                        if 1 <= idx <= len(uids):
                            target = uids[idx - 1]
                    if target is not None:
                        st["step"] = None
                        self._touch_state(uid, st)
                        admin_action = ("auth", target)
                    elif self._qq_re.fullmatch(text):
                        st["step"] = None
                        self._touch_state(uid, st)
                        admin_action = ("auth", text)
                    else:
                        yield event.plain_result(
                            f"❌ 序号无效，请输入 1 到 {len(uids)} 之间的数字，或直接输入新 QQ 号")
                        return

                elif step in ("admin_revoke_select", "admin_set_select", "admin_add_select", "admin_sub_select"):
                    if not text.isdigit() or not (1 <= int(text) <= len(uids)):
                        yield event.plain_result(
                            f"❌ 序号无效，请输入 1 到 {len(uids)} 之间的数字，输入 0 取消")
                        return
                    target = uids[int(text) - 1]
                    if step == "admin_revoke_select":
                        st["step"] = None
                        self._touch_state(uid, st)
                        admin_action = ("revoke", target)
                    else:
                        all_data = await self._load_all()
                        target_user = (all_data.get("users") or {}).get(target)
                        if not isinstance(target_user, dict):
                            yield event.plain_result("❌ 该用户已不存在，请重新操作")
                            return
                        data_state["uid"] = target
                        st["data"] = data_state
                        self._touch_state(uid, st)
                        cur_text = self._fmt(target_user.get("credits"))
                        if step == "admin_set_select":
                            st["step"] = "admin_set_value"
                            yield event.plain_result(
                                f"已选择用户 {target}（当前积分 {cur_text}）\n"
                                "请输入新的积分（输入 -1 表示不限，发送「取消」退出）：")
                        elif step == "admin_add_select":
                            st["step"] = "admin_add_value"
                            yield event.plain_result(
                                f"已选择用户 {target}（当前积分 {cur_text}）\n请输入要增加的积分，输入 0 取消：")
                        else:
                            st["step"] = "admin_sub_value"
                            yield event.plain_result(
                                f"已选择用户 {target}（当前积分 {cur_text}）\n请输入要扣除的积分，输入 0 取消：")
                        return

                elif step in ("admin_set_value", "admin_add_value", "admin_sub_value"):
                    target = data_state.get("uid")
                    if not target:
                        st["step"] = None
                        self._touch_state(uid, st)
                        yield event.plain_result("❌ 未选择用户，请重新操作")
                        return
                    try:
                        amount = float(text)
                    except ValueError:
                        yield event.plain_result("❌ 积分必须是数字")
                        return
                    if step == "admin_set_value":
                        if amount != -1 and amount < 0:
                            yield event.plain_result("❌ 积分只能填 -1（不限）或 0 以上的数字")
                            return
                        op = "set"
                    else:
                        if amount <= 0:
                            yield event.plain_result("❌ 数量必须大于 0")
                            return
                        op = "add" if step == "admin_add_value" else "sub"
                    st["step"] = None
                    self._touch_state(uid, st)
                    admin_action = ("credit", op, target, amount)

        if overview_page is not None:
            async with self._lock:
                user = await self._user(uid)
                if not self._allowed(uid, user):
                    self._clear_state(uid)
                    yield event.plain_result(self._deny_msg(uid))
                    return
            text_page, page, total_pages = await self._format_overview(
                uid, user, overview_page, mode=overview_mode)
            if total_pages > 1:
                self._set_state(uid, menu="main", step="status_page",
                                data={"page": page, "total_pages": total_pages,
                                      "mode": overview_mode})
            else:
                cur = self._get_state(uid)
                if cur:
                    cur["step"] = None
                    self._touch_state(uid, cur)
            yield event.plain_result(text_page)
            return

        if submit_pairs:
            yield event.plain_result("⏳ 正在提交并核对账号密码，请稍候…")
            yield event.plain_result(await self._do_submit(uid, submit_pairs))
            menu = await self._menu_after_submit(uid)
            if menu:
                yield event.plain_result(menu)
        elif change_pwd:
            yield event.plain_result(await self._do_change_password(uid, *change_pwd))
        elif query_account:
            yield event.plain_result(await self._format_account_detail(uid, query_account, user))
        elif admin_action:
            kind = admin_action[0]
            if kind == "auth":
                result = await self._admin_do_authorize(admin_action[1], 0.0)
            elif kind == "revoke":
                result = await self._admin_do_revoke(admin_action[1])
            else:
                result = await self._admin_do_credit(admin_action[1], admin_action[2], admin_action[3])
            yield event.plain_result(result)
            yield event.plain_result(await self._admin_menu_text())

    # ------------------------------------------------------------ 快捷命令
    @filter.regex(r"^学习提交(?:\s+.*)?$")
    async def cmd_submit(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        text = (event.message_str or "").strip()
        arg = text[len("学习提交"):].strip()
        pairs = None
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                yield event.plain_result(self._deny_msg(uid))
                return
            if not arg:
                self._set_state(uid, menu="main", step="submit_one")
                yield event.plain_result(SUBMIT_ONE_PROMPT)
                return
            parsed, _invalid = parse_account_lines(arg)
            if not parsed:
                yield event.plain_result("❌ 格式不对，请发送：学习提交 账号 密码（支持空格、Tab、----、|，账号和密码中间也可加「密码」两字）")
                return
            self._clear_state(uid)
            err = self._credit_check(user, len(parsed))
            if err:
                yield event.plain_result(err)
                return
            pairs = parsed
        yield event.plain_result("⏳ 正在提交并核对账号密码，请稍候…")
        yield event.plain_result(await self._do_submit(uid, pairs))
        menu = await self._menu_after_submit(uid)
        if menu:
            yield event.plain_result(menu)

    @filter.regex(r"(?s)^学习批量(?:\s+.*)?$")
    async def cmd_batch(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        text = (event.message_str or "").strip()
        arg = text[len("学习批量"):].strip()
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                yield event.plain_result(self._deny_msg(uid))
                return
            if not arg:
                self._set_state(uid, menu="main", step="batch_input")
                yield event.plain_result(BATCH_INPUT_PROMPT)
                return
            pairs, invalid = parse_account_lines(arg)
            if not pairs:
                yield event.plain_result("❌ 没有识别到有效账号，请每行发送一个账号和密码（支持空格、Tab、----、|，账号和密码中间也可加「密码」两字）。")
                return
            rate = self.cost_per_account
            estimate = round(rate * len(pairs), 2)
            if not self._enough(user, estimate):
                yield event.plain_result(
                    f"❌ 积分不足：{len(pairs)} 个账号需要 {estimate:.2f} 分，当前余额 "
                    f"{self._fmt(self._credits(user))} 分。")
                return
            self._set_state(uid, menu="main", step="batch_confirm",
                            data={"pairs": pairs, "invalid": invalid})
            extra = f"（{len(invalid)} 行格式不对将忽略）" if invalid else ""
            yield event.plain_result(
                f"📋 共识别 {len(pairs)} 个有效账号{extra}\n"
                f"预计扣除 {estimate:.2f} 分，当前余额 {self._fmt(self._credits(user))} 分。\n"
                f"回复「确认」提交，回复「取消」退出。")

    @filter.regex(r"^学习改密(?:\s+.*)?$")
    async def cmd_change_pwd(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        text = (event.message_str or "").strip()
        arg = text[len("学习改密"):].strip()
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                yield event.plain_result(self._deny_msg(uid))
                return
            if not arg:
                self._set_state(uid, menu="main", step="change_pwd")
                yield event.plain_result(CHANGE_PWD_PROMPT)
                return
            parsed, _invalid = parse_account_lines(arg)
            if len(parsed) != 1:
                yield event.plain_result("❌ 格式：学习改密 账号 新密码（支持空格、Tab、----、|，账号和密码中间也可加「密码」两字）")
                return
            self._clear_state(uid)
        yield event.plain_result(await self._do_change_password(uid, parsed[0][0], parsed[0][1]))

    @filter.regex(r"^学习查询(?:\s+.*)?$")
    async def cmd_query(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        text = (event.message_str or "").strip()
        arg = text[len("学习查询"):].strip()
        async with self._lock:
            user = await self._user(uid)
            if not self._allowed(uid, user):
                yield event.plain_result(self._deny_msg(uid))
                return
        mode = ""
        if arg:
            if arg in QUERY_CMD_MODES:
                mode = QUERY_CMD_MODES[arg]
            else:
                yield event.plain_result(await self._format_account_detail(uid, arg, user))
                return
        result, page, total_pages = await self._format_overview(uid, user, 1, mode=mode)
        if total_pages > 1:
            self._set_state(uid, menu="main", step="status_page",
                            data={"page": page, "total_pages": total_pages,
                                  "mode": mode})
        yield event.plain_result(result)

    @filter.regex(r"^学习积分$")
    async def cmd_credits(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        async with self._lock:
            user = await self._user(uid)
        if not self._allowed(uid, user):
            yield event.plain_result(self._deny_msg(uid))
            return
        yield event.plain_result(self._credits_text(user))

    # ------------------------------------------------------------ 管理员命令
    async def _admin_users(self) -> dict:
        async with self._lock:
            data = await self._load_all()
            return data.get("users") or {}

    def _admin_users_picker(self, users: dict, only_authorized: bool = False) -> tuple[str, list[str]]:
        uids = [qq for qq, u in users.items()
                if isinstance(u, dict) and (not only_authorized or u.get("authorized"))]
        lines = []
        for i, qq in enumerate(uids, 1):
            u = users[qq]
            lines.append(
                f"{self._num_emoji(i)} QQ {qq} · {'已授权' if u.get('authorized') else '未授权'}"
                f" · 积分 {self._fmt(u.get('credits'))}")
        return "\n".join(lines), uids

    async def _admin_menu_text(self) -> str:
        async with self._lock:
            data = await self._load_all()
            users = data.get("users") or {}
            auth_n = sum(1 for u in users.values() if isinstance(u, dict) and u.get("authorized"))
            total = 0.0
            for u in users.values():
                if isinstance(u, dict):
                    c = _to_float(u.get("credits"))
                    if c > 0:
                        total += c
        return "\n".join([
            "🛠 学习助手 · 管理面板",
            f"👥 用户：{len(users)} ｜ 已授权：{auth_n} ｜ 积分合计：{total:.2f}",
            f"💰 当前计费：每账号 {self.cost_per_account:.2f} 分",
            "",
            "1️⃣ 查看所有用户",
            "2️⃣ 授权用户",
            "3️⃣ 取消授权",
            "4️⃣ 修改积分（-1 为不限）",
            "5️⃣ 增加积分",
            "6️⃣ 扣除积分",
            "0️⃣ 退出",
        ])

    async def _admin_users_text(self) -> str:
        users = await self._admin_users()
        if not users:
            return "📭 还没有用户记录。"
        lines = [f"👥 用户列表（共 {len(users)} 个）"]
        for i, (qq, u) in enumerate(users.items(), 1):
            if not isinstance(u, dict):
                continue
            lines.append(
                f"{self._num_emoji(i)} QQ {qq} · {'已授权' if u.get('authorized') else '未授权'}"
                f" · 积分 {self._fmt(u.get('credits'))} · 累计提交 {int(u.get('submitted') or 0)} 个")
        return "\n".join(lines)

    async def _admin_do_authorize(self, target: str, add: float) -> str:
        async with self._lock:
            data = await self._load_all()
            user = data["users"].get(target)
            if not isinstance(user, dict):
                user = self._default_user()
                user["authorized"] = False
                user["credits"] = 0.0
                data["users"][target] = user
            user["authorized"] = True
            if add:
                cur = self._credits(user)
                if cur != -1:
                    user["credits"] = round(max(0.0, cur + add), 2)
            await self._save_all()
            return f"✅ 已授权 {target}，当前积分 {self._amount_text(user.get('credits'))}。"

    async def _admin_do_revoke(self, target: str) -> str:
        async with self._lock:
            data = await self._load_all()
            user = data["users"].get(target)
            if not isinstance(user, dict):
                return f"❌ 没有找到用户 {target}"
            user["authorized"] = False
            await self._save_all()
            return f"✅ 已取消 {target} 的使用授权。"

    async def _admin_do_credit(self, op: str, target: str, amount: float) -> str:
        async with self._lock:
            data = await self._load_all()
            user = data["users"].get(target)
            if not isinstance(user, dict):
                if op == "set":
                    user = self._default_user()
                    user["authorized"] = False
                    user["credits"] = 0.0
                    data["users"][target] = user
                else:
                    return f"❌ 没有找到用户 {target}，请先用「学习授权 {target}」授权"
            cur = self._credits(user)
            if op == "set":
                new = round(amount, 2)
            elif op == "add":
                new = -1 if cur == -1 else round(max(0.0, cur + amount), 2)
            else:  # sub
                new = -1 if cur == -1 else round(max(0.0, cur - amount), 2)
            user["credits"] = new
            await self._save_all()
            return f"✅ 用户 {target} 当前积分：{self._amount_text(new)}"

    @filter.regex(r"^学习管理$")
    async def cmd_admin_menu(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        if not self._is_admin(uid):
            yield event.plain_result("⛔ 仅管理员可用。")
            return
        self._set_state(uid, menu="admin")
        yield event.plain_result(await self._admin_menu_text())

    @filter.regex(r"^学习用户$")
    async def cmd_admin_users(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        if not self._is_admin(uid):
            yield event.plain_result("⛔ 仅管理员可用。")
            return
        yield event.plain_result(await self._admin_users_text())

    @staticmethod
    def _parse_qq_amount(arg: str):
        parts = arg.split()
        if not parts:
            return None, None
        return parts[0].strip(), (parts[1].strip() if len(parts) >= 2 else None)

    @filter.regex(r"^学习授权(?:\s+.*)?$")
    async def cmd_admin_authorize(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        if not self._is_admin(uid):
            yield event.plain_result("⛔ 仅管理员可用。")
            return
        text = (event.message_str or "").strip()
        arg = text[len("学习授权"):].strip()
        target, amount_raw = self._parse_qq_amount(arg)
        if not target or not self._qq_re.fullmatch(target):
            yield event.plain_result("❌ 格式：学习授权 QQ号 [初始积分]，例如：学习授权 123456789 10")
            return
        add = 0.0
        if amount_raw is not None:
            try:
                add = float(amount_raw)
            except ValueError:
                yield event.plain_result("❌ 初始积分必须是数字")
                return
        yield event.plain_result(await self._admin_do_authorize(target, add))

    @filter.regex(r"^学习取消授权(?:\s+.*)?$")
    async def cmd_admin_revoke(self, event: AstrMessageEvent):
        uid = self._remember_event(event)
        if not self._is_admin(uid):
            yield event.plain_result("⛔ 仅管理员可用。")
            return
        text = (event.message_str or "").strip()
        target = text[len("学习取消授权"):].strip().split()[0] if text[len("学习取消授权"):].strip() else ""
        if not target or not self._qq_re.fullmatch(target):
            yield event.plain_result("❌ 格式：学习取消授权 QQ号")
            return
        yield event.plain_result(await self._admin_do_revoke(target))

    async def _admin_credit_op(self, event: AstrMessageEvent, op: str):
        uid = self._remember_event(event)
        if not self._is_admin(uid):
            yield event.plain_result("⛔ 仅管理员可用。")
            return
        text = (event.message_str or "").strip()
        cmd = {"add": "学习加分", "sub": "学习扣分", "set": "学习设分"}[op]
        arg = text[len(cmd):].strip()
        target, amount_raw = self._parse_qq_amount(arg)
        if not target or not self._qq_re.fullmatch(target) or amount_raw is None:
            yield event.plain_result(f"❌ 格式：{cmd} QQ号 数量")
            return
        try:
            amount = float(amount_raw)
        except ValueError:
            yield event.plain_result("❌ 数量必须是数字")
            return
        if op in ("add", "sub") and amount <= 0:
            yield event.plain_result("❌ 数量必须大于 0")
            return
        if op == "set" and amount != -1 and amount < 0:
            yield event.plain_result("❌ 设置积分只能填 0 或正数，-1 表示无限")
            return
        yield event.plain_result(await self._admin_do_credit(op, target, amount))

    @filter.regex(r"^学习加分(?:\s+.*)?$")
    async def cmd_admin_add(self, event: AstrMessageEvent):
        async for result in self._admin_credit_op(event, "add"):
            yield result

    @filter.regex(r"^学习扣分(?:\s+.*)?$")
    async def cmd_admin_sub(self, event: AstrMessageEvent):
        async for result in self._admin_credit_op(event, "sub"):
            yield result

    @filter.regex(r"^学习设分(?:\s+.*)?$")
    async def cmd_admin_set(self, event: AstrMessageEvent):
        async for result in self._admin_credit_op(event, "set"):
            yield result

    async def terminate(self):
        for task in list(self._timeout_tasks.values()):
            if task is not None and not task.done():
                task.cancel()
        self._timeout_tasks.clear()
        self.states.clear()
        self._umo_map.clear()