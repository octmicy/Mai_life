"""v1.28.0 修复回归：Issue #40 加载卡死、WebUI 页面高度上限、Issue #36 兜底归档。

防卡死硬约束（同 test_import_features.py）：
- 纯逻辑/契约用同步 TestCase（AST、静态文本），不起事件循环、不装配插件；
- 异步用例用 IsolatedAsyncioTestCase + tempdir LifeStore + 轻量骨架，**不用 build_plugin**；
- 零 sleep、零后台循环、零子进程/线程、零真实 RPC/网络；fixture 全内存且 ≤64KB。
"""
from __future__ import annotations

import ast
import asyncio
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).parents[1]


def _plugin_ast() -> ast.ClassDef:
    tree = ast.parse((PLUGIN_DIR / "plugin.py").read_text(encoding="utf-8"))
    return next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MaiLifePlugin")


def _method(name: str) -> ast.stmt:
    return next(node for node in _plugin_ast().body
                if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name)


# ==================== 1. Issue #40：加载不再同步等待维护链 ====================


class V1280LoadBudgetAstTests(unittest.TestCase):
    """宿主 plugin.reload 只等 runner_spawn_timeout_sec（默认 30 秒）：on_load / 热更新里
    任何一次同步等待维护链（日程生成最长 120 秒）都会让插件永久卡在「加载中」。"""

    def test_load_paths_never_await_maintenance_tick(self):
        for name in ("on_load", "_apply_config_update"):
            with self.subTest(method=name):
                awaited = [node for node in ast.walk(_method(name)) if isinstance(node, ast.Await)
                           and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
                           and node.value.func.attr == "_maintenance_tick"]
                self.assertEqual(awaited, [], f"{name} 不得同步等待维护链")

    def test_load_paths_start_tasks_then_spawn_initial_maintenance(self):
        for name in ("on_load", "_apply_config_update"):
            with self.subTest(method=name):
                calls = [node for node in ast.walk(_method(name))
                         if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
                names = [call.func.attr for call in calls]
                self.assertIn("_start_tasks", names)
                spawned = [call for call in calls if call.func.attr == "_spawn_transient" and call.args
                           and isinstance(call.args[0], ast.Call)
                           and getattr(call.args[0].func, "attr", "") == "_initial_maintenance"]
                self.assertEqual(len(spawned), 1, "首次维护必须作为后台任务派发")

    def test_on_load_bounds_host_calls(self):
        """两个前台入口都给同一组宿主读取传总截止时间，而不是各等满 8 秒。"""
        for method in ("on_load", "_apply_config_update"):
            tree = _method(method)
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                     and getattr(n.func, "attr", "") == "_sync_host_state"]
            self.assertEqual(len(calls), 1, method)
            self.assertIn("deadline", [kw.arg for kw in calls[0].keywords])
            self.assertTrue({"人格", "会话流", "模型健康", "绘图联动"}.issubset(
                {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}))


