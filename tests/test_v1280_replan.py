"""v1.28.0 功能回归：Issue #38 今天剩余日程重排。

防卡死硬约束（同 test_import_features.py）：
- 规则/解析用同步 TestCase，不起事件循环；
- 服务与接口用 IsolatedAsyncioTestCase + tempdir LifeStore + 桩模型（离线返回节点列表）+ 真插件实例，
  **不 on_load、不 build_plugin**（不启后台循环）；重试次数钉为 1，零 sleep、零网络；
- fixture 全内存且 ≤64KB。
"""
from __future__ import annotations

import ast
import asyncio
import copy
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).parents[1]
_TZ8 = timezone(timedelta(hours=8))
_DAY = "2026-12-07"  # 周一（工作日）
_NOW = datetime(2026, 12, 7, 16, 0, tzinfo=_TZ8)


async def _async(value):
    return value


def _logger():
    if __package__:
        from .support import RecordingLogger
    else:
        from support import RecordingLogger
    return RecordingLogger()


def _node(start: int, end: int, kind: str, summary: str, node_id: str = "") -> dict:
    return {"id": node_id or f"{start}-{end}", "start_minute": start, "end_minute": end,
            "kind": kind, "summary": summary, "location": "家里", "energy_load": 0, "shareability": 0.2}


# 当天原日程（摘要刻意避开内置骨架，防止被"与模板过于相似"闸门误伤）。
_ORIGINAL_DAY = [
    {"start": "00:00", "end": "08:00", "kind": "sleep", "summary": "一夜有梦的沉睡", "location": "卧室", "energy_load": 8, "shareability": 0.05},
    {"start": "08:00", "end": "09:00", "kind": "meal", "summary": "煮了碗面当早餐", "location": "厨房", "energy_load": -1, "shareability": 0.2},
    {"start": "09:00", "end": "12:00", "kind": "work", "summary": "整理社团招新登记表", "location": "活动室", "energy_load": -4, "shareability": 0.2},
    {"start": "12:00", "end": "13:00", "kind": "meal", "summary": "去食堂二楼吃午饭", "location": "食堂", "energy_load": -1, "shareability": 0.3},
    {"start": "13:00", "end": "13:40", "kind": "nap", "summary": "趴在桌上睡了半小时", "location": "卧室", "energy_load": 3, "shareability": 0.05},
    {"start": "13:40", "end": "18:00", "kind": "study", "summary": "翻旧书练习基础记账", "location": "书桌前", "energy_load": -4, "shareability": 0.2},
    {"start": "18:00", "end": "19:00", "kind": "meal", "summary": "给自己做晚饭", "location": "厨房", "energy_load": -1, "shareability": 0.4},
    {"start": "19:00", "end": "22:30", "kind": "leisure", "summary": "打两把新出的肉鸽游戏", "location": "客厅", "energy_load": -3, "shareability": 0.4},
    {"start": "22:30", "end": "23:00", "kind": "rest", "summary": "在书桌前写今天的日记", "location": "书桌前", "energy_load": 0, "shareability": 0.1},
    {"start": "23:00", "end": "24:00", "kind": "sleep", "summary": "洗漱后钻进被窝", "location": "卧室", "energy_load": 1, "shareability": 0.05},
]

# 重排后"16:00 起"的新安排：主人到家，陪着待在家里。
_REPLAN_FROM_16 = [
    {"start": "16:00", "end": "17:30", "kind": "leisure", "summary": "陪主人窝在客厅聊天", "location": "客厅", "energy_load": -2, "shareability": 0.3},
    {"start": "17:30", "end": "18:00", "kind": "rest", "summary": "靠着沙发听歌放空", "location": "客厅", "energy_load": 1, "shareability": 0.1},
    {"start": "18:00", "end": "19:00", "kind": "meal", "summary": "和主人一起煮火锅", "location": "厨房", "energy_load": -1, "shareability": 0.5},
    {"start": "19:00", "end": "22:30", "kind": "leisure", "summary": "陪主人看一部老电影", "location": "客厅", "energy_load": -2, "shareability": 0.4},
    {"start": "22:30", "end": "23:00", "kind": "rest", "summary": "把今天的事写进日记", "location": "书桌前", "energy_load": 0, "shareability": 0.1},
    {"start": "23:00", "end": "24:00", "kind": "sleep", "summary": "道过晚安后睡觉", "location": "卧室", "energy_load": 1, "shareability": 0.05},
]

# 13:40 重排（当前节点刚开始就整段让位）时桩模型返回的新安排。
_REPLAN_FROM_1340 = [
    {"start": "13:40", "end": "15:30", "kind": "leisure", "summary": "下雨了，改成在窗边看雨听歌", "location": "客厅", "energy_load": -1, "shareability": 0.3},
    {"start": "15:30", "end": "18:00", "kind": "study", "summary": "临帖练字，顺便背几个单词", "location": "书桌前", "energy_load": -3, "shareability": 0.2},
    *_REPLAN_FROM_16[2:],
]


class _ScheduleLLM:
    """日程任务可用、其余任务不可用的桩模型：按 request_type 返回预置结果；None 表示调用失败。"""

    def __init__(self, replan_returns=None, daily_returns=None):
        self.replan_returns = replan_returns
        self.daily_returns = daily_returns
        self.calls: list[dict] = []

    def task_available(self, kind):
        return kind == "schedule"

    def task_for(self, kind):
        return kind

    async def generate_json(self, prompt, system, fallback, **kwargs):
        kind = str(kwargs.get("request_type") or "")
        self.calls.append({"type": kind, "prompt": prompt})
        result = self.replan_returns if kind == "schedule_replan" else self.daily_returns
        if result is None:
            raise RuntimeError("LLM 调用失败或返回为空")
        return copy.deepcopy(result)


# ==================== 1. 纯规则：关键词 / 天气翻转 / 判定解析 / 重排窗口 ====================


