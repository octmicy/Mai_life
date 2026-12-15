"""v1.29.0 离线回归：#41/#42/#43/#44/#45/#46。

约束：单进程、无真实模型/网络/宿主/浏览器/线程；不 build_plugin、不 on_load；
所有服务用临时 LifeStore 与脚本模型；页面只做静态结构断言，几何复验另行人工执行。
"""
from __future__ import annotations

import copy
import re
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

from Mai_life.config import MaiLifeSettings
from Mai_life.core.storage import LifeStore, topic_key
from Mai_life.information.information_service import InformationService
from Mai_life.life.continuity import ContinuityService
from Mai_life.life.schedule_service import (
    ScheduleService, _scene_has_user_claim, _shareability_number, _shareability_problem,
)
from Mai_life.messaging.prompt_builder import PromptBuilder

PLUGIN_DIR = Path(__file__).parents[1]
TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=TZ)


class DummyLogger:
    def __init__(self): self.messages = []
    def __getattr__(self, name): return lambda *args, **kwargs: self.messages.append(" ".join(str(item) for item in args))


class ScriptLLM:
    """按脚本返回结果的模型替身；Exception 表示调用失败，None 表示空响应。"""
    def __init__(self, script, tasks=("schedule", "scene_detail", "continuity")):
        self.script = list(script); self.tasks = set(tasks); self.calls = 0; self.prompts = []
    def task_available(self, kind): return kind in self.tasks
    def task_for(self, kind): return "planner"
    async def generate_json(self, prompt, system, fallback=None, max_tokens=0, **kwargs):
        self.calls += 1; self.prompts.append(str(prompt))
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception): raise item
            return item
        return fallback
    async def generate_json_retry(self, prompt, system, fallback=None, max_tokens=0, **kwargs):
        self.prompts.append(str(prompt))
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception): raise item
            return item
        return fallback


def _valid_framework():
    return [
        {"start": "00:00", "end": "08:00", "kind": "sleep", "summary": "一夜沉睡", "location": "卧室", "energy_load": 8, "shareability": 0.05},
        {"start": "08:00", "end": "09:00", "kind": "meal", "summary": "慢慢吃早餐", "location": "厨房", "energy_load": -1, "shareability": 0.25},
        {"start": "09:00", "end": "12:00", "kind": "work", "summary": "整理手头的工作", "location": "书桌前", "energy_load": -4, "shareability": 0.3},
        {"start": "12:00", "end": "13:00", "kind": "meal", "summary": "煮一碗面", "location": "厨房", "energy_load": -1, "shareability": 0.4},
        {"start": "13:00", "end": "18:00", "kind": "study", "summary": "看一本旧书", "location": "客厅", "energy_load": -3, "shareability": 0.5},
        {"start": "18:00", "end": "19:00", "kind": "meal", "summary": "做晚饭", "location": "厨房", "energy_load": -1, "shareability": 0.35},
        {"start": "19:00", "end": "23:00", "kind": "leisure", "summary": "拼一会儿拼图", "location": "客厅", "energy_load": -2, "shareability": 0.6},
        {"start": "23:00", "end": "24:00", "kind": "sleep", "summary": "准备睡觉", "location": "卧室", "energy_load": 1, "shareability": 0.05},
    ]


def _service(store, llm=None):
    service = ScheduleService(store, MaiLifeSettings(), llm or ScriptLLM([]), str(PLUGIN_DIR), DummyLogger())
    service.retry_attempts = 3
    service.retry_backoff = (0, 0)
    return service


