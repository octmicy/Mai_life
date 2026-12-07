"""v1.28.0 功能回归：Issue #39 位置接口与麦麦衣橱联动。

防卡死硬约束（同 test_import_features.py）：
- 纯逻辑用同步 TestCase，不起事件循环；接口/联动用 IsolatedAsyncioTestCase + 真插件实例 + 配置模型，
  **不 on_load、不 build_plugin**（不建库、不启后台循环），宿主用替身；
- 零 sleep、零后台循环、零子进程/线程、零真实 RPC/网络；fixture 全内存且 ≤64KB。
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TZ8 = timezone(timedelta(hours=8))
_NOW = datetime(2026, 12, 6, 16, 5, tzinfo=_TZ8)
WARDROBE = "github.nethielchou.mai-wardrobe"
DRAWPIC = "maimai-drawpic-plugin"


def _bare_plugin(**overrides):
    """真插件实例 + 配置模型；不 on_load（不建库、不启后台循环）。"""
    from Mai_life.config import MaiLifeSettings
    from Mai_life.plugin import MaiLifePlugin

    config = MaiLifeSettings.model_validate(overrides) if overrides else MaiLifeSettings()
    plugin = MaiLifePlugin()
    plugin.set_plugin_config(config.model_dump(mode="python"))
    if __package__:
        from .support import RecordingLogger
    else:
        from support import RecordingLogger
    plugin._set_context(SimpleNamespace(logger=RecordingLogger()))
    plugin._env = SimpleNamespace(now=lambda: _NOW)
    return plugin


def _host(plugins=(), outfit=None, raise_exc=None):
    """宿主替身：component.list_loaded_plugins 与 api.call，记录跨插件调用。"""
    if __package__:
        from .support import RecordingLogger
    else:
        from support import RecordingLogger
    calls: list[str] = []

    async def list_loaded_plugins():
        return list(plugins)

    async def call(name, **kwargs):
        calls.append(name)
        if raise_exc is not None:
            raise raise_exc
        return outfit

    ctx = SimpleNamespace(logger=RecordingLogger(),
                          component=SimpleNamespace(list_loaded_plugins=list_loaded_plugins),
                          api=SimpleNamespace(call=call))
    ctx.calls = calls
    return ctx


# ==================== 1. get_location：只读位置接口 ====================


class V1280LocationApiTests(unittest.IsolatedAsyncioTestCase):
    """Issue #39：麦麦衣橱等联动插件按插件 ID 读取时区与城市；默认开放，可一键关闭。"""

    async def test_location_is_shared_by_default(self):
        plugin = _bare_plugin()
        result = await plugin.api_get_location()
        self.assertEqual(result, {"success": True, "error": None, "data": {
            "timezone": "Asia/Shanghai", "utc_offset": "+08:00", "city": "Shanghai",
            "resolved_name": "", "latitude": None, "longitude": None,
            "local_date": "2026-12-06", "local_time": "16:05"}})

    async def test_location_is_hidden_when_sharing_is_disabled(self):
        plugin = _bare_plugin(linkage={"share_location": False})
        result = await plugin.api_get_location()
        self.assertEqual(result, {"success": False, "error": "location_sharing_disabled", "data": None})

    async def test_custom_city_carries_resolved_weather_coordinates(self):
        from Mai_life.core.storage import LifeStore

        plugin = _bare_plugin(environment={"city": "杭州", "timezone": "Asia/Tokyo"})
        # 同一瞬间 UTC 仍是 6 日，东京已是 7 日。时钟与配置时区保持一致。
        instant = datetime(2026, 12, 6, 15, 5, tzinfo=timezone.utc)
        plugin._env = SimpleNamespace(now=lambda: instant.astimezone(plugin._schedule_tz()))
        tmp = tempfile.TemporaryDirectory()
        store = LifeStore(tmp.name)
        await store.initialize()
        try:
            await store.save_weather({"location_name": "杭州市", "latitude": 30.27, "longitude": 120.16,
                                      "fetched_at": 1.0, "description": "晴"})
            plugin._store = store
            data = (await plugin.api_get_location())["data"]
        finally:
            await store.close()
            tmp.cleanup()
        self.assertEqual((data["city"], data["resolved_name"], data["latitude"], data["longitude"]),
                         ("杭州", "杭州市", 30.27, 120.16))
        self.assertEqual((data["timezone"], data["utc_offset"], data["local_date"], data["local_time"]),
                         ("Asia/Tokyo", "+09:00", "2026-12-07", "00:05"))

    def test_location_api_is_declared_public(self):
        component, = [c for c in _bare_plugin().get_components() if c["type"] == "API" and c["name"] == "get_location"]
        self.assertIs(component["metadata"]["public"], True)
        self.assertEqual(component["metadata"]["version"], "1")


# ==================== 2. 衣橱穿搭 → 生图提示词 ====================