class V1280ReplanRulesTests(unittest.TestCase):
    def test_keyword_hit_finds_words_inside_a_sentence(self):
        from Mai_life.life.schedule_replan import compile_keywords, DEFAULT_REPLAN_KEYWORDS, keyword_hit
        pattern = compile_keywords(DEFAULT_REPLAN_KEYWORDS)
        self.assertEqual(keyword_hit(pattern, "今天要 加班 啦"), "加班")
        self.assertEqual(keyword_hit(pattern, "下雨了，别出门"), "下雨")
        self.assertEqual(keyword_hit(pattern, "今天天气真好"), "")
        self.assertEqual(keyword_hit(pattern, ""), "")

    def test_keywords_match_literally_and_blank_tables_fall_back_to_defaults(self):
        from Mai_life.life.schedule_replan import compile_keywords, DEFAULT_REPLAN_KEYWORDS
        default = compile_keywords(DEFAULT_REPLAN_KEYWORDS)
        # 关键词按字面量匹配：填进正则元字符也不会让整张表失效。
        literal = compile_keywords(["C++", "(", "["])
        self.assertEqual(literal.search("我会一点C++").group(0), "C++")
        self.assertEqual(literal.search("括号 ( 很奇怪").group(0), "(")
        # 空白条目被丢弃；整表为空时回退默认关键词。
        self.assertEqual(compile_keywords(["", "  ", None]).pattern, default.pattern)
        self.assertEqual(compile_keywords([]).pattern, default.pattern)
        self.assertEqual(compile_keywords("加班").pattern, default.pattern)
        # 同一位置有多个候选时取最长的那个。
        self.assertEqual(compile_keywords(["回家", "回家吃饭"]).search("我回家吃饭").group(0), "回家吃饭")

    def test_weather_flip_detection(self):
        from Mai_life.life.schedule_replan import weather_flipped, weather_class
        self.assertEqual([weather_class(text) for text in ("上海 晴，26℃", "上海 小雨，22℃", "哈尔滨 小雪", "天气未知", "")],
                         ["dry", "rain", "snow", "", ""])
        self.assertIn("雨", weather_flipped("上海 晴，26℃", "上海 小雨，22℃"))
        self.assertTrue(weather_flipped("哈尔滨 多云", "哈尔滨 大雪"))
        # 同类天气、雨转雨、缺少生成时天气依据：都不算翻转。
        for before, after in (("上海 晴，26℃", "上海 多云，25℃"), ("上海 小雨", "上海 大雨"),
                              ("", "上海 小雨"), ("天气未知", "上海 晴")):
            with self.subTest(before=before, after=after):
                self.assertEqual(weather_flipped(before, after), "")

    def test_judge_output_parsing(self):
        from Mai_life.life.schedule_replan import parse_judge
        self.assertEqual(parse_judge({"replan": True, "reason": "主人到家了"}), (True, "主人到家了"))
        self.assertEqual(parse_judge({"replan": "true", "reason": "要加班"}), (True, "要加班"))
        self.assertEqual(parse_judge({"replan": False, "reason": "闲聊"}), (False, "闲聊"))
        for raw in (None, [], "yes", {"reason": "没有字段"}, {"replan": "maybe"}):
            with self.subTest(raw=raw):
                self.assertEqual(parse_judge(raw), (False, ""))

    def test_window_keeps_finished_nodes_and_truncates_the_ongoing_one(self):
        from Mai_life.life.schedule_replan import replan_window
        nodes = [_node(0, 480, "sleep", "睡觉", "sleep"), _node(820, 1080, "study", "记账", "study"),
                 _node(1080, 1140, "meal", "晚饭", "meal")]
        window = replan_window(nodes, 960)
        self.assertEqual(window["from_minute"], 960)
        self.assertEqual([(n["id"], n["start_minute"], n["end_minute"]) for n in window["kept"]],
                         [("sleep", 0, 480), ("study", 820, 960)])
        self.assertTrue(window["truncated"])
        self.assertEqual([n["id"] for n in window["remaining"]], ["study", "meal"])
        # 输入节点不被就地修改。
        self.assertEqual(nodes[1]["end_minute"], 1080)

    def test_window_drops_a_node_that_just_started(self):
        from Mai_life.life.schedule_replan import replan_window
        nodes = [_node(0, 958, "sleep", "睡觉", "sleep"), _node(958, 1080, "study", "记账", "study")]
        window = replan_window(nodes, 960)
        self.assertEqual((window["from_minute"], window["truncated"]), (958, False))
        self.assertEqual([n["id"] for n in window["kept"]], ["sleep"])
        self.assertEqual([n["id"] for n in window["remaining"]], ["study"])

    def test_window_lets_a_node_with_little_time_left_finish(self):
        from Mai_life.life.schedule_replan import replan_window
        nodes = [_node(930, 963, "study", "记账", "study"), _node(963, 1080, "meal", "晚饭", "meal")]
        window = replan_window(nodes, 960)
        self.assertEqual((window["from_minute"], window["truncated"]), (963, False))
        self.assertEqual([n["id"] for n in window["kept"]], ["study"])

    def test_window_between_nodes_starts_now(self):
        from Mai_life.life.schedule_replan import replan_window
        window = replan_window([_node(0, 900, "sleep", "睡觉", "sleep"), _node(990, 1080, "meal", "晚饭", "meal")], 960)
        self.assertEqual((window["from_minute"], window["truncated"]), (960, False))
        self.assertEqual([n["id"] for n in window["kept"]], ["sleep"])

    def test_config_defaults_follow_the_approved_plan(self):
        from Mai_life.config import MaiLifeSettings
        schedule = MaiLifeSettings().schedule
        self.assertTrue(schedule.replan_enabled, "关键词/天气自动触发默认开")
        self.assertIn("加班", schedule.replan_keywords)
        self.assertTrue(schedule.replan_judge_enabled, "重排前先过模型判定")
        self.assertEqual(schedule.replan_quiet_minutes, 0, "安静触发最费 token，默认关")
        self.assertTrue(schedule.replan_weather_enabled)
        self.assertEqual((schedule.replan_min_gap_minutes, schedule.replan_daily_max, schedule.replan_latest_hour), (60, 3, 23))


# ==================== 2. 存储：当日元数据 / 重排记录 / 最近消息 ====================


class V1280ReplanStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from Mai_life.core.storage import LifeStore
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name)
        await self.store.initialize()

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    async def test_day_meta_defaults_set_and_bump(self):
        self.assertEqual(await self.store.schedule_day_meta_get(_DAY),
                         {"day": _DAY, "weather_text": "", "generated_at": 0.0, "replan_count": 0, "last_replan_at": 0.0})
        await self.store.schedule_day_meta_set(_DAY, weather_text="上海 晴，26℃", generated_at=100.0)
        await self.store.schedule_day_meta_bump_replan(_DAY, 200.0)
        await self.store.schedule_day_meta_bump_replan(_DAY, 260.0)
        meta = await self.store.schedule_day_meta_get(_DAY)
        self.assertEqual((meta["weather_text"], meta["generated_at"], meta["replan_count"], meta["last_replan_at"]),
                         ("上海 晴，26℃", 100.0, 2, 260.0))
        # 只传部分字段时不覆盖其余字段。
        await self.store.schedule_day_meta_set(_DAY, weather_text="上海 小雨")
        self.assertEqual((await self.store.schedule_day_meta_get(_DAY))["replan_count"], 2)

    async def test_replan_log_keeps_latest_first(self):
        for index, (trigger, status) in enumerate((("keyword", "ok"), ("weather", "failed"), ("manual", "ok"))):
            await self.store.schedule_replan_log_add(day=_DAY, created_at=100.0 + index, trigger=trigger,
                                                     reason=f"原因{index}", status=status, detail="x" * 400)
        rows = await self.store.schedule_replan_log_recent(_DAY, limit=2)
        self.assertEqual([(row["trigger"], row["status"], row["reason"]) for row in rows],
                         [("manual", "ok", "原因2"), ("weather", "failed", "原因1")])
        self.assertEqual(len(rows[0]["detail"]), 300, "备注截断，避免记录膨胀")
        self.assertEqual(await self.store.schedule_replan_log_recent("2026-12-06"), [])

    async def test_interactions_since_returns_newest_first(self):
        for index, (created, text) in enumerate(((10, "早上好"), (20, "今晚加班"), (30, "不用等我吃饭"))):
            await self.store.record_interaction("1", text, created, 12, source_message_id=f"m{index}")
        self.assertEqual(await self.store.interactions_since("1", since=15, limit=8),
                         [(30.0, "不用等我吃饭"), (20.0, "今晚加班")])
        self.assertEqual(await self.store.interactions_since("1", since=15, limit=1), [(30.0, "不用等我吃饭")])
        self.assertEqual(await self.store.interactions_since("2", since=0, limit=8), [])


# ==================== 3. ScheduleService.replan_remaining：只换"现在"之后 ====================