class V1290ShareabilityTests(unittest.TestCase):
    def test_bool_and_invalid_values_are_not_coerced(self):
        self.assertEqual(_shareability_number(True, 0.3), 0.3)
        self.assertEqual(_shareability_number(False, 0.3), 0.3)
        self.assertEqual(_shareability_number("bad", 0.3), 0.3)
        self.assertEqual(_shareability_number(0, 0.3), 0.0)

    def test_gradient_gate_rejects_bool_and_default_columns(self):
        bools = [{"shareability": True} for _ in range(3)]
        ones = [{"shareability": 0.0}, {"shareability": 1.0}, {"shareability": 1.0}]
        defaults = [{"shareability": 0.3} for _ in range(5)]
        mixed = [{"shareability": 0.0}, {"shareability": 0.2}, {"shareability": 0.0}]
        self.assertIn("布尔", _shareability_problem(bools))
        self.assertIn("0/1", _shareability_problem(ones))
        self.assertIn("默认值", _shareability_problem(defaults))
        self.assertEqual(_shareability_problem(mixed), "")

    def test_zero_shareability_survives_validate(self):
        service = ScheduleService.__new__(ScheduleService)
        node = dict(_valid_framework()[2], shareability=0.0)
        cleaned = service._validate("2026-12-15", [node], require_daily_minimum=False)
        self.assertEqual(cleaned[0]["shareability"], 0.0)


class V1290ShareabilityScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_bool_is_retried_then_fallback(self):
        tmp = tempfile.TemporaryDirectory(); store = LifeStore(tmp.name); await store.initialize()
        try:
            raw = [dict(node, shareability=True) for node in _valid_framework()]
            llm = ScriptLLM([copy.deepcopy(raw) for _ in range(3)], tasks=("schedule",))
            service = _service(store, llm)
            nodes = await service.ensure_day(NOW, "学生", "晴", force=True)
            self.assertEqual(llm.calls, 3)
            self.assertGreater(len({node["shareability"] for node in nodes}), 1,
                               "bool 塌缩后应回落带梯度的模板，而不是落全 1.0")
        finally:
            await store.close(); tmp.cleanup()

    async def test_all_default_is_retried_then_fallback(self):
        tmp = tempfile.TemporaryDirectory(); store = LifeStore(tmp.name); await store.initialize()
        try:
            raw = [dict(node, shareability=0.3) for node in _valid_framework()]
            llm = ScriptLLM([copy.deepcopy(raw) for _ in range(3)], tasks=("schedule",))
            service = _service(store, llm)
            nodes = await service.ensure_day(NOW, "学生", "晴", force=True)
            self.assertEqual(llm.calls, 3)
            self.assertGreater(len({node["shareability"] for node in nodes}), 1)
        finally:
            await store.close(); tmp.cleanup()

    async def test_both_prompts_define_shareability(self):
        tmp = tempfile.TemporaryDirectory(); store = LifeStore(tmp.name); await store.initialize()
        try:
            llm = ScriptLLM([], tasks=("schedule",))
            service = _service(store, llm)
            await service.ensure_day(NOW, "学生", "晴", force=True)
            self.assertIn("shareability 是 0~1 的连续小数", llm.prompts[0])
            await store.replace_framework("2026-12-15", service._validate("2026-12-15", _valid_framework()))
            replan_llm = ScriptLLM([None], tasks=("schedule",))
            replan = _service(store, replan_llm)
            replan.retry_attempts = 1
            await replan.replan_remaining(NOW, "学生", "晴", trigger="manual", reason="测试")
            self.assertIn("shareability 是 0~1 的连续小数", replan_llm.prompts[0])
        finally:
            await store.close(); tmp.cleanup()