class V1280WardrobeSummaryTests(unittest.TestCase):
    """衣橱 v0.4.5 的业务信封是 success/result；只读取可用的公开穿搭，不兜底到自由文本。"""

    def test_unstructured_summary_is_never_a_public_outfit(self):
        from Mai_life.plugin import _wardrobe_outfit_summary
        for payload in ({"summary": "手记"}, {"success": True, "data": {"summary": "手记"}},
                        {"success": True, "result": {"available": True, "reason": "手记", "items": []}}):
            self.assertEqual(_wardrobe_outfit_summary(payload), "")

    def test_public_item_names_are_joined_in_order(self):
        from Mai_life.plugin import _wardrobe_outfit_summary
        self.assertEqual(_wardrobe_outfit_summary({"success": True, "result": {"available": True,
            "items": [{"slot": "top", "name": "米白高领毛衣"}, {"slot": "shoes", "name": " 白色板鞋 "}, "杂物"]}}),
            "米白高领毛衣、白色板鞋")

    def test_failure_and_empty_payloads_are_blank(self):
        from Mai_life.plugin import _wardrobe_outfit_summary
        for payload in (None, "x", [], {"success": False, "error": "x"}, {"success": True, "data": None},
                        {"success": True, "data": {}}, {"success": True, "data": {"summary": "   "}}):
            with self.subTest(payload=payload):
                self.assertEqual(_wardrobe_outfit_summary(payload), "")

    def test_v045_public_view_supplies_visuals_not_private_fields(self):
        from Mai_life.plugin import _wardrobe_outfit_summary
        payload = {"success": True, "result": {"date": "2026-12-07", "available": True,
            "items": [{"slot": "onepiece", "name": "交领长裙", "color": "竹青", "hex": "#6f8f6a",
                       "detail": "不使用的细节"}, {"slot": "base", "name": "私密层"}],
            "styling": {"hair": "白丝带挽发", "makeup": "淡绯唇色"},
            "palette": ["#6f8f6a", "#e8eef0"], "reason": "私密手记"}}
        note = _wardrobe_outfit_summary(payload)
        for term in ("交领长裙", "竹青", "#6f8f6a", "白丝带挽发", "淡绯唇色", "#e8eef0"):
            self.assertIn(term, note)
        for term in ("私密层", "不使用的细节", "私密手记"):
            self.assertNotIn(term, note)
        self.assertLessEqual(len(note), 200)
        payload["result"]["available"] = False
        self.assertEqual(_wardrobe_outfit_summary(payload), "", "不可用时即使带了旧字段也不能注入")

    def test_summary_is_capped_for_prompt_budget(self):
        from Mai_life.plugin import _wardrobe_outfit_summary
        item = {"slot": "outer", "name": "衣" * 500}
        self.assertEqual(_wardrobe_outfit_summary({"success": True, "result": {"available": True, "items": [item]}}),
                         "衣" * 200)