class V1280ReplanRemainingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from Mai_life.config import MaiLifeSettings
        from Mai_life.core.storage import LifeStore
        from Mai_life.life.schedule_service import ScheduleService

        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name)
        await self.store.initialize()
        self.config = MaiLifeSettings()
        self.logger = _logger()
        # 真库按系统时钟初始化；测试的推进游标必须与固定的 _NOW 使用同一天。
        await self.store.save_state(dict(await self.store.get_state(), last_updated_at=_NOW.replace(hour=0).timestamp()))

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    async def _service(self, replan_returns=None, daily_returns=None):
        from Mai_life.life.schedule_service import ScheduleService
        llm = _ScheduleLLM(replan_returns=replan_returns, daily_returns=daily_returns)
        service = ScheduleService(self.store, self.config, llm, str(PLUGIN_DIR), self.logger, bot_name="麦麦")
        service.retry_attempts = 1  # 失败不退避重试：测试里零 sleep
        await service.refresh_template_cache()
        return service, llm

    async def _seed_day(self, service, now=_NOW):
        """按 ensure_day 同样的校验口径落一份当日框架，返回落库后的节点。"""
        nodes = service._validate(_DAY, copy.deepcopy(_ORIGINAL_DAY), await self.store.get_state())
        self.assertTrue(nodes)
        await self.store.replace_framework(_DAY, nodes, source="llm")
        return await self.store.get_framework(_DAY)

    async def _replan(self, service, now=_NOW, **kwargs):
        return await service.replan_remaining(now, "人格", "上海 晴，26℃", trigger="keyword",
                                              reason="主人说：我到家了", **kwargs)

    async def test_replan_keeps_finished_nodes_and_replaces_the_rest(self):
        service, llm = await self._service(replan_returns=_REPLAN_FROM_16)
        before = await self._seed_day(service)
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        self.assertEqual((result["from_minute"], result["kept"]), (960, 6))
        after = await self.store.get_framework(_DAY)
        self.assertEqual(len(after), 12, "5 个已结束节点 + 截断的当前节点 + 6 个新节点")
        # 已结束的 5 个节点原样保留（id 由内容派生，必须不变，场景/契机才不会错位）。
        self.assertEqual([(n["id"], n["start_minute"], n["end_minute"]) for n in after[:5]],
                         [(n["id"], n["start_minute"], n["end_minute"]) for n in before[:5]])
        # 正在进行的"翻旧书练习基础记账"在 16:00 截断（精力按剩余时长折算：-4 × 140/260），之后换成新安排。
        self.assertEqual((after[5]["summary"], after[5]["start_minute"], after[5]["end_minute"]), ("翻旧书练习基础记账", 820, 960))
        self.assertEqual((after[5]["energy_load"], before[5]["energy_load"]), (-2.2, -4.0))
        self.assertNotEqual(after[5]["id"], before[5]["id"])
        self.assertEqual([n["summary"] for n in after[6:]], [n["summary"] for n in _REPLAN_FROM_16])
        self.assertEqual({n["source"] for n in after}, {"llm"})
        self.assertEqual(len(llm.calls), 1, "一次重排只调一次模型")
        prompt = llm.calls[0]["prompt"]
        self.assertIn("16:00", prompt, "提示词要给出重排起点")
        self.assertIn("主人说：我到家了", prompt, "触发原因要进提示词")
        self.assertIn("翻旧书练习基础记账", prompt, "已发生的安排作为上下文")
        self.assertIn("日记", prompt, "当天日记还没写：提示词必须要求新安排保留日记节点")

    async def test_started_scene_finishes_intact_but_future_preview_is_removed(self):
        service, _ = await self._service(replan_returns=_REPLAN_FROM_16)
        before = await self._seed_day(service)
        await self.store.save_scene(before[0]["id"], "睡得正香", {"energy": 8.0}, [])
        await self.store.mark_scene_applied(before[0]["id"])
        opportunity = {"id": "used", "topic": "旧书", "motive": "分享", "weight": 0.4, "expires_at": _NOW.timestamp()+7200}
        await self.store.save_scene(before[5]["id"], "书桌前翻旧书", {"energy": -4.0}, [opportunity])
        await self.store.consume_opportunity("used", "1", _NOW.timestamp()-60)
        await self.store.save_scene(before[6]["id"], "预生成的晚饭", {}, [dict(opportunity, id="preview")])
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["from_minute"], 1080, "已发生的场景不能按未发生的计划删除")
        self.assertEqual((await self.store.get_framework(_DAY))[:6], before[:6])
        done = await self.store.get_scene(before[0]["id"])
        self.assertEqual((done["scene"], done["applied"]), ("睡得正香", 1))
        self.assertEqual((await self.store.get_scene(before[5]["id"]))["scene"], "书桌前翻旧书")
        rows = self.store.conn.execute("SELECT id,framework_id,consumed_by,consumed_at FROM proactive_opportunities").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("used", before[5]["id"], "1", _NOW.timestamp()-60)])
        self.assertEqual(await self.store.get_scene(before[6]["id"]), {})

    async def test_node_that_just_started_gives_way_as_a_whole(self):
        service, _ = await self._service(replan_returns=_REPLAN_FROM_1340)
        await self._seed_day(service)
        # 13:42：当前节点（13:40 开始）才过 2 分钟 → 整段让位，新安排从 13:40 接上。
        result = await self._replan(service, now=_NOW.replace(hour=13, minute=42))
        self.assertTrue(result["success"], result)
        self.assertEqual((result["from_minute"], result["kept"]), (820, 5))
        after = await self.store.get_framework(_DAY)
        self.assertFalse(any(n["summary"] == "翻旧书练习基础记账" for n in after))
        self.assertEqual([(n["start_minute"], n["summary"]) for n in after[5:7]],
                         [(820, _REPLAN_FROM_1340[0]["summary"]), (930, _REPLAN_FROM_1340[1]["summary"])])

    async def test_model_failure_keeps_the_original_schedule(self):
        service, _ = await self._service(replan_returns=None)
        before = await self._seed_day(service)
        result = await self._replan(service)
        self.assertEqual(result, {"success": False, "error": "generation_failed"})
        self.assertEqual(await self.store.get_framework(_DAY), before)

    async def test_result_without_diary_node_is_rejected(self):
        service, _ = await self._service(replan_returns=[node for node in _REPLAN_FROM_16 if "日记" not in node["summary"]])
        before = await self._seed_day(service)
        result = await self._replan(service)
        self.assertFalse(result["success"])
        self.assertIn("日记", result["error"])
        self.assertEqual(await self.store.get_framework(_DAY), before, "日记纯日程驱动：排掉日记节点等于当天不写日记")

    async def test_result_outside_the_window_is_fitted_to_it(self):
        service, _ = await self._service(replan_returns=[
            {"start": "15:30", "end": "16:30", "kind": "leisure", "summary": "陪主人窝在客厅聊天", "location": "客厅", "energy_load": -2, "shareability": 0.3},
            {"start": "16:40", "end": "17:30", "kind": "rest", "summary": "靠着沙发听歌放空", "location": "客厅", "energy_load": 1, "shareability": 0.1},
            *_REPLAN_FROM_16[2:5],
            {"start": "23:00", "end": "23:40", "kind": "sleep", "summary": "道过晚安后睡觉", "location": "卧室", "energy_load": 1, "shareability": 0.05},
        ])
        await self._seed_day(service)
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        after = (await self.store.get_framework(_DAY))[6:]
        # 早于起点的部分截掉；中段空档不编造节点（时间线按「自由活动」补）；收尾的睡眠延到 24:00。
        self.assertEqual([(n["start_minute"], n["end_minute"]) for n in after[:2]], [(960, 990), (1000, 1050)])
        self.assertEqual((after[-1]["start_minute"], after[-1]["end_minute"]), (1380, 1440))

    async def test_result_starting_slightly_late_is_pulled_back_to_now(self):
        service, _ = await self._service(replan_returns=[
            {"start": "16:10", "end": "17:30", "kind": "leisure", "summary": "陪主人窝在客厅聊天", "location": "客厅", "energy_load": -2, "shareability": 0.3},
            *_REPLAN_FROM_16[1:]])
        await self._seed_day(service)
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        # 新安排必须立刻生效：首节点从 16:10 提前到重排起点 16:00。
        first = (await self.store.get_framework(_DAY))[6]
        self.assertEqual((first["start_minute"], first["end_minute"]), (960, 1050))

    async def test_result_ignoring_the_start_or_bedtime_is_rejected(self):
        late = [{"start": "17:00", "end": "18:00", "kind": "leisure", "summary": "陪主人窝在客厅聊天", "location": "客厅", "energy_load": -2, "shareability": 0.3}, *_REPLAN_FROM_16[2:]]
        sleepless = [*_REPLAN_FROM_16[:5], {"start": "23:00", "end": "24:00", "kind": "leisure", "summary": "熬夜刷手机", "location": "客厅", "energy_load": -2, "shareability": 0.3}]
        for label, nodes, needle in (("没按起点安排", late, "重排时间"), ("没有以睡眠收尾", sleepless, "睡眠")):
            with self.subTest(case=label):
                service, llm = await self._service(replan_returns=nodes)
                before = await self._seed_day(service)
                result = await self._replan(service)
                self.assertFalse(result["success"], result)
                self.assertIn(needle, result["error"])
                self.assertEqual(await self.store.get_framework(_DAY), before)
                self.assertEqual(len(llm.calls), 1)

    async def test_needs_framework_remaining_time_and_model(self):
        service, _ = await self._service(replan_returns=_REPLAN_FROM_16)
        self.assertEqual(await self._replan(service), {"success": False, "error": "no_framework"})
        await self._seed_day(service)
        late = await self._replan(service, now=_NOW.replace(hour=23, minute=59))
        self.assertEqual(late, {"success": False, "error": "nothing_left"})
        service.llm = _ScheduleLLM(replan_returns=_REPLAN_FROM_16)
        service.llm.task_available = lambda kind: False
        self.assertEqual(await self._replan(service), {"success": False, "error": "model_unavailable"})

    async def test_time_fixed_nodes_are_reinjected(self):
        service, _ = await self._service(replan_returns=[
            {"start": "16:00", "end": "18:00", "kind": "leisure", "summary": "陪主人窝在客厅聊天", "location": "客厅", "energy_load": -2, "shareability": 0.3},
            *_REPLAN_FROM_16[2:]])
        # 模板两个分区都必须合法，否则整份模板被弃用、固定时段也就不会注入。
        fixed = {"start": "17:00", "end": "17:30", "kind": "travel", "summary": "去校门口接妹妹放学",
                 "location": "校门口", "energy_load": -2, "shareability": 0.1, "time_fixed": True, "content_fixed": False}
        await self.store.schedule_template_save("workday", [fixed], _NOW.timestamp())
        await self.store.schedule_template_save("weekend", [], _NOW.timestamp())
        await service.refresh_template_cache()
        await self._seed_day(service)
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        after = (await self.store.get_framework(_DAY))[6:]
        # 用户锁定的固定时段原样回到新安排里，模型排的自由节点给它让位。
        self.assertEqual([(n["start_minute"], n["end_minute"], n["summary"]) for n in after[:3]],
                         [(960, 1020, "陪主人窝在客厅聊天"), (1020, 1050, "去校门口接妹妹放学"),
                          (1050, 1080, "陪主人窝在客厅聊天")])

    async def _template(self, *rows):
        await self.store.schedule_template_save("workday", list(rows), _NOW.timestamp())
        await self.store.schedule_template_save("weekend", [], _NOW.timestamp())

    async def test_old_fallback_rows_keep_actual_id_source_and_applied_scene(self):
        service, _ = await self._service(replan_returns=_REPLAN_FROM_16)
        service.set_personality("大学生")
        await self.store.replace_framework(_DAY, service._fallback(_DAY, False), source="fallback")
        before = await self.store.get_framework(_DAY)
        await self.store.save_scene(before[2]["id"], "在教室听课", {}, [])
        await self.store.mark_scene_applied(before[2]["id"])
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        after = await self.store.get_framework(_DAY)
        self.assertEqual(after[:5], before[:5])
        self.assertEqual((after[5]["source"], after[6]["source"]), ("fallback", "llm"))
        self.assertEqual((await self.store.get_scene(after[2]["id"]))["applied"], 1)

    async def test_time_fixed_edits_only_touch_the_suffix(self):
        service, _ = await self._service(replan_returns=_REPLAN_FROM_16)
        before = await self._seed_day(service)
        await self._template(dict(_ORIGINAL_DAY[2], summary="上午体检", time_fixed=True, content_fixed=True),
                             dict(_ORIGINAL_DAY[5], start="15:00", end="17:00", summary="固定值班", time_fixed=True))
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        after = await self.store.get_framework(_DAY)
        self.assertEqual(after[:5], before[:5])
        self.assertEqual([(n["start_minute"], n["end_minute"], n["energy_load"]) for n in after[5:7]],
                         [(820, 960, -2.2), (960, 1020, -2.0)])
        self.assertEqual(after[6]["summary"], "固定值班")

    async def test_final_constraints_reject_without_replacing_the_original(self):
        dinner, diary, sleep = _REPLAN_FROM_16[2], _REPLAN_FROM_16[4], _REPLAN_FROM_16[5]
        duty = dict(dinner, summary="取药", kind="travel", content_fixed=True)
        block = dict(diary, summary="固定值班", time_fixed=True)
        cases = (
            ("落在窗外的固定事项", [duty], [dict(duty, start="15:00", end="15:10"), *_REPLAN_FROM_16], "取药"),
            ("仅保留截断片段的固定事项", [dict(_ORIGINAL_DAY[5], content_fixed=True)], _REPLAN_FROM_16, _ORIGINAL_DAY[5]["summary"]),
            ("被固定段覆盖的固定事项", [duty, dict(block, start="18:00", end="19:00")],
             [*_REPLAN_FROM_16[:2], duty, *_REPLAN_FROM_16[3:]], "取药"),
            ("被覆盖的日记", [block], _REPLAN_FROM_16, "日记"),
            ("被覆盖的末段睡眠", [dict(block, start=sleep["start"], end=sleep["end"])], _REPLAN_FROM_16, "睡眠"),
            ("高饥饿时晚餐被覆盖", [dict(block, start=dinner["start"], end=dinner["end"])], _REPLAN_FROM_16, "全天"),
        )
        for label, template, model, needle in cases:
            with self.subTest(case=label):
                service, _ = await self._service(replan_returns=model)
                before = await self._seed_day(service)
                await self.store.save_state(dict(await self.store.get_state(), hunger=85 if needle=="全天" else 20))
                await self._template(*template)
                result = await self._replan(service)
                self.assertFalse(result["success"], label)
                self.assertIn(needle, result["error"])
                self.assertEqual(await self.store.get_framework(_DAY), before)

    async def test_injected_diary_and_sleep_can_satisfy_final_constraints(self):
        service, _ = await self._service(replan_returns=_REPLAN_FROM_16[:4])
        await self._seed_day(service)
        await self._template(*(dict(n, time_fixed=True) for n in _REPLAN_FROM_16[4:]))
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        after = await self.store.get_framework(_DAY)
        self.assertEqual([n["summary"] for n in after[-2:]], [n["summary"] for n in _REPLAN_FROM_16[-2:]])
        self.assertEqual((after[-1]["end_minute"], result["nodes"]), (1440, 6))

    async def test_fixed_cut_prorates_energy_without_counting_a_meal_twice(self):
        service, _ = await self._service(replan_returns=[*_REPLAN_FROM_16[:2], dict(_REPLAN_FROM_16[2], energy_load=-6),
                                                        *_REPLAN_FROM_16[3:]])
        await self._seed_day(service)
        await self._template(dict(_ORIGINAL_DAY[5], start="18:20", end="18:40", summary="去接人", time_fixed=True),
                             dict(_ORIGINAL_DAY[5], start="20:00", end="20:45", summary="打电话", time_fixed=True))
        result = await self._replan(service)
        self.assertTrue(result["success"], result)
        after = await self.store.get_framework(_DAY)
        meals = [n for n in after if n["start_minute"]>=1080 and n["kind"]=="meal"]
        self.assertEqual(len(meals), 1, "同一顿饭只能有一个结算点")
        self.assertEqual(meals[0]["energy_load"], -2, "保留的二十分钟占原餐段的三分之一")
        pieces = [n for n in after if n["summary"]==_REPLAN_FROM_16[3]["summary"]]
        self.assertEqual(len(pieces), 2)
        self.assertAlmostEqual(sum(n["energy_load"] for n in pieces), -2 * 165/210, places=1)

    async def test_just_started_meal_or_consumed_opportunity_is_not_rewound(self):
        for label, index, hour, expected in (("meal", 6, 18, 1140), ("consumed", 5, 13, 1080)):
            with self.subTest(case=label):
                service, _ = await self._service(replan_returns=_REPLAN_FROM_1340)
                before = await self._seed_day(service)
                now = _NOW.replace(hour=hour, minute=2 if label=="meal" else 42)
                if label=="consumed":
                    await self.store.add_opportunity({"id":"without-scene", "framework_id":before[index]["id"],
                        "topic":"分享", "motive":"分享", "weight":0.5, "expires_at":_NOW.timestamp()})
                    await self.store.consume_opportunity("without-scene", "1", now.timestamp()-30)
                result = await self._replan(service, now=now)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["from_minute"], expected)
                self.assertEqual((await self.store.get_framework(_DAY))[index], before[index])

    async def test_consumption_during_generation_prevents_stale_replacement(self):
        service, llm = await self._service(replan_returns=_REPLAN_FROM_16)
        before = await self._seed_day(service)
        await self.store.add_opportunity({"id":"seen", "framework_id":before[5]["id"], "topic":"旧书", "motive":"分享",
                                          "weight":0.5, "expires_at":_NOW.timestamp()+60})
        generate = llm.generate_json

        async def consume_then_return(*args, **kwargs):
            await self.store.consume_opportunity("seen", "1", _NOW.timestamp())
            return await generate(*args, **kwargs)

        llm.generate_json = consume_then_return
        result = await self._replan(service)
        self.assertFalse(result["success"], "取窗口后才消费的契机也不能被删除")
        self.assertEqual(await self.store.get_framework(_DAY), before)
        self.assertEqual(self.store.conn.execute("SELECT consumed_by FROM proactive_opportunities WHERE id='seen'").fetchone()[0], "1")

    async def test_cursor_advancing_during_generation_does_not_lose_completion(self):
        service, llm = await self._service(replan_returns=_REPLAN_FROM_16)
        before = await self._seed_day(service)
        generate = llm.generate_json

        async def advance_then_return(*args, **kwargs):
            await self.store.save_state(dict(await self.store.get_state(), last_updated_at=_NOW.timestamp()+5))
            return await generate(*args, **kwargs)

        llm.generate_json = advance_then_return
        result = await self._replan(service)
        self.assertFalse(result["success"], "不能在游标经过 16:00 之后补造一个 16:00 的结算点")
        self.assertEqual(await self.store.get_framework(_DAY), before)

    async def test_retained_diary_does_not_force_a_second_diary(self):
        service, _ = await self._service(replan_returns=[_REPLAN_FROM_16[-1]])
        before = await self._seed_day(service)
        result = await self._replan(service, now=_NOW.replace(hour=22, minute=58))
        self.assertTrue(result["success"], result)
        self.assertEqual((await self.store.get_framework(_DAY))[:-1], before[:-1])

    async def test_cursor_at_or_past_cut_leaves_completion_reachable(self):
        for seconds in (0, 5):
            with self.subTest(seconds=seconds):
                service, _ = await self._service(replan_returns=_REPLAN_FROM_16)
                before = await self._seed_day(service)
                cursor = _NOW+timedelta(seconds=seconds)
                await self.store.save_state(dict(await self.store.get_state(), last_updated_at=cursor.timestamp()))
                result = await self._replan(service, now=_NOW+timedelta(seconds=40))
                self.assertTrue(result["success"], result)
                self.assertEqual(result["from_minute"], 1080)
                self.assertEqual((await self.store.get_framework(_DAY))[5], before[5])
                timeline = await service.state_timeline(cursor, _NOW.replace(hour=18))
                self.assertEqual([s["completion"]["deltas"]["energy"] for s in timeline if s["completion"]], [-4])

    async def test_ensure_day_records_the_weather_it_was_generated_with(self):
        service, _ = await self._service(daily_returns=_ORIGINAL_DAY)
        await service.ensure_day(_NOW, "人格", "上海 晴，26℃")
        self.assertEqual((await self.store.schedule_day_meta_get(_DAY))["weather_text"], "上海 晴，26℃")
        # 框架已存在时早退：不得用后来的天气覆盖"生成时的天气"依据。
        await service.ensure_day(_NOW, "人格", "上海 小雨")
        self.assertEqual((await self.store.schedule_day_meta_get(_DAY))["weather_text"], "上海 晴，26℃")