class V1280InitialMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    """后台首次维护：先无模型续算身体状态，再跑完整维护链；失败只记日志，取消照常上抛。"""

    def _plugin(self, tick_error: BaseException | None = None):
        if __package__:
            from .support import RecordingLogger
        else:
            from support import RecordingLogger
        from Mai_life.plugin import MaiLifePlugin

        plugin = MaiLifePlugin()
        logger = RecordingLogger()
        plugin._set_context(SimpleNamespace(logger=logger))
        calls: list[tuple] = []

        async def resync():
            calls.append(("resync", plugin._maintenance_lock.locked()))

        async def tick(**kwargs):
            calls.append(("tick", plugin._maintenance_lock.locked(), kwargs))
            if tick_error is not None:
                raise tick_error

        plugin._resync_state = resync
        plugin._maintenance_tick = tick
        return plugin, calls, logger

    async def test_resync_runs_first_then_tick_outside_the_lock(self):
        plugin, calls, _ = self._plugin()
        await plugin._initial_maintenance()
        self.assertEqual([item[0] for item in calls], ["resync", "tick"])
        self.assertTrue(calls[0][1], "状态续算与维护链共用维护锁，避免并发推进")
        self.assertFalse(calls[1][1], "_maintenance_tick 自己拿锁，外层再持有会死锁")
        # 加载期不碰天气网络：首次天气刷新由独立的 mai-life-weather-initial 任务负责。
        self.assertEqual(calls[1][2], {"allow_weather_network": False})

    async def test_tick_failure_is_logged_not_raised(self):
        plugin, calls, logger = self._plugin(tick_error=RuntimeError("boom"))
        await plugin._initial_maintenance()
        self.assertEqual([item[0] for item in calls], ["resync", "tick"])
        self.assertTrue(any("初始维护" in text for text in logger.texts("error")), logger.texts("error"))

    async def test_cancellation_propagates(self):
        plugin, _, _ = self._plugin(tick_error=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await plugin._initial_maintenance()

    async def test_bounded_host_call_times_out_and_schedules_retry(self):
        plugin, _, logger = self._plugin()
        never = asyncio.Event()

        async def hang():
            await never.wait()

        # timeout=0：wait_for 不等待真实时间，直接取消并判超时。
        self.assertIsNone(await plugin._bounded(hang(), "模型健康", timeout=0))
        self.assertEqual(plugin._soft_init_pending, {"模型健康"})
        self.assertTrue(any("模型健康" in text for text in logger.texts("warning")), logger.texts("warning"))

    async def test_bounded_host_call_returns_value(self):
        plugin, _, _ = self._plugin()

        async def ok():
            return 42

        plugin._soft_init_pending.add("模型健康")
        self.assertEqual(await plugin._bounded(ok(), "模型健康", timeout=5), 42)
        self.assertEqual(plugin._soft_init_pending, set())

    async def test_soft_init_stops_at_shared_deadline(self):
        from unittest.mock import patch
        from Mai_life.plugin import ONLOAD_RPC_TIMEOUT
        plugin, _, _ = self._plugin()
        self.assertTrue(hasattr(plugin, "_sync_host_state"), "启动必须共享同一个截止时间")
        waits = []

        async def bounded(coro, label, timeout):
            coro.close(); waits.append((label, timeout))

        plugin._bounded = bounded
        plugin._llm = SimpleNamespace(refresh_health=plugin._refresh_personality)
        with patch("Mai_life.plugin.time.monotonic", side_effect=[10, 17, 22, 22]):
            await plugin._sync_host_state(("人格", "会话流", "绘图联动", "模型健康"), deadline=22)
        self.assertEqual(waits, [("人格", min(12, ONLOAD_RPC_TIMEOUT)), ("会话流", 5)])
        self.assertEqual(plugin._soft_init_pending, {"绘图联动", "模型健康"})

    async def test_retry_cancel_keeps_unfinished_steps(self):
        plugin, _, _ = self._plugin()
        async def cancelled():raise asyncio.CancelledError()
        plugin._refresh_personality = cancelled
        plugin._soft_init_pending.update(("人格", "会话流"))
        with self.assertRaises(asyncio.CancelledError):await plugin._retry_soft_init()
        self.assertEqual(plugin._soft_init_pending, {"人格", "会话流"})

    async def test_retry_soft_init_reruns_only_pending_steps(self):
        plugin, _, _ = self._plugin()
        plugin._soft_init_pending = {"模型健康", "绘图联动"}
        done: list[str] = []

        async def health():
            done.append("health")

        async def drawpic():
            done.append("drawpic"); return True

        plugin._llm = SimpleNamespace(refresh_health=health)
        plugin._check_drawpic = drawpic
        await plugin._retry_soft_init()
        self.assertEqual(sorted(done), ["drawpic", "health"])
        self.assertEqual(plugin._soft_init_pending, set())


class V1280QueuedReplanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from Mai_life.core.storage import LifeStore
        if __package__:
            from .test_v1280_replan import _ready_plugin
        else:
            from test_v1280_replan import _ready_plugin
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LifeStore(tmp.name)
        await self.store.initialize()
        self.addAsyncCleanup(self.store.close)
        self.plugin, self.calls, self.clock = _ready_plugin(self.store)

    async def test_queued_auto_rechecks_clock_after_waiting(self):
        clock = self.clock
        class CrossCutoff:
            async def __aenter__(self):clock["now"] = clock["now"].replace(hour=23)
            async def __aexit__(self, *args):pass
        self.plugin._maintenance_lock = CrossCutoff()
        result = await self.plugin._run_replan("keyword", "加班", auto=True)
        self.assertEqual(result, {"success": False, "error": "too_late"})
        self.assertEqual(self.calls["replan"], [])

    async def test_yesterdays_manual_request_cannot_replace_todays_plan(self):
        yesterday = self.clock["now"] - timedelta(days=1)
        result = await self.plugin._run_replan("manual", "下雨", auto=False, now=yesterday)
        self.assertFalse(result["success"])
        self.assertEqual(self.calls["replan"], [])
        self.assertEqual((await self.store.schedule_replan_log_recent("", limit=1))[0]["status"], "failed")

    async def test_full_day_writes_cannot_race_a_partial_replan(self):
        locked = []
        async def ensure(*args, **kwargs):
            locked.append(self.plugin._maintenance_lock.locked()); return []
        async def send(*args):pass
        self.plugin._schedule.ensure_day = ensure
        self.plugin._schedule.last_generation_report = lambda: {}
        self.plugin._send_command = send
        await self.plugin._regenerate_schedule_job(self.clock["now"], {})
        self.assertTrue((await self.plugin.webui_schedule_regenerate_today())["success"])
        self.assertEqual(locked, [True, True])
        # 定时循环不执行，只核对写操作是否位于同一把锁内。
        daily = _method("_daily_generation_loop")
        protected = [w for w in ast.walk(daily) if isinstance(w, ast.AsyncWith)
                     and any(getattr(i.context_expr, "attr", "") == "_maintenance_lock" for i in w.items)]
        self.assertTrue(any(getattr(n, "attr", "") == "ensure_day" for w in protected for n in ast.walk(w)))

    async def test_scene_failure_does_not_erase_committed_replan_or_its_receipt(self):
        async def fail(*args):raise RuntimeError("测试场景未生成")
        self.plugin._schedule.expand_due = fail
        result = await self.plugin._run_replan("weather", "变天", auto=True)
        self.assertTrue(result["success"])
        day = self.clock["now"].date().isoformat()
        self.assertEqual((await self.store.schedule_day_meta_get(day))["replan_count"], 1)
        self.assertEqual((await self.store.schedule_replan_log_recent(day))[0]["status"], "ok")


# ==================== 2. WebUI 页面高度上限（面板 30000px 硬上限） ====================

_SCROLLED = ("digest-news-box", "digest-explorations-box", "tpl-node-list", "dreams-table-wrap",
             "digest-searches-wrap")


def _life_html() -> str:
    return (PLUGIN_DIR / "webui" / "life.html").read_text(encoding="utf-8")


def _css_rule(source: str, selector: str) -> str:
    """取 `<style>` 里某个选择器规则块的声明文本（不含选择器与花括号）。"""
    style = source.split("</style>", 1)[0]
    match = re.search(r"(?<![\w.-])" + re.escape(selector) + r"\s*\{([^}]*)\}", style)
    assert match, f"未找到 CSS 规则 {selector}"
    return match.group(1)


class V1280PageHeightContractTests(unittest.TestCase):
    """面板对 document 布局的自定义页面有 30000px 硬上限（超过即停掉页面）。
    所有承载存储/模型长文本的容器必须内部滚动，且上限只允许固定像素：
    vh 会引用 iframe 自身视口高度（= 内容高度），形成正反馈抖动。"""

    def test_reader_body_scrolls_inside_fixed_pixel_box(self):
        declarations = _css_rule(_life_html(), ".ml-reader-body")
        self.assertRegex(declarations, r"max-height:\s*\d+px")
        self.assertRegex(declarations, r"overflow-y:\s*auto")

    def test_scroll_utility_uses_fixed_pixels_only(self):
        declarations = _css_rule(_life_html(), ".ml-scroll")
        self.assertRegex(declarations, r"max-height:\s*\d+px")
        self.assertRegex(declarations, r"overflow-y:\s*auto")
        self.assertNotRegex(declarations, r"\d\s*(vh|vw|dvh|svh|lvh|%)")

    def test_every_long_text_container_scrolls(self):
        source = _life_html()
        # 拼接全文容器：必须由 .ml-reader-body（自带内部滚动）承载。
        for element_id in ("diary-full-text", "shelf-full-text", "digest-news-fulltext", "digest-exp-fulltext"):
            with self.subTest(element=element_id):
                tag = re.search(r'<div[^>]*\bid="' + element_id + r'"[^>]*>', source)
                self.assertIsNotNone(tag, f"缺少 #{element_id}")
                self.assertIn("ml-reader-body", tag.group(0))
        # 列表/表格容器：必须挂 .ml-scroll。
        for element_id in _SCROLLED:
            with self.subTest(element=element_id):
                tag = re.search(r'<div[^>]*\bid="' + element_id + r'"[^>]*>', source)
                self.assertIsNotNone(tag, f"缺少 #{element_id}")
                self.assertRegex(tag.group(0), r'class="[^"]*\bml-scroll\b[^"]*"')

    def test_scroll_caps_stay_far_below_host_limit(self):
        source = _life_html()
        caps = [int(value) for value in re.findall(r"max-height:\s*(\d+)px", source.split("</style>", 1)[0])]
        self.assertTrue(caps)
        # 单个滚动容器的上限远低于 30000px：多个容器叠加后页面也不可能触顶。
        self.assertLessEqual(max(caps), 1000, "滚动容器上限应为 ≤1000px 的固定像素")

    def test_load_more_keeps_reading_position(self):
        """「加载后续」追加后滚动位置锚到新内容起点，否则每次追加都跳回顶部。"""
        source = _life_html()
        self.assertIn("function readerScrollAnchor(", source)
        self.assertIn("applyReaderScrollAnchor(", source.replace("function applyReaderScrollAnchor(", ""))


# ==================== 3. Issue #36：模型失败不得归档兜底稿 ====================

_TZ = timezone(timedelta(hours=8))
_OUTLINE = {"title": "模型标题", "premise": "模型前提", "sections": ["起", "承"], "privacy": "private"}
_REVIEW_OK = {"accepted": True, "review_notes": "通过", "revised_content": "", "summary": "本章摘要"}


class _PickyLLM:
    """创作三类任务都"可用"的模型替身：按任务名指定失败方式（模拟超时/空响应）。

    与真实 LLMService.generate_json 同语义：调用方带 raise_on_failure 才抛 RuntimeError，
    否则返回调用方给的 fallback。fail_kind="body" → 正文返回空串。
    """

    def __init__(self, fail_kind: str = "", body: str = "模型写出的正文。") -> None:
        self.fail_kind = fail_kind
        self.body = body
        self.body_calls = 0

    def task_available(self, kind):
        return kind in {"creation_outline", "creation_body", "creation_review"}

    def task_for(self, kind):
        return kind

    async def generate_json(self, prompt, system, fallback, **kwargs):
        # 任务名形如 creation_outline / creation_review，这里按去掉前缀的短名比对。
        kind = str(kwargs.get("task_kind") or "").removeprefix("creation_")
        if kind == "outline" and self.fail_kind == "empty_json":return {}
        if kind == self.fail_kind:
            if kwargs.get("raise_on_failure"):
                raise RuntimeError("LLM 调用失败或返回为空")
            return fallback
        return dict(_OUTLINE) if kind == "outline" else dict(_REVIEW_OK)

    async def generate(self, prompt, system, **kwargs):
        self.body_calls += 1
        return "" if self.fail_kind == "body" else self.body


class _OfflineLLM:
    """无模型模式：任何任务都不可用。"""

    def task_available(self, kind):
        return False

    def task_for(self, kind):
        return kind


class V1280CreationModelFailureTests(unittest.IsolatedAsyncioTestCase):
    """Issue #36：任务可用却超时/空响应 ≠ 无模型占位。前者按失败处理——绝不把兜底模板归档成终稿。"""

    async def asyncSetUp(self):
        from Mai_life.config import MaiLifeSettings
        from Mai_life.core.storage import LifeStore

        if __package__:
            from .support import RecordingLogger
        else:
            from support import RecordingLogger
        self.logger = RecordingLogger()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name)
        await self.store.initialize()
        self.config = MaiLifeSettings()
        self.config.creation.enabled = True
        self.config.creation.plaintext_storage_acknowledged = True
        self.config.creation.continuation_enabled = False  # 只测开新书路径
        self.now = datetime(2026, 12, 6, 16, 0, tzinfo=_TZ)

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    def _rows(self, query: str, *params) -> list:
        return self.store.conn.execute(query, params).fetchall()

    async def _inspiration(self, index: int = 0) -> str:
        inspire_id = f"inspiration-{index}"
        await self.store.add_creation_inspiration({
            "id": inspire_id, "source_kind": "life", "source_ref": f"ref-{index}",
            "prompt_digest": "最近生活里留下的一点安静灵感", "privacy_ceiling": "private",
            "score": 0.8, "created_at": self.now.timestamp(), "expires_at": self.now.timestamp() + 86400,
        })
        return inspire_id

    def _service(self, llm):
        from Mai_life.creation.creation_service import CreationService
        return CreationService(SimpleNamespace(), self.store, self.config, llm, self.logger)

    def _inspiration_status(self, inspire_id: str) -> str:
        return str(self._rows("SELECT status FROM creation_inspirations WHERE id=?", inspire_id)[0][0])

    async def _tick(self, service, when=None, force=True):
        return await service.tick(when or self.now, "人格", await self.store.get_state(),
                                  {"current": {"kind": "leisure"}}, force=force)

    async def test_empty_body_is_retried_once_then_fails_without_archiving(self):
        llm = _PickyLLM(fail_kind="body")
        service = self._service(llm)
        inspire_id = await self._inspiration()
        result = await self._tick(service)
        self.assertEqual(result["status"], "failed")
        self.assertIn("正文", result["error"])
        self.assertEqual(llm.body_calls, 2, "空响应应立即重试一次")
        # 正文阶段失败时连草稿修订都不落：没有 final 终稿、文档不是 archived、当日额度没花、没有分享契机。
        self.assertEqual([row[0] for row in self._rows("SELECT stage FROM bookshelf_revisions")], ["outline"])
        self.assertEqual([row[0] for row in self._rows("SELECT status FROM bookshelf_documents")], ["failed"])
        start = self.now.replace(hour=0, minute=0)
        self.assertEqual(await self.store.archived_work_count(start.timestamp(), (start + timedelta(days=1)).timestamp()), 0)
        topics = [str(item.get("topic") or "") for item in await self.store.active_opportunities(self.now.timestamp())]
        self.assertFalse(any("刚写完" in topic for topic in topics), topics)
        # 运行流水留下失败原因；灵感退回队列而不是被一次超时烧掉。
        runs = self._rows("SELECT status,error_summary FROM creation_runs")
        self.assertEqual([row[0] for row in runs], ["failed"])
        self.assertIn("正文", runs[0][1])
        self.assertEqual(self._inspiration_status(inspire_id), "pending")

    async def test_background_patrol_waits_out_the_cooldown(self):
        llm = _PickyLLM(fail_kind="body")
        service = self._service(llm)
        await self._inspiration()
        self.assertEqual((await self._tick(service))["status"], "failed")
        self.assertEqual(llm.body_calls, 2)
        # 冷却期内的后台巡检不再尝试（省 token）；冷却结束后自动重试。
        cooled = await self._tick(service, when=self.now + timedelta(minutes=1), force=False)
        self.assertEqual(cooled["status"], "model_cooldown")
        self.assertEqual(llm.body_calls, 2)
        later = await self._tick(service, when=self.now + timedelta(minutes=61), force=False)
        self.assertEqual(later["status"], "failed")
        self.assertEqual(llm.body_calls, 4)
        # 管理员「立即创作」是显式意图：不受冷却限制。
        manual = await self._tick(service, when=self.now + timedelta(minutes=62), force=True)
        self.assertEqual(manual["status"], "failed")
        self.assertEqual(llm.body_calls, 6)

    async def test_repeated_failures_give_up_that_inspiration(self):
        llm = _PickyLLM(fail_kind="body")
        service = self._service(llm)
        inspire_id = await self._inspiration()
        for minute in (0, 1, 2):
            self.assertEqual((await self._tick(service, when=self.now + timedelta(minutes=minute)))["status"], "failed")
        self.assertEqual(self._inspiration_status(inspire_id), "failed")
        self.assertEqual((await self._tick(service, when=self.now + timedelta(minutes=3)))["status"], "no_inspiration")
        self.assertEqual(llm.body_calls, 6, "放弃之后不再调用模型")

    async def test_outline_failure_aborts_before_any_document_is_created(self):
        llm = _PickyLLM(fail_kind="outline")
        service = self._service(llm)
        inspire_id = await self._inspiration()
        result = await self._tick(service)
        self.assertEqual(result["status"], "failed")
        self.assertIn("提纲", result["error"])
        self.assertEqual(self._rows("SELECT COUNT(*) FROM bookshelf_documents")[0][0], 0)
        self.assertEqual(llm.body_calls, 0)
        self.assertEqual(self._inspiration_status(inspire_id), "pending")
        runs = self._rows("SELECT document_id,status,error_summary FROM creation_runs WHERE inspiration_id=?", inspire_id)
        self.assertEqual([(r[0], r[1]) for r in runs], [("", "failed")])
        self.assertIn("提纲", runs[0][2])

    async def test_json_without_outline_fails_before_body_or_archive(self):
        llm = _PickyLLM(fail_kind="empty_json")
        await self._inspiration()
        result = await self._tick(self._service(llm))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(llm.body_calls, 0)
        self.assertEqual(self._rows("SELECT COUNT(*) FROM bookshelf_documents")[0][0], 0)

    async def test_review_failure_still_archives_the_model_body(self):
        """审校只是润色：正文确为模型产物时，审校失败按本地规则放行（行为不变）。"""
        llm = _PickyLLM(fail_kind="review")
        await self._inspiration()
        result = await self._tick(self._service(llm))
        self.assertEqual(result["status"], "archived")
        document = await self.store.get_bookshelf_document(result["document_id"], allow_private=True)
        self.assertEqual(document["content"], "模型写出的正文。")

    async def test_no_model_placeholder_mode_is_unchanged(self):
        """无模型模式（任务不可用）继续产出占位作品——这是有意保留的降级设计，不在 Issue #36 的修复范围。"""
        await self._inspiration()
        result = await self._tick(self._service(_OfflineLLM()))
        self.assertEqual(result["status"], "archived")
        document = await self.store.get_bookshelf_document(result["document_id"], allow_private=True)
        self.assertTrue(document["content"])