class V1290TopicDedupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name); await self.store.initialize()
        self.now = time.time()

    async def asyncTearDown(self):
        await self.store.close(); self.tmp.cleanup()

    async def _seed(self, topic, opportunity_id="op-1", user_id="u1"):
        await self.store.add_opportunity({
            "id": opportunity_id, "framework_id": "f", "topic": topic, "motive": "分享",
            "weight": 0.9, "privacy": "normal", "expires_at": self.now + 3600,
        })
        await self.store.add_proactive_pending(
            "e-" + opportunity_id, user_id, opportunity_id, "s1", self.now, self.now + 600,
        )

    async def test_whitespace_variants_match_both_directions(self):
        await self._seed("薄荷  换盆")
        self.assertTrue(await self.store.recent_topic_delivered("u1", "薄荷 换盆", self.now - 3600))
        await self.store.add_opportunity({
            "id": "op-2", "framework_id": "f", "topic": "龟背竹 换盆",
            "motive": "分享", "weight": 0.9, "privacy": "normal", "expires_at": self.now + 3600,
        })
        await self.store.add_proactive_pending("e-op-2", "u1", "op-2", "s1", self.now, self.now + 600)
        self.assertTrue(await self.store.recent_topic_delivered("u1", "龟背竹  换盆", self.now - 3600))

    async def test_case_and_user_isolation(self):
        await self._seed("Signal@1kHz")
        self.assertTrue(await self.store.recent_topic_delivered("u1", "signal@1khz", self.now - 3600))
        self.assertFalse(await self.store.recent_topic_delivered("u2", "signal@1khz", self.now - 3600))
        self.assertEqual(topic_key("  A   B  "), "a b")


class V1290InformationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name); await self.store.initialize()
        self.config = MaiLifeSettings()
        self.config.network.enabled = True
        self.config.network.context_item_limit = 3
        self.config.network.association_threshold = 0.5
        self.config.network.topic_recommend_cooldown_minutes = 360
        self.service = InformationService(SimpleNamespace(web=None), self.store, self.config, ScriptLLM([]), DummyLogger())
        self.now = NOW.timestamp()

    async def asyncTearDown(self):
        await self.store.close(); self.tmp.cleanup()

    async def _note(self, note_id, topic, score, created_at):
        await self.store.save_exploration_note({
            "id": note_id, "topic": topic, "query": topic, "summary": topic + "的资料",
            "source_urls": [], "created_at": created_at, "relevance_score": score,
            "relevance_reason": "", "opportunity_id": "", "expires_at": self.now + 86400,
        })

    async def test_top_note_is_marked_and_cooled(self):
        await self._note("a", "月食观测", 0.9, self.now - 10)
        await self._note("b", "纸雕入门", 0.8, self.now - 5)
        first = await self.service.context(NOW, "u1")
        self.assertEqual(first["topic_pick"]["source_id"], "a")
        self.assertIn(("exploration", "a"), await self.store.information_topic_cooldowns("u1", self.now))
        second = await self.service.context(NOW, "u1")
        self.assertIsNone(second["topic_pick"], "第一名冷却时不应自动把第二名顶上")
        self.assertEqual(second["topic_candidates"], {"news": [], "explorations": []})
        self.assertTrue(any(item.get("id") == "a" for item in second["explorations"]),
                        "完整背景仍应保留冷却中的笔记")

    async def test_cooldown_expiry_allows_note_again(self):
        await self._note("a", "月食观测", 0.9, self.now - 10)
        await self.service.context(NOW, "u1")
        later = NOW + timedelta(hours=7)
        again = await self.service.context(later, "u1")
        self.assertEqual(again["topic_pick"]["source_id"], "a")

    async def test_all_cooling_candidates_produce_no_note(self):
        await self._note("a", "月食观测", 0.9, self.now - 10)
        await self.service.context(NOW, "u1")
        note = PromptBuilder().planner_lean(
            {"energy": 60}, {"role": "owner", "temperature": 40}, [], {},
            information=await self.service.context(NOW, "u1"),
        )
        self.assertNotIn("【最近想聊】", note)

    async def test_no_user_id_keeps_old_behavior(self):
        await self._note("a", "月食观测", 0.9, self.now - 10)
        data = await self.service.context(NOW)
        self.assertIsNone(data["topic_pick"])
        self.assertEqual(await self.store.information_topic_cooldowns("", self.now), set())

    async def test_zero_recommend_cooldown_allows_same_note_again(self):
        self.config.network.topic_recommend_cooldown_minutes = 0
        await self._note("a", "月食观测", 0.9, self.now - 10)
        first = await self.service.context(NOW, "u1")
        second = await self.service.context(NOW, "u1")
        self.assertEqual(first["topic_pick"]["source_id"], "a")
        self.assertEqual(second["topic_pick"]["source_id"], "a")

    async def test_topic_pick_drives_recent_topic_note(self):
        await self._note("a", "月食观测", 0.9, self.now - 10)
        data = await self.service.context(NOW, "u1")
        text = PromptBuilder().planner_lean(
            {"energy": 60}, {"role": "owner", "temperature": 40}, [], {},
            information=data,
        )
        self.assertIn("【最近想聊】", text)
        self.assertIn("月食观测", text)

    async def test_shared_event_extends_cooldown(self):
        await self.store.add_opportunity({
            "id": "op-share", "framework_id": "f", "topic": "月食观测", "motive": "分享",
            "weight": 0.9, "privacy": "normal", "expires_at": self.now + 3600,
        })
        await self.store.save_exploration_note({
            "id": "share-note", "topic": "月食观测", "query": "月食", "summary": "资料",
            "source_urls": [], "created_at": self.now, "relevance_score": 0.9,
            "relevance_reason": "", "opportunity_id": "op-share", "expires_at": self.now + 86400,
        })
        await self.store.add_proactive_pending("ev-share", "u1", "op-share", "s1", self.now, self.now + 600)
        self.assertTrue(await self.store.mark_information_topic_shared_for_event(
            "ev-share", self.now, 86400))
        self.assertIn(("exploration", "share-note"),
                      await self.store.information_topic_cooldowns("u1", self.now + 3600))
        self.assertNotIn(("exploration", "share-note"),
                         await self.store.information_topic_cooldowns("u1", self.now + 90000))