# ==================== 4. 触发编排 ReplanTriggers：触发 →（可选）模型判定 → 重排 ====================


class _JudgeLLM:
    """判定桩：按顺序返回预置结果（用完后恒返回"要重排"）；BaseException 实例表示这次调用抛错。"""

    def __init__(self, results=(), available=True):
        self.results = list(results)
        self.available = available
        self.calls: list[dict] = []

    def task_available(self, kind):
        return self.available and kind == "relevance"

    async def generate_json(self, prompt, system, fallback, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        result = self.results.pop(0) if self.results else {"replan": True, "reason": "要改"}
        if isinstance(result, BaseException):
            raise result
        return copy.deepcopy(result)


def _bare_plugin(**overrides):
    """真插件实例 + 配置模型；不 on_load（不建库、不启后台循环）。"""
    from Mai_life.config import MaiLifeSettings
    from Mai_life.plugin import MaiLifePlugin

    config = MaiLifeSettings.model_validate(overrides) if overrides else MaiLifeSettings()
    plugin = MaiLifePlugin()
    plugin.set_plugin_config(config.model_dump(mode="python"))
    plugin._set_context(SimpleNamespace(logger=_logger()))
    plugin._env = SimpleNamespace(now=lambda: _NOW)
    return plugin


def _triggers(*, llm=None, replan=None, auto_allowed=True, schedule_text="16:00-18:00 陪主人窝在客厅聊天", **settings):
    """ReplanTriggers + 全替身依赖：cfg 取自真实配置模型，replan/allowed/remaining 都是可断言的桩。"""
    from Mai_life.config import MaiLifeSettings
    from Mai_life.life.schedule_replan import ReplanTriggers

    cfg = MaiLifeSettings.model_validate({"schedule": settings} if settings else {})
    calls: list[tuple] = []

    async def run(trigger, reason, auto=True):
        calls.append((trigger, reason, auto))
        return {"success": True} if replan is None else await replan(trigger, reason)

    async def allowed():
        return auto_allowed

    async def remaining():
        return schedule_text

    triggers = ReplanTriggers(settings=lambda: cfg.schedule, llm=llm or _JudgeLLM(), replan=run, logger=_logger(),
                              now=lambda: _NOW, auto_allowed=allowed, remaining=remaining)
    return triggers, calls


class V1280ReplanTriggerTests(unittest.IsolatedAsyncioTestCase):
    """Issue #38：关键词只是省额度的预筛，是否重排由模型判定决定；判定失败一律不动日程。"""

    async def test_keyword_hit_is_judged_before_replanning(self):
        llm = _JudgeLLM([{"replan": True, "reason": "主人今晚加班，晚饭要改成一个人吃"}])
        triggers, calls = _triggers(llm=llm)
        self.assertEqual(await triggers.from_message("1", "今天要加班，晚点回"), "replanned")
        self.assertEqual(calls, [("keyword", "主人提到「加班」：主人今晚加班，晚饭要改成一个人吃", True)])
        self.assertEqual((llm.calls[0]["task_kind"], llm.calls[0]["request_type"]), ("relevance", "schedule_replan_judge"))
        self.assertIn("陪主人窝在客厅聊天", llm.calls[0]["prompt"], "判定要看得到剩下的安排")
        self.assertIn("今天要加班，晚点回", llm.calls[0]["prompt"])

    async def test_judge_rejects_or_fails_without_replanning(self):
        for raw, expected in (({"replan": False, "reason": "只是吐槽"}, "judge_no"),
                              (RuntimeError("rpc 挂了"), "judge_failed"),
                              ("不是JSON对象", "judge_failed")):
            with self.subTest(expected=expected, raw=raw):
                triggers, calls = _triggers(llm=_JudgeLLM([raw]))
                self.assertEqual(await triggers.from_message("1", "下雨了"), expected)
                self.assertEqual(calls, [])

    async def test_plain_chat_and_missing_budget_skip_the_judge(self):
        llm = _JudgeLLM()
        triggers, calls = _triggers(llm=llm)
        self.assertEqual(await triggers.from_message("1", "今天天气真好"), "")
        self.assertEqual(await triggers.from_message("1", ""), "")
        triggers, calls = _triggers(llm=llm, auto_allowed=False)
        self.assertEqual(await triggers.from_message("1", "今天要加班"), "limit")
        self.assertEqual((llm.calls, calls), ([], []), "重排配额不够时不白花判定")

    async def test_judge_can_be_switched_off_and_so_can_the_feature(self):
        triggers, calls = _triggers(replan_judge_enabled=False, llm=_JudgeLLM())
        self.assertEqual(await triggers.from_message("1", "我到家啦"), "replanned")
        self.assertEqual(calls, [("keyword", "主人提到「到家」", True)])
        triggers, calls = _triggers(replan_enabled=False)
        self.assertEqual(await triggers.from_message("1", "我到家啦"), "")
        self.assertEqual(calls, [])

    async def test_repeated_keyword_hits_are_judged_at_most_once_a_minute(self):
        llm = _JudgeLLM([{"replan": False, "reason": "只是闲聊"}])
        triggers, calls = _triggers(llm=llm)
        self.assertEqual(await triggers.from_message("1", "我到家啦"), "judge_no")
        self.assertEqual(await triggers.from_message("1", "到家了好累"), "limit")
        self.assertEqual((len(llm.calls), calls), (1, []))

    async def test_replan_failure_is_reported(self):
        async def fail(trigger, reason):
            return {"success": False, "error": "generation_failed"}

        triggers, calls = _triggers(replan=fail)
        self.assertEqual(await triggers.from_message("1", "我到家啦"), "replan_failed")
        self.assertEqual(len(calls), 1)

    async def test_weather_flip_is_judged_with_the_remaining_plan(self):
        llm = _JudgeLLM([{"replan": True, "reason": "傍晚的散步改成室内"}])
        triggers, calls = _triggers(llm=llm)
        self.assertEqual(await triggers.from_weather("上海 晴，26℃", "上海 小雨，22℃"), "replanned")
        self.assertEqual(calls, [("weather", "天气晴转雨：傍晚的散步改成室内", True)])
        self.assertIn("上海 晴，26℃", llm.calls[0]["prompt"])
        self.assertIn("上海 小雨，22℃", llm.calls[0]["prompt"])
        # 同类天气 / 缺少生成时依据：不判定、不重排。
        self.assertEqual(await triggers.from_weather("上海 晴", "上海 多云"), "")
        self.assertEqual(await triggers.from_weather("", "上海 小雨"), "")
        self.assertEqual((len(llm.calls), len(calls)), (1, 1))

    async def test_quiet_trigger_judges_once_per_quiet_period(self):
        llm = _JudgeLLM([{"replan": True, "reason": "主人没来，晚饭改成自己吃"}])
        triggers, calls = _triggers(llm=llm, replan_quiet_minutes=60)
        last = _NOW.timestamp() - 90 * 60
        messages = [(last, "我马上到家啦"), (last - 300, "今天想吃火锅")]
        self.assertEqual(await triggers.from_quiet("1", last, messages, now_ts=_NOW.timestamp()), "replanned")
        self.assertEqual(calls, [("quiet", "主人没来，晚饭改成自己吃", True)])
        self.assertIn("我马上到家啦", llm.calls[0]["prompt"])
        self.assertIn("今天想吃火锅", llm.calls[0]["prompt"])
        self.assertIn("90", llm.calls[0]["prompt"], "安静时长进提示词")
        # 同一个安静期（主人没再说话）不重复判定。
        self.assertEqual(await triggers.from_quiet("1", last, messages, now_ts=_NOW.timestamp() + 600), "")
        self.assertEqual(len(llm.calls), 1)

    async def test_quiet_trigger_needs_opt_in_enough_silence_and_the_judge(self):
        last = _NOW.timestamp() - 5 * 3600
        triggers, calls = _triggers()  # 默认关闭
        self.assertEqual(await triggers.from_quiet("1", last, [(last, "x")], now_ts=_NOW.timestamp()), "")
        triggers, calls = _triggers(replan_quiet_minutes=60)  # 还没安静够
        recent = _NOW.timestamp() - 10 * 60
        self.assertEqual(await triggers.from_quiet("1", recent, [(recent, "x")], now_ts=_NOW.timestamp()), "")
        triggers, calls = _triggers(replan_quiet_minutes=60, replan_judge_enabled=False)  # 没有判定就没有依据
        self.assertEqual(await triggers.from_quiet("1", last, [(last, "x")], now_ts=_NOW.timestamp()), "")
        self.assertEqual(calls, [])

    async def test_judge_model_unavailable_never_replans(self):
        triggers, calls = _triggers(llm=_JudgeLLM(available=False))
        self.assertEqual(await triggers.from_message("1", "我到家啦"), "judge_failed")
        self.assertEqual(await triggers.from_weather("上海 晴", "上海 小雨"), "judge_failed")
        self.assertEqual(calls, [])


# ==================== 5. 插件执行器：限流 / 记账 / 细化，以及消息与维护 tick 的接线 ====================

_READY_STUBS = ("_llm", "_state", "_rest", "_proactive", "_continuity", "_information", "_group_observer", "_relay",
                "_bookshelf", "_creation", "_admin", "_bedtime")


def _ready_plugin(store, **schedule):
    """真插件实例 + 全部服务替身（不 on_load）：只为重排执行器与触发任务接线，不起任何后台循环。"""
    from Mai_life.core.environment import EnvironmentService

    plugin = _bare_plugin(**({"schedule": schedule} if schedule else {}))
    for name in _READY_STUBS:
        setattr(plugin, name, SimpleNamespace())
    clock = {"now": _NOW}
    calls: dict[str, list] = {"replan": [], "expand": []}

    async def replan_remaining(now, personality, weather, *, trigger, reason, memory_context=None, environment=None):
        calls["replan"].append((trigger, reason, weather))
        return dict(calls["result"]) if "result" in calls else {"success": True, "from_minute": 960, "kept": 6, "nodes": 6}

    async def expand_due(now, nodes, state, weather):
        calls["expand"].append(weather)

    async def schedule_context(current):
        return {"private_date_hints": []}

    plugin._store = store
    plugin._env = SimpleNamespace(now=lambda: clock["now"], weather_text=EnvironmentService.weather_text,
                                  snapshot=lambda current: {})
    plugin._schedule = SimpleNamespace(replan_remaining=replan_remaining, expand_due=expand_due)
    plugin._memory = SimpleNamespace(schedule_context=schedule_context)
    return plugin, calls, clock


class V1280ReplanRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from Mai_life.core.storage import LifeStore
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name)
        await self.store.initialize()

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    async def test_auto_replan_counts_logs_and_expands_the_new_nodes(self):
        plugin, calls, clock = _ready_plugin(self.store)
        result = await plugin._run_replan("keyword", "主人说：我到家了", auto=True)
        self.assertTrue(result["success"], result)
        meta = await self.store.schedule_day_meta_get(_DAY)
        self.assertEqual((meta["replan_count"], meta["last_replan_at"]), (1, _NOW.timestamp()))
        rows = await self.store.schedule_replan_log_recent(_DAY)
        self.assertEqual([(row["trigger"], row["status"], row["reason"]) for row in rows],
                         [("keyword", "ok", "主人说：我到家了")])
        self.assertIn("16:00", rows[0]["detail"], "记录里能看到从几点开始重排")
        self.assertEqual(len(calls["expand"]), 1, "新节点立刻细化场景，不用等下一个 tick")
        self.assertEqual(calls["replan"], [("keyword", "主人说：我到家了", "天气未知")])

    async def test_auto_replan_respects_the_daily_max(self):
        plugin, calls, clock = _ready_plugin(self.store, replan_daily_max=1)
        self.assertTrue((await plugin._run_replan("keyword", "r", auto=True))["success"])
        clock["now"] = _NOW + timedelta(minutes=90)
        self.assertEqual(await plugin._run_replan("weather", "r", auto=True), {"success": False, "error": "daily_limit"})
        self.assertEqual(len(calls["replan"]), 1)
        self.assertEqual(len(await self.store.schedule_replan_log_recent(_DAY)), 1, "被限流拦下的不算一次重排")

    async def test_auto_replan_keeps_the_minimum_gap(self):
        plugin, calls, clock = _ready_plugin(self.store)
        self.assertTrue((await plugin._run_replan("keyword", "r", auto=True))["success"])
        clock["now"] = _NOW + timedelta(minutes=10)
        self.assertEqual(await plugin._run_replan("keyword", "r", auto=True), {"success": False, "error": "cooldown"})
        self.assertEqual(len(calls["replan"]), 1)
        clock["now"] = _NOW + timedelta(minutes=61)
        self.assertTrue((await plugin._run_replan("keyword", "r", auto=True))["success"])
        self.assertEqual(len(calls["replan"]), 2)

    async def test_late_hour_blocks_auto_but_not_manual(self):
        plugin, calls, clock = _ready_plugin(self.store)
        clock["now"] = _NOW.replace(hour=23, minute=30)
        self.assertEqual(await plugin._run_replan("keyword", "r", auto=True), {"success": False, "error": "too_late"})
        self.assertTrue((await plugin._run_replan("manual", "主人说：改一下", auto=False))["success"])
        meta = await self.store.schedule_day_meta_get(_DAY)
        self.assertEqual((meta["replan_count"], meta["last_replan_at"]), (0, clock["now"].timestamp()))

    async def test_manual_replan_bypasses_limits_and_leaves_the_auto_budget(self):
        plugin, calls, clock = _ready_plugin(self.store, replan_daily_max=1)
        for _ in range(2):
            self.assertTrue((await plugin._run_replan("manual", "r", auto=False))["success"])
        self.assertEqual((await self.store.schedule_day_meta_get(_DAY))["replan_count"], 0)
        self.assertEqual([row["trigger"] for row in await self.store.schedule_replan_log_recent(_DAY)], ["manual"] * 2)

    async def test_failed_attempt_is_logged_without_consuming_the_daily_budget(self):
        plugin, calls, clock = _ready_plugin(self.store)
        calls["result"] = {"success": False, "error": "generation_failed"}
        self.assertEqual(await plugin._run_replan("weather", "天气晴转雨", auto=True),
                         {"success": False, "error": "generation_failed"})
        meta = await self.store.schedule_day_meta_get(_DAY)
        self.assertEqual((meta["replan_count"], meta["last_replan_at"]), (0, _NOW.timestamp()))
        rows = await self.store.schedule_replan_log_recent(_DAY)
        self.assertEqual((rows[0]["status"], rows[0]["detail"]), ("failed", "generation_failed"))
        self.assertEqual(calls["expand"], [])

    async def test_switched_off_or_zero_daily_max_blocks_auto_only(self):
        for label, settings in (("总开关", {"replan_enabled": False}), ("每日上限 0", {"replan_daily_max": 0})):
            with self.subTest(case=label):
                plugin, calls, clock = _ready_plugin(self.store, **settings)
                self.assertEqual(await plugin._run_replan("keyword", "r", auto=True), {"success": False, "error": "disabled"})
                self.assertTrue((await plugin._run_replan("manual", "r", auto=False))["success"])
                self.assertEqual(len(calls["replan"]), 1, "被拦下的自动重排不该走到模型那一步")

    async def test_weather_pending_check_reads_generation_basis_and_budget(self):
        plugin, calls, clock = _ready_plugin(self.store)
        plugin._replan = SimpleNamespace()
        current = "上海 小雨，22℃"
        self.assertEqual(await plugin._replan_weather_pending(_NOW, current), "", "没有生成时的天气依据就不判")
        await self.store.schedule_day_meta_set(_DAY, weather_text="上海 晴，26℃")
        self.assertEqual(await plugin._replan_weather_pending(_NOW, "上海 多云"), "", "同类天气不算翻转")
        self.assertEqual(await plugin._replan_weather_pending(_NOW, current), "上海 晴，26℃")
        plugin.config.schedule.replan_weather_enabled = False
        self.assertEqual(await plugin._replan_weather_pending(_NOW, current), "")
        plugin.config.schedule.replan_weather_enabled = True
        plugin.config.schedule.replan_daily_max = 1
        await self.store.schedule_day_meta_bump_replan(_DAY, _NOW.timestamp())
        self.assertEqual(await plugin._replan_weather_pending(_NOW, current), "", "额度用完不判，翻转留到额度恢复")

    async def test_weather_job_consumes_the_flip_only_on_a_definitive_answer(self):
        plugin, calls, clock = _ready_plugin(self.store)
        answers = iter(["judge_failed", "replanned"])
        seen = []

        async def from_weather(before, after):
            seen.append((before, after))
            return next(answers)

        plugin._replan = SimpleNamespace(from_weather=from_weather)
        await plugin._replan_weather_job(_NOW, "上海 晴，26℃", "上海 小雨")
        self.assertEqual((await self.store.schedule_day_meta_get(_DAY))["weather_text"], "", "判定失败：翻转留着下次再判")
        await plugin._replan_weather_job(_NOW, "上海 晴，26℃", "上海 小雨")
        self.assertEqual((await self.store.schedule_day_meta_get(_DAY))["weather_text"], "上海 小雨")
        self.assertEqual(len(seen), 2)

    async def test_quiet_job_reads_the_latest_owner_silence(self):
        from Mai_life.config import UserProfile
        await self.store.sync_users([UserProfile(user_id="1", role="owner", enabled=True),
                                     UserProfile(user_id="2", role="friend", enabled=True)])
        last = _NOW.timestamp() - 90 * 60
        await self.store.record_interaction("1", "我马上到家啦", last, 14)
        seen = []

        async def from_quiet(uid, last_at, messages, *, now_ts):
            seen.append((uid, last_at, messages, now_ts))
            return "replanned"

        plugin, calls, clock = _ready_plugin(self.store)
        plugin._replan = SimpleNamespace(from_quiet=from_quiet)
        await plugin._replan_quiet_job(_NOW)
        self.assertEqual(seen, [], "安静触发默认关闭")
        plugin, calls, clock = _ready_plugin(self.store, replan_quiet_minutes=60)
        plugin._replan = SimpleNamespace(from_quiet=from_quiet)
        await plugin._replan_quiet_job(_NOW)
        self.assertEqual(seen, [("1", last, [(last, "我马上到家啦")], _NOW.timestamp())])