class _CapCtx:
    """LLMService 的宿主替身：区分限时通道 call_capability 与普通通道 ctx.llm.generate。"""

    def __init__(self):
        self.llm = self
        self.cap_calls: list[tuple] = []
        self.plain_calls: list[dict] = []

    async def generate(self, **kwargs):
        self.plain_calls.append(kwargs)
        return {"success": True, "response": "正文"}

    async def call_capability(self, name, **kwargs):
        self.cap_calls.append((name, kwargs))
        return {"success": True, "response": "正文"}


class V1280RpcTimeoutScopeTests(unittest.IsolatedAsyncioTestCase):
    """Issue #36：llm_rpc_timeout_ms 的放宽范围覆盖创作三类任务（长文续写同样会撞 30 秒上限）。"""

    async def _generate(self, timeout_ms: int, task_kind: str):
        from Mai_life.config import MaiLifeSettings
        from Mai_life.core.llm_service import LLMService
        config = MaiLifeSettings()
        config.models.llm_rpc_timeout_ms = timeout_ms
        ctx = _CapCtx()
        text = await LLMService(ctx, config).generate("提示词", "系统提示", task_kind=task_kind, request_type=task_kind)
        return ctx, text

    async def test_creation_tasks_use_relaxed_rpc_timeout(self):
        for kind in ("creation_outline", "creation_body", "creation_review", "schedule", "scene_detail"):
            with self.subTest(task=kind):
                ctx, text = await self._generate(300000, kind)
                self.assertEqual(text, "正文")
                self.assertEqual([call[0] for call in ctx.cap_calls], ["llm.generate"])
                self.assertEqual(ctx.cap_calls[0][1]["timeout_ms"], 300000)
                self.assertEqual(ctx.plain_calls, [])

    async def test_other_tasks_keep_host_default_timeout(self):
        ctx, _ = await self._generate(300000, "relevance")
        self.assertEqual(ctx.cap_calls, [])
        self.assertEqual(len(ctx.plain_calls), 1)
        self.assertNotIn("timeout_ms", ctx.plain_calls[0])

    async def test_zero_timeout_means_host_default_for_everything(self):
        ctx, _ = await self._generate(0, "creation_body")
        self.assertEqual(ctx.cap_calls, [])
        self.assertEqual(len(ctx.plain_calls), 1)