class V1290SceneGroundingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name); await self.store.initialize()
        self.node = {
            "id": "art", "day": "2026-12-15", "start_minute": 700, "end_minute": 780,
            "kind": "leisure", "summary": "整理画具", "location": "家", "energy_load": 0,
            "shareability": 0.5,
        }
        await self.store.replace_framework("2026-12-15", [self.node])

    async def asyncTearDown(self):
        await self.store.close(); self.tmp.cleanup()

    async def _expand(self, script):
        llm = ScriptLLM(script, tasks=("scene_detail",))
        service = _service(self.store, llm)
        service._personality = "喜欢画画的人"
        await service.expand_due(NOW, [self.node], {"energy": 50, "hunger": 30}, "晴")
        return await self.store.get_scene("art"), await self.store.active_opportunities(NOW.timestamp()), llm

    async def test_scene_with_user_claim_falls_back_to_safe_activity(self):
        bad = {"scene": "正在整理画具，用户昨天借走了彩铅", "opportunities": []}
        scene, opportunities, llm = await self._expand([bad, bad, bad])
        self.assertEqual(llm.calls, 3)
        self.assertNotIn("用户", scene["scene"])
        self.assertEqual(opportunities, [])

    async def test_user_claim_only_in_opportunity_is_rejected(self):
        bad = {"scene": "正在整理画具", "opportunities": [{"topic": "问用户何时归还彩铅", "motive": "关心", "weight": 0.8}]}
        scene, opportunities, _ = await self._expand([bad, bad, bad])
        self.assertEqual(scene["scene"], "正在做自己的事")
        self.assertEqual(opportunities, [])

    async def test_normal_scene_and_opportunity_are_kept(self):
        good = {"scene": "正在把颜料按冷暖色排好", "opportunities": [{"topic": "重新整理颜料", "motive": "想分享自己的画具", "weight": 0.8}]}
        scene, opportunities, llm = await self._expand([good])
        self.assertEqual(llm.calls, 1)
        self.assertIn("颜料", scene["scene"])
        self.assertEqual(len(opportunities), 1)
        self.assertEqual(opportunities[0]["topic"], "重新整理颜料")

    async def test_prompt_prioritises_self_only_and_allows_empty_opportunities(self):
        good = {"scene": "正在整理画具", "opportunities": []}
        _, _, llm = await self._expand([good])
        prompt = llm.prompts[0]
        self.assertIn("不得替主人/用户编造经历", prompt)
        self.assertIn("opportunities 返回空数组", prompt)
        self.assertIn("同事、朋友等第三方", prompt)

    def test_scene_guard_catches_owner_and_second_person(self):
        self.assertTrue(_scene_has_user_claim({"scene": "主人昨天来过"}))
        self.assertTrue(_scene_has_user_claim({"scene": "你昨天来过"}))
        self.assertFalse(_scene_has_user_claim({"scene": "同事在隔壁开会"}))

    async def test_continuity_prompt_has_denial_rule(self):
        class Store:
            async def recent_interactions(self, user_id, limit): return ["用户：我没有借过彩铅"]
            async def get_continuity(self, user_id): return {}
            async def save_continuity(self, *args): self.saved = args
        llm = ScriptLLM([{"intent": "澄清", "unresolved_topics": []}], tasks=("continuity",))
        service = ContinuityService(Store(), SimpleNamespace(context=SimpleNamespace(continuity_enabled=True, continuity_interval_minutes=0)), llm, DummyLogger())
        await service.refresh("u1", "澄清")
        self.assertIn("明确否认时，不要保留该话题", llm.prompts[0])