class V1280ReplanWiringTests(unittest.IsolatedAsyncioTestCase):
    """接线契约：主人消息与维护 tick 把重排检查放到后台任务，绝不阻塞消息链与维护主链。"""

    async def test_owner_message_spawns_a_background_replan_check(self):
        plugin = _bare_plugin()
        seen = []

        async def from_message(uid, text):
            seen.append((uid, text))
            return ""

        plugin._replan = SimpleNamespace(from_message=from_message)
        plugin._replan_observe({"user_id": "1", "role": "owner"}, "我到家啦", "m1")
        plugin._replan_observe({"user_id": "2", "role": "friend"}, "我到家啦", "m2")
        plugin._replan_observe({"user_id": "1", "role": "owner"}, "", "m3")
        self.assertEqual(seen, [], "只派发后台任务，不同步执行")
        await asyncio.gather(*list(plugin._transient))
        self.assertEqual(seen, [("1", "我到家啦")], "只看主人的非空消息")

    def test_replan_triggers_are_created_on_load(self):
        from Mai_life.life.schedule_replan import ReplanTriggers
        plugin = _bare_plugin()
        for name in _READY_STUBS:
            setattr(plugin, name, SimpleNamespace())
        plugin._store = SimpleNamespace()
        plugin._memory = SimpleNamespace()
        plugin._llm = SimpleNamespace()
        self.assertIsInstance(plugin._make_replan_triggers(), ReplanTriggers)

    def test_private_pipeline_and_maintenance_tick_are_wired(self):
        source = ast.parse((PLUGIN_DIR / "plugin.py").read_text(encoding="utf-8"))
        cls = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == "MaiLifePlugin")

        def calls(method_name):
            method = next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name)
            # ast.walk 是广度优先：按行号排过才是源码顺序，才能断言「谁在谁之前」。
            return [node.func.attr for node in sorted(ast.walk(method), key=lambda item: getattr(item, "lineno", 0))
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]

        names = calls("_process_private_message")
        self.assertIn("_replan_observe", names)
        self.assertGreater(names.index("_replan_observe"), names.index("record_interaction"), "消息先入库，判定才回看得到它")
        # 未配置用户的分支里还有一次 decide：要比较的是已配置用户真正走到的最后一次闸门判断。
        last_decide = max(index for index, name in enumerate(names) if name == "decide")
        self.assertLess(names.index("_replan_observe"), last_decide,
                        "排在休息闸门之前：麦麦午睡时主人说「今晚加班」，今天的安排也要跟着变")
        tick = calls("_maintenance_tick")
        self.assertIn("_replan_weather_pending", tick)
        self.assertIn("_replan_weather_job", tick)
        self.assertIn("_replan_quiet_job", tick)
        self.assertIn("_make_replan_triggers", calls("on_load"))