class V1280CreateNowCommandTests(unittest.IsolatedAsyncioTestCase):
    """放宽创作 RPC 超时后，/麦麦立即创作 不能再同步等完整流水线（命令自身有 RPC 预算）。"""

    def test_create_now_command_dispatches_background_job(self):
        source = ast.unparse(_method("cmd_create_now"))
        self.assertNotIn("await self._creation.tick(", source)
        self.assertIn("_create_now_job", source)

    async def test_create_now_job_reports_pipeline_result(self):
        if __package__:
            from .support import RecordingLogger
        else:
            from support import RecordingLogger
        from Mai_life.plugin import MaiLifePlugin, _creation_result_text

        plugin = MaiLifePlugin()
        plugin._set_context(SimpleNamespace(logger=RecordingLogger()))
        sent: list[str] = []

        async def send(kwargs, text):
            sent.append(text)
            return True, text, 0

        async def tick(*args, **kwargs):
            return {"status": "archived", "title": "测试作品", "privacy": "private"}

        plugin._send_command = send
        plugin._creation = SimpleNamespace(tick=tick)
        plugin._store = SimpleNamespace(get_state=lambda: _async({}))
        plugin._schedule = SimpleNamespace(context=lambda now: _async({"current": None}))
        plugin._env = SimpleNamespace(now=lambda: datetime(2026, 12, 6, 16, 0, tzinfo=_TZ))
        await plugin._create_now_job({"user_id": "1"}, plugin._env.now())
        self.assertEqual(sent, [_creation_result_text({"status": "archived", "title": "测试作品", "privacy": "private"})])
        self.assertTrue(sent[0].startswith("已创作并归档《测试作品》"))

    def test_cooldown_status_has_user_text(self):
        from Mai_life.plugin import _creation_result_text
        text = _creation_result_text({"status": "model_cooldown"})
        self.assertTrue(text and "model_cooldown" not in text, text)


async def _async(value):
    return value


if __name__ == "__main__":
    unittest.main()