class V1290WebuiStaticTests(unittest.TestCase):
    def setUp(self):
        self.source = (PLUGIN_DIR / "webui" / "life.html").read_text(encoding="utf-8")

    def test_search_audit_table_scrolls(self):
        tag = re.search(r'<div[^>]*id="digest-searches-wrap"[^>]*>', self.source)
        self.assertIsNotNone(tag)
        self.assertIn("ml-scroll", tag.group(0))

    def test_import_modal_is_inside_theme_root(self):
        class Tracker(HTMLParser):
            def __init__(self):
                super().__init__(); self.depth = 0; self.root_depth = None; self.inside = False
            def handle_starttag(self, tag, attrs):
                values = dict(attrs)
                if "ml-root" in str(values.get("class") or "").split():
                    self.root_depth = self.depth
                if values.get("id") == "book-import-overlay":
                    self.inside = self.root_depth is not None and self.depth > self.root_depth
                if tag not in {"br", "img", "input", "meta", "link", "hr"}:
                    self.depth += 1
            def handle_endtag(self, tag):
                if tag not in {"br", "img", "input", "meta", "link", "hr"}:
                    self.depth -= 1
        tracker = Tracker(); tracker.feed(self.source.split("<script>", 1)[0])
        self.assertTrue(tracker.inside, "导入弹窗必须在 .ml-root 内以继承主题变量")

    def test_import_modal_positions_near_trigger(self):
        self.assertIn("function positionImportModal()", self.source)
        self.assertIn("btn-book-import", self.source)
        self.assertIn("getBoundingClientRect", self.source)
        self.assertIn("color:var(--ml-fg)", self.source)
        self.assertNotIn("max-height:90vh", self.source)

    def test_shareability_frontend_preserves_zero(self):
        self.assertIn("n.shareability ?? 0.3", self.source)
        self.assertNotIn("n.shareability || 0.3", self.source)


class V1290StorageMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_v15_table_and_defaults(self):
        tmp = tempfile.TemporaryDirectory()
        store = LifeStore(tmp.name)
        try:
            await store.initialize()
            row = store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='information_topic_state'"
            ).fetchone()
            self.assertIsNotNone(row)
            version = store.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
            self.assertEqual(int(version), 15)
            settings = MaiLifeSettings()
            self.assertEqual(settings.network.topic_recommend_cooldown_minutes, 360)
            self.assertEqual(settings.network.topic_shared_cooldown_minutes, 1440)
        finally:
            await store.close(); tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