# ==================== 6. 入口：命令 / WebUI 接口 / webui.json / life.html / 配置摘要 ====================

_REPLAN_ITEM_KEYS = {"created_at", "time", "trigger", "trigger_zh", "reason", "status", "detail"}
_OK_RESULT = {"success": True, "from_minute": 960, "kept": 6, "nodes": 6}


def _host_root():
    """本机 MaiBot 宿主根目录（含 src/plugin_runtime/webui_schema.py）；找不到返回 None。"""
    env = os.environ.get("MAIBOT_HOST_DIR")
    candidates = [Path(env)] if env else []
    for host in sorted(Path.home().glob("AppData/Roaming/MaiBotOneKeyDesktop/*/modules/MaiBot")):
        candidates.extend(sorted(host.glob(".onekey/environments/*/Lib/site-packages")))
        candidates.append(host)
    candidates.extend(Path(literal) for literal in ("D:/MaiBot", "C:/MaiBot") if Path(literal).is_dir())
    return next((item for item in candidates if (item / "src/plugin_runtime/webui_schema.py").is_file()), None)


def _life_page():
    return next(page for page in json.loads((PLUGIN_DIR / "webui.json").read_text(encoding="utf-8-sig"))["pages"]
                if page["id"] == "life")


class V1280ReplanEntryTests(unittest.IsolatedAsyncioTestCase):
    """命令与面板动作只负责派发后台任务并立即回执；真正的重排走 _run_replan（手动，不受自动限流）。"""

    async def asyncSetUp(self):
        from Mai_life.core.storage import LifeStore
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name)
        await self.store.initialize()

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    def _command_plugin(self, *, admin=True, reason="主人到家了", gate=None):
        plugin, calls, clock = _ready_plugin(self.store)
        sent, ran = [], []
        plugin._is_owner_or_admin = lambda uid: _async(admin)
        plugin._command_access = lambda kwargs: _async(True)

        async def send(kwargs, text):
            sent.append(text)
            return True, text, 2

        async def run(trigger, reason, *, auto, now=None):
            ran.append((trigger, reason, auto))
            if gate is not None:
                await gate.wait()
            return dict(_OK_RESULT)

        plugin._send_command = send
        plugin._run_replan = run
        return plugin, sent, ran, {"user_id": "1", "group_id": "", "matched_groups": {"reason": reason}}

    def test_command_is_registered_with_an_optional_reason(self):
        from Mai_life.plugin import MaiLifePlugin
        components = {str(item.get("name") or ""): item for item in MaiLifePlugin().get_components()}
        self.assertIn("/麦麦重排今天", components)
        pattern = str((components["/麦麦重排今天"].get("metadata") or {}).get("command_pattern") or "")
        self.assertEqual(re.fullmatch(pattern, "/麦麦重排今天").groupdict(), {"reason": None})
        self.assertEqual(re.fullmatch(pattern, "/mai_replan_today").group("reason"), None)
        self.assertEqual(re.fullmatch(pattern, "/麦麦重排今天 主人到家了").group("reason"), "主人到家了")
        self.assertIsNone(re.fullmatch(pattern, "/麦麦重排今天2"))

    async def test_command_replies_at_once_and_reports_the_background_result(self):
        plugin, sent, ran, kwargs = self._command_plugin()
        result = await plugin.cmd_replan_today(**kwargs)
        self.assertTrue(result[0])
        self.assertEqual(sent, ["已开始重排今天剩余时间的安排，完成后会通知你。"])
        self.assertEqual(ran, [], "命令只派发后台任务，不同步等模型")
        await asyncio.gather(*list(plugin._transient))
        self.assertEqual(ran, [("manual", "主人到家了", False)])
        self.assertEqual(sent[-1], "已重排今天剩余时间的安排：16:00 起 6 个新安排，已发生的不变。")

    async def test_command_without_reason_uses_a_default_and_explains_failures(self):
        plugin, sent, ran, kwargs = self._command_plugin(reason="   ")

        async def fail(trigger, reason, *, auto, now=None):
            ran.append((trigger, reason, auto))
            return {"success": False, "error": "nothing_left"}

        plugin._run_replan = fail
        await plugin.cmd_replan_today(**kwargs)
        await asyncio.gather(*list(plugin._transient))
        self.assertEqual(ran, [("manual", "主人在指令里手动重排", False)])
        self.assertEqual(sent[-1], "重排没有生效：今天剩下的时间不多了，不需要重排。")

    def test_result_text_explains_why_a_replan_did_not_take_effect(self):
        from Mai_life.plugin import _replan_result_text
        # 模型给了但不合格：把不合格的原因原样带给主人。
        self.assertEqual(_replan_result_text({"success": False, "error": "模型结果不合格：缺少日记节点"}),
                         "重排没有生效：缺少日记节点，日程保持不变。")
        self.assertEqual(_replan_result_text({"success": False, "error": "generation_failed"}),
                         "重排没有生效：模型没有给出可用的新安排，日程保持不变。")
        self.assertEqual(_replan_result_text({"success": False, "error": "model_unavailable"}),
                         "重排没有生效：日程模型当前不可用，稍后再试。")
        self.assertEqual(_replan_result_text({"success": False, "error": "boom"}), "重排没有生效：boom")
        self.assertEqual(_replan_result_text(dict(_OK_RESULT)), "已重排今天剩余时间的安排：16:00 起 6 个新安排，已发生的不变。")

    async def test_command_is_for_private_admins_only(self):
        plugin, sent, ran, kwargs = self._command_plugin(admin=False)
        await plugin.cmd_replan_today(**kwargs)
        self.assertEqual(ran, [])
        self.assertIn("只有私聊管理员", sent[-1])

    async def test_a_second_command_while_running_is_ignored(self):
        gate = asyncio.Event()
        plugin, sent, ran, kwargs = self._command_plugin(gate=gate)
        await plugin.cmd_replan_today(**kwargs)
        await plugin.cmd_replan_today(**kwargs)
        self.assertEqual(sent, ["已开始重排今天剩余时间的安排，完成后会通知你。", "上一次重排还在进行中，稍等它的结果。"],
                         "重排进行中：重复指令只提示，不排队再排一次")
        gate.set()
        await asyncio.gather(*list(plugin._transient))
        self.assertEqual(ran, [("manual", "主人到家了", False)])
        # 跑完以后标志复位：再发指令可以重新排。
        await plugin.cmd_replan_today(**kwargs)
        await asyncio.gather(*list(plugin._transient))
        self.assertEqual(len(ran), 2)

    async def test_webui_action_starts_in_background_with_a_clean_reason(self):
        plugin, calls, clock = _ready_plugin(self.store)
        gate, ran = asyncio.Event(), []

        async def run(trigger, reason, *, auto, now=None):
            ran.append((trigger, reason, auto))
            await gate.wait()
            return dict(_OK_RESULT)

        plugin._run_replan = run
        self.assertEqual(await plugin.webui_schedule_replan_today(reason="  主人 到家了  "), {"success": True, "started": True})
        self.assertEqual(ran, [], "面板动作立即返回，结果靠轮询重排记录")
        self.assertEqual(await plugin.webui_schedule_replan_today(), {"success": False, "error": "busy"})
        gate.set()
        await asyncio.gather(*list(plugin._transient))
        self.assertEqual(ran, [("manual", "主人 到家了", False)])
        self.assertEqual(await plugin.webui_schedule_replan_today(reason=""), {"success": True, "started": True})
        await asyncio.gather(*list(plugin._transient))
        self.assertEqual(ran[-1], ("manual", "主人在面板上手动重排", False))

    async def test_webui_log_lists_recent_replans_and_todays_budget(self):
        plugin, calls, clock = _ready_plugin(self.store)
        await self.store.schedule_day_meta_set(_DAY, weather_text="上海 晴，26℃")
        await self.store.schedule_day_meta_bump_replan(_DAY, _NOW.timestamp() - 120)
        await self.store.schedule_replan_log_add(day=_DAY, created_at=_NOW.timestamp() - 120, trigger="keyword",
                                                 reason="主人提到「加班」", status="ok", detail="14:00 起重排")
        await self.store.schedule_replan_log_add(day=_DAY, created_at=_NOW.timestamp(), trigger="manual",
                                                 reason="主人到家了", status="failed", detail="nothing_left")
        data = await plugin.webui_schedule_replan_log()
        self.assertTrue(data["success"], data)
        self.assertEqual(set(data), {"success", "items", "today"})
        self.assertEqual([(item["trigger_zh"], item["status"], item["time"]) for item in data["items"]],
                         [("手动", "failed", "12-07 16:00"), ("消息", "ok", "12-07 15:58")])
        for item in data["items"]:
            self.assertEqual(set(item), _REPLAN_ITEM_KEYS)
        self.assertEqual(data["today"], {"replan_count": 1, "daily_max": 3, "last_replan_at": "15:58",
                                         "min_gap_minutes": 60, "auto_enabled": "开启", "weather_text": "上海 晴，26℃"})

    async def test_config_summary_lists_replan_settings_and_keeps_the_keyword_list_read_only(self):
        from Mai_life.config import REPLAN_DEFAULT_KEYWORDS
        from Mai_life.life.schedule_service import ScheduleService
        plugin, calls, clock = _ready_plugin(self.store)
        # 配置摘要会读模板健康状态：换上真 ScheduleService（无模型、不触发生成）。
        plugin._schedule = ScheduleService(self.store, plugin.config, SimpleNamespace(), str(PLUGIN_DIR), _logger())
        summary = await plugin.webui_config_summary()
        self.assertTrue("schedule" in summary, summary)
        schedule = summary["schedule"]
        self.assertEqual({key: schedule[key] for key in (
            "replan_enabled", "replan_judge_enabled", "replan_weather_enabled", "replan_quiet_minutes",
            "replan_min_gap_minutes", "replan_daily_max", "replan_latest_hour")},
            {"replan_enabled": "开启", "replan_judge_enabled": "开启", "replan_weather_enabled": "开启",
             "replan_quiet_minutes": 0, "replan_min_gap_minutes": 60, "replan_daily_max": 3, "replan_latest_hour": 23})
        self.assertEqual(schedule["replan_keywords"], "、".join(REPLAN_DEFAULT_KEYWORDS))
        self.assertNotIn("replan_keywords", summary["editable"]["schedule"], "列表字段不能当标量在设置页回写")
        self.assertIn("replan_daily_max", summary["editable"]["schedule"])
        rejected = await plugin.webui_config_save(section="schedule", key="replan_keywords", value="加班")
        self.assertFalse(rejected.get("success"), "列表字段走宿主配置页编辑，不接单键回写")

    def test_webui_json_binds_the_replan_query_and_action(self):
        from Mai_life.plugin import MaiLifePlugin
        life = _life_page()
        self.assertEqual(life["queries"]["replan_log"], {"api": "webui_schedule_replan_log", "version": "1"})
        action = life["actions"]["schedule_replan_today"]
        self.assertEqual((action["api"], action["version"]), ("webui_schedule_replan_today", "1"))
        self.assertEqual(action["parameters"], {"reason": {"type": "string", "required": False, "max_length": 200}})
        self.assertIn("已发生的不变", action["confirmation"])
        registered = {str(item.get("name") or "") for item in MaiLifePlugin().get_components()}
        self.assertTrue({"webui_schedule_replan_log", "webui_schedule_replan_today"} <= registered)
        for name in ("webui_schedule_replan_log", "webui_schedule_replan_today"):
            component = next(item for item in MaiLifePlugin().get_components() if item.get("name") == name)
            self.assertFalse((component.get("metadata") or {}).get("public"), name)

    def test_replan_action_args_pass_the_real_host_validator(self):
        root = _host_root()
        if root is None:
            self.skipTest("本机未探测到 MaiBot 宿主，跳过真实宿主校验")
        import importlib.util
        spec = importlib.util.spec_from_file_location("mai_host_webui_schema_replan",
                                                      root / "src/plugin_runtime/webui_schema.py")
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            self.skipTest(f"宿主 schema 加载失败: {exc}")
        binding = module.APIBinding(**_life_page()["actions"]["schedule_replan_today"])
        binding.validate_args({})  # reason 可省略
        binding.validate_args({"reason": "主人到家了"})
        binding.validate_args({"reason": ""})  # 空串合法：等价于不填原因
        for bad in ({"reason": "长" * 201}, {"reason": 123}, {"why": "未声明"}):
            with self.subTest(args=bad), self.assertRaises(ValueError):
                binding.validate_args(bad)

    def test_life_page_has_the_replan_card(self):
        html = (PLUGIN_DIR / "webui" / "life.html").read_text(encoding="utf-8")
        for element in ("btn-replan-today", "replan-reason", "replan-status", "replan-log"):
            self.assertIn(f'id="{element}"', html, f"life.html 缺少 {element}")
        self.assertIn("'replan_log'", html)
        self.assertIn("'schedule_replan_today'", html)
        self.assertNotRegex(html, r"\bconfirm\s*\(", "确认由宿主按 webui.json 的 confirmation 弹出，页面不重复确认")


if __name__ == "__main__":
    unittest.main()