class V1280WardrobeLinkageTests(unittest.IsolatedAsyncioTestCase):
    """Issue #39：衣橱已加载且联动开启时读其公开接口；任何一步不满足都静默降级为"无穿搭"。"""

    async def test_linkage_check_detects_both_plugins(self):
        plugin = _bare_plugin()
        plugin._set_context(_host(plugins=[DRAWPIC, WARDROBE]))
        self.assertTrue(await plugin._check_drawpic())
        self.assertIs(plugin._wardrobe_loaded, True)
        plugin._set_context(_host(plugins=[DRAWPIC]))
        await plugin._check_drawpic()
        self.assertIs(plugin._wardrobe_loaded, False)

    async def test_outfit_text_reads_wardrobe_public_api_and_caches(self):
        plugin = _bare_plugin(linkage={"wardrobe_enabled": True})
        plugin._wardrobe_loaded = True
        ctx = _host(outfit={"success": True, "result": {"available": True, "items": [
            {"slot": "top", "name": "米白高领毛衣"}, {"slot": "bottom", "name": "深灰直筒裤"}]}})
        plugin._set_context(ctx)
        with patch("Mai_life.plugin.time.time", return_value=1000.0):
            first = await plugin._wardrobe_outfit_text()
            second = await plugin._wardrobe_outfit_text()
        self.assertEqual((first, second), ("米白高领毛衣、深灰直筒裤",) * 2)
        self.assertEqual(ctx.calls, [WARDROBE + ".get_today_outfit"], "缓存命中期内只调一次")

    async def test_outfit_cache_expires_after_ttl(self):
        plugin = _bare_plugin(linkage={"wardrobe_enabled": True})
        plugin._wardrobe_loaded = True
        ctx = _host(outfit={"success": True, "result": {"available": True, "items": [
            {"slot": "outer", "name": "驼色大衣"}]}})
        plugin._set_context(ctx)
        with patch("Mai_life.plugin.time.time", return_value=1000.0):
            await plugin._wardrobe_outfit_text()
        with patch("Mai_life.plugin.time.time", return_value=1000.0 + 301.0):
            self.assertEqual(await plugin._wardrobe_outfit_text(), "驼色大衣")
        self.assertEqual(len(ctx.calls), 2)

    async def test_outfit_is_blank_when_disabled_unloaded_or_failing(self):
        async def run(*, enabled=True, loaded=True, outfit=None, exc=None):
            plugin = _bare_plugin(linkage={"wardrobe_enabled": enabled})
            plugin._wardrobe_loaded = loaded
            ctx = _host(outfit=outfit, raise_exc=exc)
            plugin._set_context(ctx)
            return ctx, await plugin._wardrobe_outfit_text()

        ok_outfit = {"summary": "x"}
        cases = {
            "disabled": dict(enabled=False, outfit=ok_outfit),
            "not loaded": dict(loaded=False, outfit=ok_outfit),
            "api missing": dict(exc=RuntimeError("API not found")),
            "api rejected": dict(outfit={"success": False, "error": "not decided"}),
            "nothing decided": dict(outfit={"success": True, "data": None}),
        }
        for label, kwargs in cases.items():
            with self.subTest(case=label):
                ctx, text = await run(**kwargs)
                self.assertEqual(text, "")
                if label in {"disabled", "not loaded"}:
                    self.assertEqual(ctx.calls, [], "联动未开启或衣橱未加载时不发起跨插件调用")

    async def test_ref_turn_injects_outfit_only_when_linkage_is_active(self):
        plugin = _bare_plugin(linkage={"wardrobe_enabled": True})
        plugin._wardrobe_loaded = True
        seen: list[dict] = []

        async def outfit_text(force=False):
            return "米白高领毛衣"

        async def submit(session, payload, day):
            seen.append(payload)
            return False

        plugin._wardrobe_outfit_text = outfit_text
        plugin._submit_persona_ref_draw = submit
        plugin._persona_ref_request = {}
        payload = {"state": {}, "user": {"user_id": "1"}}
        await plugin._submit_persona_ref_for_turn("s1", payload, "2026-12-06", {})
        self.assertEqual(seen[-1]["outfit"], "米白高领毛衣")
        self.assertNotIn("outfit", payload, "不得改写供 Planner 复用的 payload")
        plugin.config.linkage.wardrobe_enabled = False
        await plugin._submit_persona_ref_for_turn("s2", payload, "2026-12-06", {})
        self.assertNotIn("outfit", seen[-1])

    async def test_ref_draw_prompt_mentions_outfit_only_when_present(self):
        from Mai_life.plugin import MaiLifePlugin
        submit = MaiLifePlugin._submit_persona_ref_draw
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "ref.png").write_bytes(b"fixture-image")
            for outfit, expected in (("米白高领毛衣", "今天的穿着：米白高领毛衣。"), ("", None)):
                with self.subTest(outfit=outfit):
                    api = SimpleNamespace()
                    calls: list[dict] = []

                    async def call(name, **kwargs):
                        calls.append(kwargs)
                        return {"accepted": True, "task_id": "t", "status": "pending"}

                    api.call = call
                    plugin = SimpleNamespace(
                        _load_persona_refs=lambda: ([{"file": "ref.png"}], root),
                        PERSONA_REF_MAX=3, PERSONA_REF_MAX_BYTES=1024, _bot_name="Fixture",
                        _persona_ref_fail={}, _persona_ref_request={},
                        ctx=SimpleNamespace(api=api, logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)),
                    )
                    payload = {"state": {"current_activity": "看书"}, "outfit": outfit}
                    await submit(plugin, "fixture-session", payload, "2026-12-06")
                    prompt = calls[0]["prompt"]
                    if expected:
                        self.assertIn(expected, prompt)
                    else:
                        self.assertNotIn("穿着", prompt)

    def test_text_guided_note_mentions_cached_outfit(self):
        plugin = _bare_plugin(linkage={"drawpic_enabled": True, "wardrobe_enabled": True})
        plugin._drawpic_loaded = True

        def note_for(user_id):
            # 每个用户独立冷却：换 user_id 才能拿到第二条引导，否则会被 12 小时状态通道冷却吞掉。
            payload = {"state": {"current_activity": "看书", "current_location": "窗边", "mood_valence": 0.2},
                       "weather": {}, "environment": {}, "context": {"current": {"kind": "leisure"}},
                       "user": {"user_id": user_id}, "bedtime": ""}
            return plugin._moment_guide_note(f"s-{user_id}", payload, None, False, {"tool_definitions": [{"name": "draw"}]})

        plugin._wardrobe_loaded = True
        plugin._wardrobe_outfit = (9e12, "米白高领毛衣")
        self.assertIn("今日穿着：米白高领毛衣", note_for("1"))
        # 缓存还在有效期内，关掉联动或卸载衣橱后也不应继续注入。
        for user_id, enabled, loaded in (("3", False, True), ("4", True, False)):
            with self.subTest(enabled=enabled, loaded=loaded):
                plugin.config.linkage.wardrobe_enabled = enabled
                plugin._wardrobe_loaded = loaded
                note = note_for(user_id)
                self.assertTrue(note)
                self.assertNotIn("今日穿着", note)
        plugin._wardrobe_loaded = True
        plugin._wardrobe_outfit = (0.0, "")
        blank = note_for("2")
        self.assertTrue(blank, "无穿搭时引导照常生成")
        self.assertNotIn("穿着", blank)


if __name__ == "__main__":
    unittest.main()
